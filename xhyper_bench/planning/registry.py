"""保存扩展注册的场景、Profile、用例、套件、适配器和观察器。

每类条目拥有独立的键空间。重复键在注册时即报错，描述符内容在实际选用时由对应解析阶段校验。
"""
from collections.abc import MutableMapping

from .validation import PlanError


class _Entries(MutableMapping):
    """具备重复注册检查的可变映射，保留扩展的插入顺序。

    Attributes:
        kind: 错误消息中显示的条目种类。
        entries: 保存原始描述符或适配器对象的底层字典。
    """
    def __init__(self, kind):
        """建立一个空的注册集合并记录它的类别。

        Args:
            kind: 集合名称，例如 cases，供重复键诊断使用。
        """
        self.kind = kind
        self.entries = {}

    def __setitem__(self, key, value):
        """以指定键保存对象，同一集合中的键只能注册一次。

        Args:
            key: 可哈希的注册键，版本化条目使用二元组。
            value: 描述符、用例列表或可执行适配器，按引用保存。

        Raises:
            PlanError: 集合中已经存在该键。
        """
        if key in self.entries:
            raise PlanError(f"duplicate {self.kind} registration {key!r}")
        self.entries[key] = value

    def __getitem__(self, key):
        """按键取得扩展注册的对象。

        Args:
            key: 此集合的名称键或版本键。

        Returns:
            注册时保存的原对象。

        Raises:
            KeyError: 键尚未注册。
        """
        return self.entries[key]

    def __delitem__(self, key):
        """从当前集合中删除指定条目。

        Args:
            key: 待删除的注册键。

        Raises:
            KeyError: 键不存在。
        """
        del self.entries[key]

    def __iter__(self):
        """按字典插入顺序迭代当前集合的注册键。

        Returns:
            底层字典的键迭代器。
        """
        return iter(self.entries)

    def __len__(self):
        """统计当前这个类别已注册的键数。

        Returns:
            非负整数，空集合为零。
        """
        return len(self.entries)


class Registry:
    """为本次计划解析或执行提供分类型的注册表。

    Attributes:
        scenarios: 场景名称到角色与策略描述符的映射。
        profiles: Profile 名称到匹配条件、版本和设置定义的映射。
        cases: (case_id, case_version) 到用例描述符的映射。
        suites: (suite_id, suite_version) 到有序用例选择列表的映射。
        adapters: 适配器名称到运行时对象的映射。
        observers: 观察器名称到观察配置的映射。
    """
    def __init__(self):
        """为六类扩展条目各建立一个空集合，供调用方随后依次加载插件。"""
        for kind in ('scenarios', 'profiles', 'cases', 'suites', 'adapters', 'observers'):
            setattr(self, kind, _Entries(kind))
