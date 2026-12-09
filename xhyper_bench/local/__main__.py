"""启动本地监督进程或工作进程，供 LocalAdapter 的内部子进程协议使用。

两种模式共享同一个操作目录。execute 还接收一个继承的管道描述符，用来向监督进程传递计时起点已写入的通知。
"""

import sys
from pathlib import Path


def main(argv):
    """选择子进程角色，将绝对操作路径和必要的文件描述符交给该角色。

    Args:
        argv: 参数序列：supervise 与目录，或 execute、目录和启动通知写端的描述符。

    Raises:
        ValueError: 模式名无效、位置参数不足以解包或描述符不能解析为整数。
        IndexError: execute 缺少描述符位置参数。
    """
    mode, location, *args = argv
    directory = Path(location).resolve()
    if mode == "execute":
        from .worker import execute
        execute(directory, int(args[0]))
    elif mode == "supervise":
        from .supervisor import supervise
        supervise(directory)
    else:
        raise ValueError(f"unknown receiver mode: {mode}")


if __name__ == "__main__":
    main(sys.argv[1:])
