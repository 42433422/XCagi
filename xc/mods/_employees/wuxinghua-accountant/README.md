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

## 成熟组件复用与许可证

- Excel 模板克隆与台账副本写入：`openpyxl`（锁定测试版本 `3.1.5`，参考仓库 https://foss.heptapod.net/openpyxl/openpyxl ，许可证 MIT）。
- Word 对账单解析与行样式克隆：`python-docx`（锁定测试版本 `1.2.0`，参考仓库 https://github.com/python-openxml/python-docx ，许可证 MIT）。
- 选择原因：直接复用桌面既有 `.xlsx`/`.docx` 文件与合并单元格/样式结构，确定性高且可逐格回读验证；产品侧仅保留账号隔离、确认闸、口径规则与来源追溯薄层代码。

## 测试

在 `xc/` 下运行：`pytest tests/test_wuxinghua_accountant.py tests/test_wechat_reception.py`。
