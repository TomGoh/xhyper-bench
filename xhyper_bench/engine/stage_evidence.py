"""汇合阶段证据与检查。来源角色在接收时确定，测量与恢复分别建立引用。"""

import hashlib
from pathlib import Path

from ..files import digest, encoded
from ..measurements import is_control_evidence_path, observation_key
from . import evidence, receipts, store


def _append_checks(existing, incoming):
    """保留检查的窗口、阶段与指标。只有同键同内容才能重放，异文分配独立序号。"""
    result = list(existing)
    seen = set()
    indices = {}
    for position, row in enumerate((*existing, *incoming)):
        *fields, index = observation_key("checks", row)
        key = tuple(fields)
        used = indices.setdefault(key, set())
        signature = encoded({k: v for k, v in row.items() if k != "observation_index"})
        if index in used and (key, signature) in seen:
            continue
        seen.add((key, signature))
        if index in used:
            index = max(used) + 1
            row = {**row, "observation_index": index}
        used.add(index)
        if position >= len(existing):
            result.append(row)
    return result


def _merge_measurement_checks(*stage_groups):
    """核验项跨阶段重名时补充来源，同时保留后端指定的测量窗口。"""
    stages = {}
    pending = []
    for rows, stage in stage_groups:
        for row in rows:
            key, role, window, _, metric, _ = observation_key("checks", row)
            identity = (key, role, window, metric)
            stages.setdefault(identity, set()).add(stage)
            pending.append((identity, stage, row))
    for identity, stage, row in pending:
        if len(stages[identity]) > 1:
            row["window"] = row.get("window") or stage
            row["stage"] = row.get("stage") or stage
    return _append_checks([], [row for _, _, row in pending])


def restore_checks(existing_checks, restore_rows):
    """恢复行只在 restore 窗口追加，同一清理证明重放不产生新修订。"""
    incoming = []
    for row in restore_rows or ():
        observation_key("checks", row)
        window = row.get("window") or "restore"
        if not window.startswith("restore"):
            window = f"restore.{window}"
        incoming.append({**row, "window": window})
    return _append_checks(existing_checks, incoming)


def _evidence_digest(payload):
    """计算 bytes 或可读本地文件 Path 的 SHA-256 摘要，读取失败向上报告。"""
    if isinstance(payload, bytes):
        return digest(payload)
    if isinstance(payload, Path) and payload.is_file():
        hasher = hashlib.sha256()
        with payload.open("rb") as fh:
            while True:
                chunk = fh.read(65536)
                if not chunk:
                    break
                hasher.update(chunk)
        return hasher.hexdigest()
    return None


def _evidence_path_collides(candidate, existing_keys):
    """检查候选逻辑证据键是否与已有键存在同名或文件/目录前缀碰撞。"""
    if candidate in existing_keys:
        return True
    prefix = candidate + "/"
    return any(k.startswith(prefix) or candidate.startswith(k + "/") for k in existing_keys)


def _rewrite_evidence_refs(rows, renames):
    """按证据重命名映射重写单阶段 checks/metrics 的 evidence_refs。"""
    if not rows:
        return []
    if not renames:
        return [dict(row) if isinstance(row, dict) else row for row in rows]
    rewritten = []
    for row in rows:
        if not isinstance(row, dict):
            rewritten.append(row)
            continue
        item = dict(row)
        if isinstance(item.get("evidence_refs"), list):
            item["evidence_refs"] = [renames.get(ref, ref) for ref in item["evidence_refs"]]
        rewritten.append(item)
    return rewritten


def attempt_base(attempt, operation):
    """构造证据与观测共用的尝试归属字段字典。"""
    base = {key: attempt[key] for key in ("plan_id", "slot_id", "block_id", "variant_id",
                                          "case_id", "case_version", "attempt_id")}
    base["instance_id"] = attempt.get("instance_id", attempt["case_id"])
    base["operation_id"] = operation["operation_id"]
    return base


class StageEvidence:
    """接管测量文件，按实际来源重写重名证据及其引用。"""

    def __init__(self, existing=None):
        self.raw = {}
        self.hashes = dict(existing or {})
        self.renames = {}
        self.sources = set()

    def add(self, stage, mapping, *, assigned=None):
        if not isinstance(mapping, dict):
            raise ValueError("invalid evidence mapping")
        renames = self.renames[stage] = {}
        for key, payload in mapping.items():
            if not receipts.is_valid_evidence_key(key):
                raise ValueError("invalid evidence key")
            sha = _evidence_digest(payload)
            if sha is None:
                raise ValueError("invalid evidence source")
            name = (assigned or {}).get(key, key)
            if key not in (assigned or {}) and self.hashes.get(key) != sha and _evidence_path_collides(key, self.hashes):
                name = f"{stage}/{key}"
                suffix = 2
                while _evidence_path_collides(name, self.hashes) and self.hashes.get(name) != sha:
                    name = f"{stage}_{suffix}/{key}"
                    suffix += 1
            if name != key:
                renames[key] = name
            if name not in self.raw:
                self.raw[name] = payload
                self.hashes[name] = sha
            if stage in ("run_case", "collect") and not is_control_evidence_path(name):
                self.sources.add(name)

    def capture(self, db, run_dir, base, preset, result, collected):
        """先登记预期摘要，再原子发布。控制端在任一文件发布后中断均可按名核验。"""
        for stage, data in (("preflight", preset), ("run_case", result), ("collect", collected)):
            self.add(stage, data.get("evidence", {}))
        if not self.raw:
            return
        with store.transaction(db):
            db.executemany("INSERT INTO pending_evidence VALUES(?,?,?)",
                           [(base["attempt_id"], k, sha) for k, sha in self.hashes.items()])
        files = evidence.publish_raw(run_dir, base, self.raw)
        for key, entry in files.items():
            if self.hashes[key] != entry["sha256"]:
                raise ValueError("measurement evidence changed during capture")
            self.raw[key] = run_dir / entry["path"]

    def restore(self, operation, cleanup):
        """清理阶段沿用首次分配的路径。跨阶段重名可分流，同一来源的改写仍由发布层拒绝。"""
        mapping = cleanup.get("evidence", {})
        assigned = dict(operation.get("cleanup_evidence_names", {}))
        self.add("cleanup", mapping, assigned=assigned)
        names = self.renames["cleanup"]
        assigned.update({key: names.get(key, key) for key in mapping})
        if assigned:
            operation["cleanup_evidence_names"] = assigned
        return _rewrite_evidence_refs(cleanup.get("checks"), assigned)

    def observations(self, preset, result, collected, cleanup, operation):
        restored = self.restore(operation, cleanup)

        def rows(stage, data, field="checks"):
            return _rewrite_evidence_refs(data.get(field), self.renames[stage])

        checks = _merge_measurement_checks(
            (rows("preflight", preset), "preflight"),
            (rows("run_case", result), "runtime"),
            (rows("collect", collected), "collect"),
        )
        checks = restore_checks(checks, restored)
        stage, data = ("collect", collected) if "metrics" in collected else ("run_case", result)
        metrics = rows(stage, data, "metrics")
        for metric in metrics:
            if not isinstance(metric, dict):
                raise ValueError("invalid metric")
            refs = metric.get("evidence_refs", sorted(self.sources))
            if not isinstance(refs, list) or any(k not in self.raw for k in refs):
                raise ValueError("invalid metric evidence")
            metric["evidence_refs"] = [k for k in refs if k in self.sources]
        return checks, metrics


def recover_files(db, run_dir, base):
    """仅接回有持久意图、完整发布且摘要一致的原始文件，不从文件重建指标。"""
    pending = db.execute("SELECT name,sha FROM pending_evidence WHERE attempt=? ORDER BY name",
                         (base["attempt_id"],)).fetchall()
    files = {}
    missing = []
    for key, sha in pending:
        path = f"attempts/{base['attempt_id']}/raw/{key}"
        source = run_dir / path
        if not source.is_file() or _evidence_digest(source) != sha:
            missing.append(key)
            continue
        files[key] = dict(base, path=path, sha256=sha, size=source.stat().st_size)
    return files, missing
