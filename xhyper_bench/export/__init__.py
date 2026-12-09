"""提供第 1 版自包含实验快照的公开读写接口。

TABLES 定义七张数据表；read_snapshot 在返回整份快照前验证磁盘内容和记录引用。
写入入口按需加载发布逻辑，使分析端可以只安装同一套 Python 包、读取复制来的目录。
"""
from .format import TABLES
from .reader import read_snapshot

__all__ = ["TABLES", "read_snapshot", "export_snapshot"]


def export_snapshot(snapshot, raw_root, destination):
    """归档一次账本读取结果，并向调用方指定的目录发布已校验副本。

    Args:
        snapshot: 同一修订的内存快照，含冻结计划、修订号和七张记录表。
        raw_root: 此计划的运行目录，证据行的相对路径从这里解析。
        destination: 便携副本的目录，或运行目录中该修订的规范归档路径。

    Returns:
        发布成功的绝对目录路径；已有且内容一致的目录可以复用。

    Raises:
        ValueError: 修订、路径、证据、表间引用或既有归档的内容校验失败。
        OSError: 读取证据、同步文件或发布目录时发生文件系统错误。
    """
    from .writer import export_snapshot as write_snapshot
    return write_snapshot(snapshot, raw_root, destination)
