"""定义调度器与实验后端之间的分阶段生命周期协议，并组装只读探测结果。

推荐的后端实现五阶段契约 StagedAdapter：
  probe -> apply_preset -> run_case -> collect -> cleanup_and_restore
其中 cleanup_and_restore 既在每次尝试结束时通过 finally 强制执行，也在控制端异常中断后的
Slot 边界恢复阶段执行，确保旧进程被清理、被修改的平台预设被还原。同时保留面向底层自定义
接收端的 OperationAdapter（apply / inspect）以兼容既有接入。
"""

from collections.abc import Mapping
from contextlib import contextmanager
from copy import deepcopy
import math
import signal
import threading
import time
from typing import Protocol

from .files import encoded

_NS_PER_SEC = 1_000_000_000


class StageTimeoutUnsupportedError(RuntimeError):
    """在不支持安全中断的非主线程中请求有限阶段超时时抛出。"""


def _main_thread_alarm_available() -> bool:
    return threading.current_thread() is threading.main_thread() and hasattr(signal, "SIGALRM")


@contextmanager
def pause_stage_timeout():
    """在原子写盘或 SQLite 提交临界区内暂停主线程 SIGALRM，防止异步中断 WAL 持久化。

    完整保存并恢复外层定时器的剩余量与周期（interval）。临界区结束后，若没有异常正在
    传播且一次性阶段定时器已耗尽，则同步抛出 TimeoutError，而不再重装异步定时器。
    """
    if not _main_thread_alarm_available():
        yield
        return
    prev_remaining, prev_interval = signal.getitimer(signal.ITIMER_REAL)
    if prev_remaining <= 0 and prev_interval <= 0:
        yield
        return
    signal.setitimer(signal.ITIMER_REAL, 0.0, 0.0)
    paused_at_ns = time.monotonic_ns()
    exc_active = False
    try:
        yield
    except BaseException:
        exc_active = True
        raise
    finally:
        elapsed_s = (time.monotonic_ns() - paused_at_ns) / _NS_PER_SEC
        if prev_remaining > 0:
            left = prev_remaining - elapsed_s
            if left > 0:
                signal.setitimer(signal.ITIMER_REAL, left, prev_interval)
            else:
                if prev_interval > 0:
                    signal.setitimer(signal.ITIMER_REAL, prev_interval, prev_interval)
                if not exc_active and prev_interval <= 0:
                    raise TimeoutError("stage timed out during critical section")
        elif prev_interval > 0:
            signal.setitimer(signal.ITIMER_REAL, prev_interval, prev_interval)


def call_with_timeout(timeout_s, fn, *args, **kwargs):
    """在可选时限内调用同步函数；超时抛出 TimeoutError。

    在主线程中利用可重入的 SIGALRM 定时器与单调纳秒截止时刻，保存并恢复原有 itimer
    周期；即使被调函数捕获了 TimeoutError/Exception 并正常返回，只要越过截止时刻仍强制
    抛出 TimeoutError。在非主线程中请求有限超时时显式拒绝，避免失控守护线程在释放锁后
    继续修改目标或跨线程访问 SQLite。timeout_s 为 None 时直接调用。
    """
    if timeout_s is None:
        return fn(*args, **kwargs)
    if (type(timeout_s) is bool or not isinstance(timeout_s, (int, float))
            or not math.isfinite(timeout_s) or timeout_s <= 0):
        raise ValueError("timeout_s must be a positive finite number")

    if not _main_thread_alarm_available():
        raise StageTimeoutUnsupportedError("stage timeout requires main thread")

    prev_handler = signal.getsignal(signal.SIGALRM)
    prev_remaining, prev_interval = signal.getitimer(signal.ITIMER_REAL)
    started_ns = time.monotonic_ns()
    deadline_ns = started_ns + int(float(timeout_s) * _NS_PER_SEC)
    effective = (
        min(float(timeout_s), prev_remaining)
        if prev_remaining > 0 and prev_interval <= 0
        else float(timeout_s)
    )
    timed_out = False

    def _on_alarm(_signum, _frame):
        nonlocal timed_out
        timed_out = True
        raise TimeoutError(f"stage timed out after {timeout_s}s")

    signal.signal(signal.SIGALRM, _on_alarm)
    signal.setitimer(signal.ITIMER_REAL, effective, 0.0)
    exc_active = False
    try:
        result = fn(*args, **kwargs)
        if timed_out or time.monotonic_ns() > deadline_ns:
            exc_active = True
            raise TimeoutError(f"stage timed out after {timeout_s}s")
        return result
    except BaseException:
        exc_active = True
        raise
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0.0, 0.0)
        signal.signal(signal.SIGALRM, prev_handler)
        elapsed_s = (time.monotonic_ns() - started_ns) / _NS_PER_SEC
        if prev_remaining > 0:
            left = prev_remaining - elapsed_s
            if left > 0:
                signal.setitimer(signal.ITIMER_REAL, left, prev_interval)
            else:
                if prev_interval > 0:
                    signal.setitimer(signal.ITIMER_REAL, prev_interval, prev_interval)
                if not exc_active and prev_interval <= 0:
                    raise TimeoutError(f"stage timed out after {timeout_s}s")
        elif prev_interval > 0:
            signal.setitimer(signal.ITIMER_REAL, prev_interval, prev_interval)


def stage_timeouts(adapter, slot):
    """计划格声明覆盖后端默认预算。未声明的可选阶段沿用后端行为。"""
    defaults = getattr(adapter, "stage_timeouts", None)
    return {**(defaults or {}), **(slot.get("stage_timeouts") or {})}


class StagedAdapter(Protocol):
    """声明面向真实平台与 QEMU 的五阶段生命周期适配器协议。

    除必需的五阶段方法外，适配器还可按需提供下列可选扩展钩子（向后兼容）：
    - ``set_checkpoint(fn)``：引擎注入增量持久化回调，在 ``apply_preset``/``run_case`` 期间随时落盘前值与远端上下文。
    - ``open_session(context)`` / ``close_session(context, handle)``：按 ``(block_id, variant_id)`` 复用启动或设备会话。
    - ``stage_timeouts``：可选字典，为排队、会话、探测、预设、启动、采集、停止和清理提供默认预算。
    - ``wait_for_capacity(slot)``：只读等待可用容量。
    - ``manages_case_timeout=True``：后端自行按 timeout_s 监督正式观察，否则引擎限时调用 run_case。
    """

    def probe(self, slot: dict) -> dict:
        """只读探测目标身份、产物摘要、当前能力与环境事实。"""
        ...

    def apply_preset(self, operation: dict, before: dict) -> dict:
        """按强弱约束应用平台预设并回读验证，返回已改项的前值记录与检查行。"""
        ...

    def run_case(self, operation: dict, preset_state: dict) -> dict:
        """在受控超时与进程隔离下执行正式负载，返回执行终态与原始上下文。"""
        ...

    def collect(self, operation: dict, run_result: dict, preset_state: dict) -> dict:
        """从运行结果与日志中采集指标、检查行与原始字节证据（异常或超时后仍可调用）。"""
        ...

    def cleanup_and_restore(
        self,
        operation: dict,
        preset_state: dict | None,
        run_result: dict | None,
    ) -> dict:
        """强制清理残留进程/VM 并把已修改的预设还原为前值；可安全重复调用以支持断线恢复。"""
        ...


class OperationAdapter(Protocol):
    """兼容式单步后端协议，由调用方自行封装执行与查询。"""

    def apply(self, operation: dict) -> dict | None:
        """执行已经登记的操作，或取回该操作在接收端保存的回执。"""
        ...

    def inspect(self, operation: dict) -> dict | None:
        """只读查询原操作的执行事实，供恢复尚未确认的尝试。"""
        ...


_STAGED_METHODS = ("probe", "apply_preset", "run_case", "collect", "cleanup_and_restore")


def is_staged_adapter(adapter) -> bool:
    """判断适配器对象是否完整实现了五阶段生命周期接口。"""
    return adapter is not None and all(callable(getattr(adapter, name, None)) for name in _STAGED_METHODS)


def inspect_targets(plan: dict, adapters: Mapping[str, object]) -> dict:
    """按冻结顺序探测每个计划格，将预期身份和后端的实际观察并列返回。

    Args:
        plan: 包含 plan_id 及有序 slots 的冻结计划。
        adapters: 按适配器名索引的后端，存在 probe 方法时调用 probe(slot)。

    Returns:
        含 plan_id 和 slots 的字典。每项含 slot_id、预期目标和产物摘要；缺少探测方法时 observed 为 None。

    Raises:
        KeyError: 计划缺少必需字段或引用了未注册的后端。
    """
    slots = []
    probe_cache = {}
    for slot in plan["slots"]:
        adapter_name = slot["adapter"]
        adapter = adapters[adapter_name]
        artifact = slot.get("artifact") or {}
        cache_key = (
            adapter_name,
            slot["target_id"],
            slot.get("variant_id"),
            artifact.get("sha256"),
            slot.get("case_id"),
            slot.get("case_version"),
            encoded(slot.get("profiles", {})),
            encoded(slot.get("parameters", {})),
            encoded(slot.get("variant_conditions", {})),
            encoded(artifact.get("components")),
        )
        if cache_key not in probe_cache:
            probe_cache[cache_key] = (call_with_timeout(
                stage_timeouts(adapter, slot).get("probe_s"), adapter.probe, deepcopy(slot)
            ) if hasattr(adapter, "probe") else None)
        observed = probe_cache[cache_key]
        slots.append({
            "slot_id": slot["slot_id"],
            "instance_id": slot.get("instance_id", slot["case_id"]),
            "expected_target_id": slot["target_id"],
            "expected_artifact_sha256": artifact.get("sha256"),
            "observed": observed,
        })
    return {"plan_id": plan["plan_id"], "slots": slots}
