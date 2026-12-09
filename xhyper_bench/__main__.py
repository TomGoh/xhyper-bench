"""将 ``python -m xhyper_bench`` 映射到与控制台脚本相同的命令行入口。

解释器执行此模块时读取命令行参数，并把 cli.main 的返回值交给 SystemExit。作为库调用时，从对应子包导入需要的 API。
"""
from .cli import main

raise SystemExit(main())
