# 五星花定制会计（`wuxinghua-accountant`）

客户专属会计员工包（versioned Mod，`artifact: "employee_pack"`，`public_listing: false`），以 `xc-smart-accountant` v1.1.2 的专业会计系统提示词与三份会计/财管/经济法知识库为底座定制（复制自 `mods/_employees/xc-smart-accountant`，剥离应试策略文件）。所有账务金额用 `Decimal` 计算，LLM 只用于意图补充与自由问答，不口算金额。

## 能力与规则

- **查历史价与产品库**：导入客户工作簿目录（排除 `~$` 锁文件），按五列链 `件数×规格=KG、KG×单价=金额` 与表头锚点定位列；产品主价按「报价优先、正数成交兜底」，匹配优先级 `客户+型号 > 客户+名称+规格`，无型号按行哈希独立保留不互相覆盖，重复导入幂等；退货负数行进 `shipment_items` 不进成交价观察。
- **开送货单**：克隆客户工作簿内送货单模板 sheet 原版式，回填单号/日期/明细数值与人民币大写，先出草稿（`confirm=False` 不写台账）；用户确认后追加到 Mod 数据目录内的**客户台账工作副本**（绝不修改桌面原始 Excel，导入与写入前后校验源文件 sha256）。
- **对账单与收款**：登记收款入 Mod 收款流水与 `AI收款登记表.xlsx`；按客户历史 Word 对账单版式重制已有期间对账单，或承上最近对账单期末欠款 + 已确认开单/收款生成下期对账单（输出 `.docx` + `.xlsx` 并回读校验）。
- **跨文件核查与模板库**：对账单两版比对、当年新增与往年尾款拆分、出货/退货/材料/销售汇总核查（来源标到文件、工作表与行号）；模板库有的单据按原模板克隆，缺失的出显著标注「通用草稿」的参考文件并提示客户提供模板，绝不伪造 `template_id`。

## 运行协议

- 对话入口：`actions.direct_python = {"module": "wuxinghua_accountant", "action": "run", "native_chat": true, "wechat_bridge": true}`，由宿主 `run_native_direct_chat_turn` 按文件路径加载 `backend/employees/wuxinghua_accountant.py`。
- 数据隔离：SQLite 与产出文件落在 `<XCAGI_DATA_DIR 或 ~/.xcagi/data>/wuxinghua-accountant/u_<user_id>/`。
- 微信桥：默认 `wechat_bindings` 为空列表（不接管任何微信消息，不与校园对接员或微信客服冲突）。通过 `set_wechat_targets` 或聊天指令 `绑定微信 <昵称>` 显式配置后：
  - 入站：宿主 `wechat_reception.py` 通用桥仅在 `route_contact` 命中且非群聊时调用 `handle_wechat`；结果写入本包 `outbox` 并返回 `{"action": "queued"}`。
  - 出站：共享桌面微信 outbox 泵经宿主 `campus_outbox_claim` 兜底领取本包队列项，发送结果经 `campus_outbox_ack` 路由回本包 `outbox_ack`（仍需目标在桌面 `wechat-allowlist.json` 允许名单内才会真实发送）。

- **视频全流程扩展**（均先草稿/预览、显式确认后才写 Mod 副本，桌面与源目录原文件 sha256 不变）：
  - 抬头别名映射：`金汉武/金汉武家私` → 台账《侯雪梅.xlsx》（台账 A 列记 `金汉武`、单据抬头 `金汉武家私`），`迎扬/迎扬电视墙家私` → 《迎扬李总.xlsx》；逗号/顿号多行与「N桶」解析，规格按指定或同型号历史众数换算，多轮「第1行规格22」沿用同一草稿单号且不入账；联系人/销售负责人继承原模板。原版单号为 `YY-月份3位码(如012)+当月5位流水+A`（如 `26-01200090A`），跨客户当月递增，可用「设置单号起始 N」或「订单编号 26-…」指定衔接。`D:\...` Windows 路径在本机 macOS 上如实提示不存在并给出目录映射方法，不伪报导入。
  - 折点彩色应收汇总（《侯雪梅.xlsx》`26年回款`）：对话或 `op=discount_summary` 生成「金汉武/名品 90% 折点、不返点全额相加」Mod 副本，保留原彩色区块与预置行（不 `insert_rows` 以免错位右侧区块），另附「折点应收汇总」彩色汇总页并回读校验。
  - 材料采购应付闭环（《26年材料总表.xlsx》）：材料入库（桶×规格×单价或总额、贾总已付同记已付净结存不变）→草稿→「确认材料入账」写 Mod 材料副本；「付材料款」冲减已付/余款/结存；查供应商材料余款、`X月材料月结汇总` 导出与多次增量回读一致。原表 `2026年应付款` 月份列仅到 9 月，超出的月份金额并入小计并在备注与回复中如实注明。
  - 标签（BarTender 工作流）：从《侯雪梅.xlsx》`色漆编号` 读色漆编号↔名称映射；配比哑光默认 `1:0.5:0.2`、亮光默认 `1:0.8:0.2`，生产日期（当天或指定）、净重、检验员自动填充；单张/多张或「按刚才的单做标签」生成 87.5×60mm（1033×709px @300DPI）1:1 版式 PNG、精确页尺寸合并 PDF、BarTender Excel 数据源（`标签数据` sheet 25 列）与 XML Script。「确认打印标签」才调系统 `lp`（无 `lp`/无打印机如实报未出纸）；「把标签发给 <联系人>」经现有 outbox 发 PNG。
  - 微信收文件（**微信发送暂时封锁**）：宿主 `wechat_reception.py` 桥透传 `body.files`（`handle_wechat(..., files=...)`），只读解析发来的 `.xlsx`（自动按文件名在 Downloads/Desktop/Documents 与可配置 `wechat_inbox_dirs` 只读查找），把解析草稿写到桌面 `~/Desktop/五星花会计输出/`（可用 `WUXINGHUA_DESKTOP_OUT_DIR` 覆盖），并在桌面 `微信来件处理回执_u<id>.txt` 留痕；确认入账后写入客户台账 Mod 副本或 Mod 收单登记簿并另复制一份到桌面（`已入账_*.xlsx`）；源 Excel sha256 校验不改动。微信外发默认封锁（KV `wechat_send_blocked` 默认 `true`，`outbox_svc.enqueue`/`outbox_claim` 均拒绝，可用 `op=set_wechat_send_blocked` 或 KV 改 `false` 临时解封）：任何「发给微信/把标签发给/确认并发给」在封锁期间都改为把文件放桌面，不发送微信消息或文件。

## 成熟组件复用与许可证

- Excel 模板克隆与台账副本写入：`openpyxl`（锁定测试版本 `3.1.5`，参考仓库 https://foss.heptapod.net/openpyxl/openpyxl ，许可证 MIT）。
- Word 对账单解析与行样式克隆：`python-docx`（锁定测试版本 `1.2.0`，参考仓库 https://github.com/python-openxml/python-docx ，许可证 MIT）。
- 标签 1:1 位图渲染：`Pillow`（测试版本 `13.0.0`，参考仓库 https://github.com/python-pillow/Pillow ，许可证 MIT-CMU）。
- 标签精确 87.5×60mm 页尺寸 PDF 拼版：`reportlab`（测试版本 `5.0.0`，参考仓库 https://github.com/MrBitBucket/reportlab-mirror ，许可证 BSD-3-Clause）。
- BarTender 选型说明：现场 BarTender `.btw` 为闭源二进制格式，且标签版式是固定现场模板；不开源生态中没有可离线直接改写 `.btw` 模板的维护中开源库，故不改写 `.btw` 二进制，而以 Pillow/reportlab 按现场 1:1 版式直出可校验 PNG/PDF，同时导出 BarTender 标准 `Database Field` Excel 数据源与 XML Script 供现场 BarTender 导入打印。
- 选择原因：直接复用桌面既有 `.xlsx`/`.docx` 文件与合并单元格/样式结构，确定性高且可逐格回读验证；产品侧仅保留账号隔离、确认闸、口径规则与来源追溯薄层代码。

## 测试

在 `xc/` 下运行：`pytest tests/test_wuxinghua_accountant.py tests/test_wuxinghua_gaps.py tests/test_wechat_reception.py`（依赖桌面业务文件的用例在无对应桌面文件的机器上自动跳过，且测试全程隔离 `XCAGI_DATA_DIR`）。
