"""公开 Linux 本地进程后端 LocalAdapter。

每个操作拥有单独的接收目录和工作目录。适配器登记请求，监督进程管理时限和进程组，工作进程执行插件回调。控制端重启时按 operation_id 查询已经发布的回执。
"""

from .adapter import LocalAdapter

__all__ = ["LocalAdapter"]
