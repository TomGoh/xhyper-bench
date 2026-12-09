"""公开读取快照和组织离线分析的接口。

report 接受一个或多个经过校验的导出目录，逐计划给出覆盖率、观测和可比差值。
同一命名空间也提供 read_snapshot、export_snapshot，以支持已有调用方。
"""
from ..export import export_snapshot, read_snapshot
from .analysis import report

__all__ = ["report", "export_snapshot", "read_snapshot"]
