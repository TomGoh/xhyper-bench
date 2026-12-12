"""启动本地工作子进程，供 LocalAdapter 的内部子进程协议使用。

execute 模式接收操作目录、启动通知写端描述符与可选的就绪通知读端描述符，确保监督进程
发布 worker.json 后再运行扩展代码，并在正式计时前同步启动时刻。
"""

import sys
from pathlib import Path


def main(argv):
    """解析子进程参数并启动本地工作进程执行负载。

    Args:
        argv: 参数序列：execute、目录、启动通知写端描述符以及可选的就绪通知读端描述符。

    Raises:
        ValueError: 模式名无效、位置参数不足以解包或描述符不能解析为整数。
        IndexError: execute 缺少描述符位置参数。
    """
    mode, location, *args = argv
    directory = Path(location).resolve()
    if mode == "execute":
        from .worker import execute
        ready_fd = int(args[1]) if len(args) > 1 else None
        execute(directory, int(args[0]), ready_fd)
    else:
        raise ValueError(f"unknown receiver mode: {mode}")


if __name__ == "__main__":
    main(sys.argv[1:])
