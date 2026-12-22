# Android 交互判定与外部证据导入

适用于[内存基线](memory-baseline.md)的外部记录和 [OpenHarmony](profiles/openharmony.md) 的桌面判定。运行时只使用已采集的材料，不连接设备。应用发布者负责画面分类和原始命令执行，实验负责人独立冻结操作清单、组件和证据摘要。只有摘要可信，后续校验才有意义。

## 公开入口与复算

```sh
python -B -m xhyper_bench.reporting.imported import rows.jsonl evidence-root snapshot --manifest plan.json
python -B -m xhyper_bench.reporting.imported replay snapshot
```

导入不会执行数据提供方的代码。新快照的 index.json 中 schema 为 2，保存 records.jsonl、manifest.json 的原始字节摘要、相对路径文件清单和逐项决定。原始判定文件、采集包、引用的 PNG、动作日志等复制到 inputs 下。旧快照 schema 1 仍可审计。快照格式和上游记录的 interface_version 独立演进。目录可整体移走，replay 会重验摘要、重算决定及分组并核对原结果。退出 0 表示导入或复算完成。查看 decisions 和 scores 判断证据是否合格。空 scores 不代表运行错误。保留包外的独立校验清单。

- manifest 的 operations 是有序 operation_id 列表，tail 是末项。不得从待检查的导出重新生成。删除、重复、换序和同数量替换均会阻止整份导出计分。bindings 为逐操作的实测条件，字段见[内存基线](memory-baseline.md)。失去启动、来源、实验条件或清理证据时不能用桌面成功覆盖这些问题。
- 对历史文件另给 record_audit，按操作标识绑定 identity 中的版本、场景、开机等字段和 origin 中的原始文件摘要及行号。WORKLOAD、CASE、控制流表、实际触页和锁页计数按来源分别解析。原始时间即使只差 1 ns 也不一致。具体可核实字段见每行 source_check.verified。无法独立推导的字段不在其中。空文件没有第 1 行，使用 unverified_empty_artifacts 记录路径、摘要、bytes=0 和缺失原因。用例成员、文件引用和字段相符都不能把历史或模拟结果提升为当次测量。
- 上游 schema 2、interface_version 为 1.0.0 时只做审计。判定原件先按原始文件字节校验，再将 YES、NO、UNVERIFIED 分别映射到 true、false、null。所有其它旧值拒绝转换。映射结果保存在 display.normalized，adapted_from 关联旧版本和原始摘要。原件不重写。1.1.0 只接受 JSON 布尔值或 null，整数 1、字符串 false、缺字段以及未知版本均不能通过。已转换的旧判定不能申请自然计分。生产端转换件必须另附 desktop.legacy_verdict 的原件路径和摘要，消费端从原件复做转换并逐字段比对。

## 绑定桌面证据

外部 JSONL 中使用 desktop_interaction_verdict 字段。evidence_map 同名项指向独立的一行 JSON 事件。事件复现[关联标识](memory-baseline.md)并携带 field、value、unit=verdict、bundle_sha256 和 judge_sha256。生产者实际输出保存为独立文件，两个摘要必须与冻结清单及原始文件一致。不能把格式化后的 JSON 代替原件。bindings 对应项中的 desktop 结构如下，示意摘要须替换为独立实测值。

```json
{
  "bundle": {"file": "desktop-bundle.json", "sha256": "<input digest>"},
  "judge": {"file": "verdict.json", "sha256": "<output digest>"},
  "strict_exit": 5,
  "logs": {
    "unlock.log": {"file": "unlock.log", "sha256": "<capture digest>"}
  }
}
```

file 均相对 evidence-root。可选的 captures 按帧标识给出独立采集原件的路径和摘要，用于区分文件缺失和判定包引用了不相符的图片。logs 用于保留每次输入的 evidence 及每帧的 frame_id.log，实机辅助路径需完整记录。校验 boot_id、操作、轮次、批次、前端、进程号和创建时刻、实例句柄、系统 CID、组件、焦点、输入来源、返回值、前后帧链接、单调时钟、帧推进和正文像素变化。原始截图逐张核摘要并与已固定的像素判定逐帧匹配。采集方有责任保留可信的原始图和像素判定过程。消费端还独立解码 8 位、非隔行、不透明的 RGB 或 RGBA PNG，校验 CRC、尺寸及解压长度。最大边长 8192，总像素上限 16777216。其它格式记为证据不足。该检查不识别应用名称，应用和实例仍须通过前台与采集证据核实。

像素对照取画面高度中央 75%，横向等间隔采样。亮度至少 8 的采样点少于 0.5%，或有内容的像素行不足正文区的八分之一时，拒绝黑屏或窄提示层。前后亮度差至少 4 的点需占 1% 以上。列表滚动要求至少 3 条非平坦且两张图中各自唯一的纹理行以相同方向、相同距离移动至少 2 像素，并对照可解析的 swipe 方向。动态列表、重绘或大幅滚动可能使可匹配的行不足，这种情况保留原始截图并降级，不能因此断定设备无法滚动。

| 流程 | 动作顺序 | 画面顺序 |
|---|---|---|
| direct_settings_4step | unlock → enter_settings → visible_scroll → return_desktop | lock → desktop_home → settings_title → settings_scrolled → desktop_after_back |
| settings_apps_list_6step | unlock → enter_settings → apps → app_list → visible_scroll → return_desktop | lock → desktop_home → settings_title → app_submenu → app_list → settings_scrolled → desktop_after_back |

只接受完整链条。系统前端切回同一实例时要求窗口计数实际增长，新帧号必须落入切回后的区间。独立 Viewer 必须冷建连接。缺少单帧计数或 Guest 前台信息的七帧历史辅助记录，须有窗口计数增长、逐步采集日志和完整正文变化证据才可确认辅助操作。已知有串口接管、唤醒等协助时禁止自然计分。搜索输入、静态画面、时钟变化、Android 等待提示与纯黑均无列表滚动证明。多种输入来源混用独立标记，纯 Guest 注入另列。

## 阅读结果

- display.sequence 是动作链判断，display.verdict 是综合显示判定，display.verified 另要求生产端分类和原始画面等证据。display.natural 还要求未辅助、首次运行、新协议、明确同意自然计分和严格模式退出 0。三者均不能取代 metrics 中各自的 eligible。
- display.recovery 记录资源状态。LOCKED_BY_UI 与 RESIDUAL_LEAK 阻止本轮正式计分。退出码为 0、锁页净值为 0、Guest 上报启动均无法单独证明资源已清理。缺少桌面证据时仍核算独立内存、启动及退出指标，已核实的数值保留在审计记录中。
- A 线产生的实测判定若缺少清洁启动、身份及计时凭据，只能评估交互和其它有独立证据的字段。实机重复以宿主冷开机为单位。相同开机内多次启动、重试和辅助恢复不增加独立样本数。

检查实现和测试可从 [序列](../xhyper_bench/reporting/desktop.py)、[判定原件](../xhyper_bench/reporting/display_evidence.py)、[字段复算](../xhyper_bench/reporting/source_records.py)、[导入](../xhyper_bench/reporting/imported.py)与[模拟验收](../tests/android/test_imported_display.py)进入。
