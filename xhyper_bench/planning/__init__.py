"""实验计划的公开入口。

扩展通过 Registry 登记描述符，调用方将作者计划和本地清单传给 resolve_plan，
获得供执行引擎读取的计划字典。PlanError 表示可定位到输入字段的规划问题。
冻结文件的发布与读取由 planning.frozen 负责。
"""
from .registry import Registry
from .resolver import resolve_plan
from .validation import PlanError


__all__ = ["PlanError", "Registry", "resolve_plan"]
