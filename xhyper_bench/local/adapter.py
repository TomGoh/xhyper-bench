"""用操作 UUID 寻址本地接收目录，保存请求并回收已确认的回执。

apply 的同步等待属于控制进程；独立会话内的监督进程拥有运行和发布回执的责任。重复调用可以发现已发布的同一份请求或回执。
"""

import subprocess
from pathlib import Path
from uuid import UUID

from ..extensions import load_extension
from ..files import digest, encoded, publish, read_json
from .protocol import child_command, child_environment


class LocalAdapter:
    """用一个可信扩展文件实现本机前台用例的执行与恢复。进程隔离使工作进程的环境变量和当前目录只在该次执行中生效。

    Attributes:
        root: 状态根下的 receivers 目录，每个操作 UUID 对应一个子目录。
        extension: 注册时解析出的绝对扩展路径。
        sha: 注册时入口文件的摘要，探测和执行时会重新核验。
        prepare_timeout_s: 准备阶段的正整数秒数；正式观察使用操作中的超时。
    """
    def __init__(self, state_root, extension_path, *, prepare_timeout_s=60):
        """登记扩展的实际路径与摘要，设置本地接收目录和准备预算。

        Args:
            state_root: 控制端状态目录，接收端在其中使用 receivers 子目录。
            extension_path: 提供 probe 和 exercise 等回调的可信入口文件。
            prepare_timeout_s: 每次操作允许用于进入正式观察的秒数，默认 60。

        Raises:
            ValueError: 准备预算不是正整数。
            OSError: 扩展文件无法读取。
        """
        if type(prepare_timeout_s) is not int or prepare_timeout_s <= 0:
            raise ValueError("prepare_timeout_s must be a positive integer")
        self.prepare_timeout_s = prepare_timeout_s
        self.root = Path(state_root).resolve() / "receivers"
        self.extension = Path(extension_path).resolve()
        self.sha = digest(self.extension.read_bytes())

    def probe(self, slot):
        """在调用进程中重新核验扩展摘要，然后运行其只读探测钩子。

        Args:
            slot: 已绑定目标、产物与设置的计划格。

        Returns:
            插件 probe(slot) 返回的实际目标身份、产物和环境事实。

        Raises:
            ValueError: 扩展字节自注册后已变化。
        """
        module, _ = load_extension(self.extension, self.sha)
        return module.probe(slot)

    def _directory(self, operation):
        """将操作标识规范化为 UUID 字符串，用作接收目录名。

        Args:
            operation: 含 operation_id 的操作请求。

        Returns:
            root 下对应该操作的 Path。

        Raises:
            ValueError: 操作标识字符串无法解析为 UUID。
        """
        key = str(UUID(operation["operation_id"]))
        return self.root / key

    def inspect(self, operation):
        """查找既有最终回执并验证原请求，供控制端恢复时使用。

        Args:
            operation: 恢复时从账本取得的原操作载荷。

        Returns:
            已发布的回执，附带 stdout、stderr 和 receipt.json 原始字节；回执文件尚未出现时返回 None。

        Raises:
            ValueError: 原请求或扩展摘要不匹配，或持久化的 JSON 无法解析。
            OSError: 回执已出现，但所需的文件无法读取。
        """
        directory = self._directory(operation)
        if not (directory / "receipt.json").is_file():
            return None
        request = read_json(directory / "request.json")
        if request["operation"] != operation or request["extension_sha256"] != self.sha:
            raise ValueError("local receipt belongs to a different operation or extension")
        receipt = read_json(directory / "receipt.json")
        receipt["evidence"] = {name: (directory / name).read_bytes()
                               for name in ("stdout", "stderr", "receipt.json")}
        return receipt

    def apply(self, operation):
        """发布不可覆盖的请求，检查已有回执，必要时启动独立监督进程并等待。监督进程通过 claimed 目录争用唯一执行权。

        Args:
            operation: 含 operation_id、slot 和超时等字段的已登记请求。

        Returns:
            由 inspect 读回的最终回执和证据字节。

        Raises:
            ValueError: 同一 UUID 的请求内容冲突。
            RuntimeError: 本次监督进程退出后仍无可确认的回执。
            OSError: 接收目录或子进程创建失败。
        """
        directory = self._directory(operation)
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        request = {"operation": operation, "extension": str(self.extension),
                   "extension_sha256": self.sha, "prepare_timeout_s": self.prepare_timeout_s}
        publish(directory / "request.json", encoded(request))
        receipt = self.inspect(operation)
        if receipt is None:
            # Multiple callers may contact this receiver; the supervisor claims
            # execution once before the first extension hook is invoked.
            with subprocess.Popen(child_command("supervise", directory), env=child_environment(),
                                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL, start_new_session=True) as supervisor:
                supervisor.wait()
            receipt = self.inspect(operation)
        if receipt is None:
            raise RuntimeError("local operation has no confirmed receipt")
        return receipt
