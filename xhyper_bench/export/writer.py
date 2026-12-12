"""把一次账本读取结果及其引用的原始文件导出为可离线读取的修订。

写入器先在运行目录的 exports 下生成并回读暂存修订，再发布归档并更新 CURRENT。
外部副本在目标父目录中暂存和验证，确保跨文件系统复制也能在目的端原子发布。
"""
import shutil
import tempfile
from pathlib import Path

from ..files import digest, encoded
from .format import (
    CHECKSUM_FILE, FORMAT_VERSION, METADATA_FILE, PLAN_FILE, TABLE_FILES, evidence_path,
    file_digest, parse_object, snapshot_path,
)
from .publication import advance_current, publish_directory, sync
from .reader import read_snapshot, verify_existing


def _write_snapshot(snapshot, raw_root, staging):
    """写出冻结计划、元数据和七张表，复制原始证据，最后生成清单。

    Args:
        snapshot: 给定修订的账本快照。每条证据行指向 raw_root 内的一个文件。
        raw_root: 计划运行目录。若已保存 plan.json，则使用其原始字节并核对内容。
        staging: 已创建的空暂存目录，由调用方负责发布或清理。

    Returns:
        排序后的 SHA256SUMS 文件内容，类型为 bytes，供已有目录比对。

    Raises:
        ValueError: 计划内容或摘要不符；原始证据缺失、路径重复或路径不合规。
        OSError: 无法复制证据或写入暂存文件。
    """
    plan = snapshot["plan"]
    if snapshot.get("plan_id", plan["plan_id"]) != plan["plan_id"]:
        raise ValueError("snapshot belongs to another plan")
    plan_bytes = encoded(plan)
    local_plan = snapshot_path(raw_root, PLAN_FILE)
    if local_plan.exists():
        plan_bytes = local_plan.read_bytes()
        if encoded(parse_object(plan_bytes)) != encoded(plan):
            raise ValueError("stored plan differs from the ledger")
    (staging / PLAN_FILE).write_bytes(plan_bytes)
    plan_digest = digest(plan_bytes)
    if snapshot.get("plan_sha256", plan_digest) != plan_digest:
        raise ValueError("stored plan digest differs from the ledger")
    counts = {}
    for name, filename in TABLE_FILES.items():
        with (staging / filename).open("wb") as handle:
            for row in snapshot[name]:
                handle.write(encoded(row))
        counts[filename] = len(snapshot[name])
    meta = {"schema_version": FORMAT_VERSION, "plan_id": plan["plan_id"], "plan_sha256": plan_digest,
            "revision": snapshot["revision"], "row_counts": counts}
    if "state" in snapshot:
        meta["state"] = snapshot["state"]
    (staging / METADATA_FILE).write_bytes(encoded(meta))
    for row in snapshot["evidence"]:
        source = evidence_path(raw_root, row)
        dest = evidence_path(staging, row)
        if not source.is_file() or dest.exists():
            raise ValueError(f"missing or duplicate evidence {row['path']}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, dest)

    files = sorted((p.relative_to(staging).as_posix(), p)
                   for p in staging.rglob("*") if p.is_file())
    sums = "".join(f"{file_digest(p)}  {rel}\n" for rel, p in files)
    (staging / CHECKSUM_FILE).write_text(sums, encoding="utf-8")
    return sums.encode()


def export_snapshot(snapshot, raw_root, destination):
    """将一个修订归档并向请求位置交付内容相同的快照。

    Args:
        snapshot: 内存快照，含非负整数 revision、plan 和七张数据表。
        raw_root: 单一计划的运行目录，包含输入证据和修订归档。
        destination: 运行目录外的便携目录，或本修订的 exports/<revision> 本身。

    Returns:
        已发布或成功复验的目的目录绝对路径。

    Raises:
        ValueError: 修订或目录位置不合法，读写校验失败，或已有目的内容冲突。
        KeyError: 计划、元数据或表缺少格式所需字段。
        OSError: 文件复制、同步或发布失败。便携副本失败时，已发布的本地归档及
            已推进的 CURRENT 仍然有效。
    """
    destination = Path(destination).absolute()
    raw_root = Path(raw_root).absolute()
    revision = snapshot["revision"]
    if type(revision) is not int or revision < 0:
        raise ValueError("invalid revision")
    archive = snapshot_path(raw_root, f"exports/{revision}")
    if destination.resolve().is_relative_to(raw_root.resolve()) and destination != archive:
        raise ValueError("choose a portable destination outside the active run directory")
    archive.parent.mkdir(parents=True, exist_ok=True)
    sync(raw_root)
    staging = Path(tempfile.mkdtemp(prefix=".snapshot-", dir=archive.parent))
    try:
        sums = _write_snapshot(snapshot, raw_root, staging)
        read_snapshot(staging)
        publish_directory(staging, archive, sums)
    finally:
        if staging.exists():
            shutil.rmtree(staging)
    advance_current(raw_root, revision)
    if destination == archive:
        return destination
    if destination.is_dir() and not destination.is_symlink() and any(destination.iterdir()):
        verify_existing(destination, sums)
        return destination
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".export-", dir=destination.parent) as temp:
        portable = Path(temp) / "snapshot"
        shutil.copytree(archive, portable)
        read_snapshot(portable)
        publish_directory(portable, destination, sums)
    return destination
