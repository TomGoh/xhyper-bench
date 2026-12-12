"""公开 Linux 本地进程后端 LocalAdapter。

每个操作拥有单独的接收目录和工作目录。LocalAdapter 实现五阶段 StagedAdapter 协议：
探测、预写日志式预设应用与校验、在独立进程组中执行负载、流式采集证据以及崩溃后安全清理还原。
"""

from .adapter import LocalAdapter

__all__ = ["LocalAdapter"]
