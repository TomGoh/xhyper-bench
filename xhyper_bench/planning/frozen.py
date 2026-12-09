"""发布和读取带扩展清单、内容摘要的完整计划文件。

工程内的描述符指纹辨认某个定义，此处的摘要覆盖整份计划及有序扩展清单。读回使用相同的规范 JSON 编码来校验内容。
"""

from ..files import digest, encoded, publish, read_json


def write_frozen_plan(path, plan, extensions):
    """将一次解析产生的计划和扩展身份作为完整文件原子发布。

    Args:
        path: 输出文件路径。已有同内容文件可重复发布。
        plan: resolve_plan 得到的字典，尚未写入 content_sha256。
        extensions: 按加载顺序排列的插件入口文件名和内容 SHA-256 清单。

    Raises:
        ValueError: 计划含非有限数值，或目标文件已存在且字节不同。
        OSError: 输出路径创建、写入、同步或发布失败。
    """
    content = {**plan, "extensions": extensions}
    content["content_sha256"] = digest(encoded(content))
    publish(path, encoded(content))


def read_frozen_plan(path):
    """读取严格 JSON 并校验冻结计划的内容摘要。

    Args:
        path: 包含 content_sha256 的冻结计划文件路径。

    Returns:
        原计划字典，包括扩展清单和已校验的摘要，供运行或检查命令继续验证扩展。

    Raises:
        ValueError: JSON 无效、根不是字典、内容摘要缺失或与校验结果不一致。
        OSError: 文件不存在或无法读取。
    """
    plan = read_json(path)
    if not isinstance(plan, dict):
        raise ValueError("expected a resolved experiment plan")
    content = {k: v for k, v in plan.items() if k != "content_sha256"}
    if plan.get("content_sha256") != digest(encoded(content)):
        raise ValueError("resolved plan digest mismatch; expand the author input again")
    return plan
