"""管理连续计划格共用的会话。首次关闭和恢复都通过同一条确认路径。"""

from copy import deepcopy
from dataclasses import dataclass
import json

from ..adapters import call_with_timeout, is_staged_adapter, stage_timeouts
from . import attempts, store


def supported(adapter):
    return all(callable(getattr(adapter, name, None)) for name in ("open_session", "close_session"))


def key(slot):
    return slot["adapter"], slot["block_id"], slot["variant_id"]


def resources(slots, idx):
    """从会话起点一次计算完整资源并集，后续交接不缩减。"""
    result = set()
    first = key(slots[idx])
    for i in range(idx, len(slots)):
        if key(slots[i]) != first:
            break
        result.update(attempts.resources_for(slots[i]))
    return frozenset(result)


def _confirmed(result, context, *, require_id):
    """句柄丢失时，后端必须按持久标识找到会话并明确确认关闭。"""
    if isinstance(result, dict):
        bindings = {**context, "actual_target_id": context["target_id"]}
        if result.get("identity_issues") or any(
            key in result and result[key] != bindings[key]
            for key in ("session_id", "plan_id", "adapter", "block_id", "variant_id",
                        "target_id", "actual_target_id")
        ):
            return False
        if require_id and "session_id" not in result:
            return False
        if "cleanup_state" in result and result["cleanup_state"] != "verified":
            return False
        return result.get("closed", result.get("cleanup_state") == "verified") is True
    # 兼容使用句柄且以正常返回表示关闭成功的旧钩子。
    return not require_id and (result is None or result is True)


@dataclass
class Session:
    context: dict
    adapter: object
    owner: str
    resources: frozenset[str]
    handle: object = None
    require_id: bool = False

    @property
    def id(self):
        return self.context["session_id"]

    def fields(self):
        return {k: self.context[k] for k in ("session_id", "block_id", "variant_id", "adapter", "target_id")}

    def open(self, db):
        """先持久化打开意图。若打开中断，凭 session_id 核实远端状态。"""
        fields = self.fields()
        pid = self.context["plan_id"]
        data = {"context": self.context, "resources": sorted(self.resources),
                "adapter_protocol": "staged" if is_staged_adapter(self.adapter) else "legacy",
                "handle": None, "handle_serializable": False}
        with store.transaction(db):
            attempts.create_session(db, pid, self.id, fields["adapter"], fields["block_id"],
                                    fields["variant_id"], self.owner, data, state="opening")
        slot = self.context["slot"]
        try:
            self.handle = call_with_timeout(stage_timeouts(self.adapter, slot).get("open_session_s"),
                                            self.adapter.open_session, deepcopy(self.context))
        except Exception:
            with store.transaction(db):
                attempts.update_session(db, self.id, state="held_unknown")
                store.append_event(db, pid, "session_open_error", owner_attempt_id=self.owner, **fields)
                store.set_slot_state(db, pid, slot["slot_id"], "waiting", "session_open_error")
            return False
        try:
            data["handle"] = json.loads(store.json_text(self.handle))
            data["handle_serializable"] = True
        except (TypeError, ValueError, OverflowError):
            pass
        with store.transaction(db):
            attempts.update_session(db, self.id, state="active", data=data)
            store.append_event(db, pid, "session_opened", owner_attempt_id=self.owner, **fields)
        return True

    def close(self, db):
        """外部调用在事务外执行，确认和条件释放在一个写事务中提交。"""
        with store.transaction(db):
            attempts.update_session(db, self.id, state="closing")
        try:
            timeout = stage_timeouts(self.adapter, self.context["slot"]).get("close_session_s")
            result = call_with_timeout(timeout, self.adapter.close_session, deepcopy(self.context), self.handle)
            ok = _confirmed(result, self.context, require_id=self.require_id)
        except Exception:
            ok = False
        with store.transaction(db):
            attempts.update_session(db, self.id, state="closed" if ok else "held_unknown")
            store.append_event(db, self.context["plan_id"], "session_closed" if ok else "session_close_error",
                               owner_attempt_id=self.owner, **self.fields())
            if ok:
                attempts.release_claims_if_recorded(db, self.owner)
        return ok


def recover(db, pid, adapters):
    for row in attempts.unresolved_sessions(db, pid):
        data = row["data"]
        adapter = adapters.get(row["adapter"])
        protocol = "staged" if is_staged_adapter(adapter) else "legacy"
        if (not callable(getattr(adapter, "close_session", None))
                or data.get("adapter_protocol", protocol) != protocol):
            if row["state"] != "held_unknown":
                with store.transaction(db):
                    attempts.update_session(db, row["id"], state="held_unknown")
                    store.append_event(db, pid, "session_held_unknown", session_id=row["id"])
            continue
        session = Session(data["context"], adapter, row["owner"], frozenset(data["resources"]),
                          data.get("handle"), require_id=data.get("handle") is None)
        session.close(db)
