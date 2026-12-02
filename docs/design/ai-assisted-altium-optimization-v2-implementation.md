# 优化方案 v2 实施记录：S0 + S1

> - 日期：2026-11-05
> - 对应设计：[ai-assisted-altium-optimization-v2.md](ai-assisted-altium-optimization-v2.md)
> - 实施范围：设计文档第 10 节指定的首批范围 **S0（数据语义与执行可靠性）+ S1（只读审查 MVP）**
> - 额外完成：S2 的原生 ERC/DRC 报告导入与磁盘制造产物清单（仍需真机样本验收）
> - 未实施：S2 OutJob 真机执行、S3 局部几何与任务级辅助、S4 长尾扩展（设计文档明确不作为首批完成条件）

## 0. 与设计文档的对照

| 设计文档章节 | 状态 | 说明 |
| --- | --- | --- |
| §2.2 A 实时网络语义 | ✅ | 只用 `labelOccurrenceCount`，返回 scope/connectivityKind/completeness |
| §2.2 B 审批对象绑定 | ✅ | 不可变提案绑定连接/文档/参数 hash/过期时间；刷新后可从服务端恢复 |
| §2.2 C 审计晚于副作用 | ✅ | 先落 `executing` 意图再下发；operationId 全链路；同键不同参数 409 |
| §2.2 D 文件桥关联/并发/完整帧 | ✅ | 跨进程锁、原子发布、ID 严格匹配、END 完整帧、迟到响应归档、超时 unknown |
| §2.2 E 已执行/已验证/已撤销分离 | ✅ | verified/unverified/verification_failed/unknown 状态；撤销必须读回 |
| §2.2 F 单位正确性 | ⚠️ 代码契约已声明，真机对照未做 | 单位随查询返回；需 Windows+Altium 独立读数验证 |
| §2.2 G 上下文与视觉通道 | ✅ | 双来源注入、总预算裁剪、工具结果摘要、provider 图像内容块 |
| §5 数据契约/分层采集 | ✅ D0/D1 + D2 位姿 | 来源/能力/缺失/完整性/单位/证据；D2 元件位姿已采集但 `unitsVerified=false`；D3 未承诺 |
| §6 技能与分析器 | ✅ | 契约字段、可信分析器、数据门禁、缺数据状态、规则配置/豁免、BOM/连通性/版本影响/局部位姿技能 |
| §7 查询与脚本分级 | ✅ 首期 | 结构化查询 + 受审查固定命令/模板；自由代码延期 |
| §7.4 协议可靠性 | ✅ | v2 类型化、完整帧、单执行者、迟到响应、未知状态 |
| §7.5 Undo/补偿/恢复 | ⚠️ 部分 | 确定性逆命令与严格回读已实现；跨命令 ACID / 恢复点未承诺 |
| §8 提案与状态机 | ✅ | 提案/审批/attempt/审计状态；TaskRun 未单独建模 |
| §9.1 RAG | ⛔ 未实施 | 属于后续阶段，需要授权资料与检索基础设施 |
| §9.2 对象可追踪 | ✅ 首期 | findingId/objectRefs/evidenceRefs/规则版本；画布精确选中未做 |
| §10.1 第一个只读闭环 | ✅ | 固定快照 → 规则/分析器 → findings → 证据 → 报告 |
| §10.2 第一个可靠写闭环 | ✅ | 提案 → 审批 → 执行 → 回读 → 撤销；真机演练待做 |
| §11 评测/演练 | ⚠️ 部分 | 规则金标准、契约、故障注入测试已补；Windows 真机矩阵与 LLM 任务评测待补 |
| §12 修改位置 | ✅ | 主要落点均已更新 |

## 1. 已落地能力

### S0 数据语义与执行可靠性

| 项 | 实现 | 落点 |
| --- | --- | --- |
| 实时网络语义澄清 | 桥/gateway 只输出 `labelOccurrenceCount`，返回 `scope=current_schematic_sheet`、`connectivityKind=label_occurrences`、`completeness=partial`、`pinCountAvailable=false`；AI 上下文与离线审查均不再把标签次数当引脚数 | `gateway/altium_gateway/commands.py`、`AIDriveBridge.pas`、`design_context.py` |
| 数据来源契约 | 离线快照/实时摘要统一携带 project/document/snapshot、`capturedAt`、`capabilities`、`missingFields`、`completeness`、`units`、`netSemantics`、`evidenceRefs` | `backend/app/services/files/contracts.py` |
| 采集与渲染解耦 | PCB 统计/板框在关闭 SVG 渲染时仍会采集；快照 schema 升级为 `aidrive.snapshot.v1` 并新增能力声明 | `altium_files_worker.py` |
| 审批对象绑定 | 新增不可变 `AltChangeProposal`：连接、文档、参数 hash、预览、过期时间；审批 hash 与执行参数必须一致；切换文档/过期/参数变化均拒绝执行 | `models/altium/proposal.py`、`services/altium/proposals.py`、`routers/altium/connections.py` |
| 执行前记录与操作 ID | 写命令先插入 `executing` 意图再下发；`operationId` 贯穿后端→gateway→桥；同 requestId 不同参数返回 409，不重放不相干结果 | `services/altium/audit.py`、`gateway/protocol.py` |
| 状态机 | `executing → executed / failed / unknown / unverified / verification_failed / manual_review → undone`；`unknown`/`unverified` 不可直接撤销，同对象后续写入由写前闸口硬阻断（见「不可信写入的阻断与对账」行） | `services/altium/audit.py`、`verification.py`、`reconcile.py` |
| 文件桥可靠性 | 跨进程锁文件、临时文件原子发布、请求 ID 严格匹配、END 完整帧校验、`response.done` 完成标记、迟到响应归档、超时进入 unknown 并移出固定请求路径 | `gateway/drivers/file_bridge.py`、`protocol.py`、`AIDriveBridge.pas` |
| 桥侧邻接前置检查 | move/rotate 支持 `expect_x/expect_y/expect_rotation`，在修改前一刻比对当前状态，缩小竞态窗口 | `AIDriveBridge.pas`、`commands.py` |
| 协议类型化与转义 | v2 行式协议使用 `s:/i:/f:/b:` 类型前缀与 UTF-8 `%XX` 转义；`001` 网络名保持字符串；竖线/等号/换行可往返 | `gateway/protocol.py` |
| 撤销严格化 | 读不到当前状态即 409；撤销回读验证通过才标记 `undone`；未验证时保留原记录可处理 | `services/altium/audit.py` |
| 崩溃/回执丢失对账 | 启动时把长时间停在 `executing` 的审计与提案标为 `unknown`，只改状态、不自动重发 | `main.py`、`reconcile_stale_*` |
| 上下文准确性 | 离线工程与实时连接可同时注入；历史按总字符预算裁剪；工具结果超限转摘要；截图按 provider 转为真正的图像内容块 | `orchestrator.py` |
| D2 元件位姿 | worker 从 PcbDoc 提取元件原点/旋转/层/唯一 ID；查询工具与中心距离/邻近筛选明确标注 `category=heuristic` 与 `unitsVerified=false`；`layout-assist` 契约技能只做只读参考 | `altium_files_worker.py`、`design_tools.py`、`seed_data.py` |

### S1 只读审查 MVP

| 项 | 实现 | 落点 |
| --- | --- | --- |
| 审查运行状态 | `completed / partial / blocked / failed` 与规则状态 `pass / fail / not_applicable / insufficient_data` 分离；缺数据不再等于「未发现问题」 | `services/files/review.py`、`routers/files/reviews.py` |
| 证据化 findings | 每条 finding 含 `findingId`、`ruleId/ruleVersion`、`category`、`objectRefs`、`evidenceRefs`、`snapshotId`、`actual/expected/unit` | `review.py` |
| 规则目录与分析器 | 13 条既有规则保留行为基线，新增规则元数据；`bom_consistency_v1` / `connectivity_consistency_v1` / `board_consistency_v1` / `parse_integrity_v1` 可被技能引用并按子集执行 | `review.py`、`seed_data.py` |
| 版本影响分析 | `get_version_diff` 只接受两个明确版本，返回元件/网络/BOM/板框差异与证据引用；`version-impact-analysis` 技能在少于两个版本时被数据门禁阻断 | `design_tools.py`、`seed_data.py` |
| 规则配置 | 项目级 `GET/PUT /files/projects/{id}/review-config`：启用/禁用规则、严重级别覆盖、阈值；算法仍为受审查的 Python 实现，配置不改变规则算法 | `review.py`、`routers/files/reviews.py` |
| 技能任务契约 | 技能支持 version、contract_version、requires_capabilities、analyzer_ids、output_schema、risk_class、on_missing_data、eval_set；`contract_version=1` 时空工具集表示「无额外授权」 | `models/ai/assistant.py`、`routers/ai/skills.py`、`seed_data.py` |
| 首批技能 | `schematic-review` 升级为 v2.0.0 契约技能；新增 `bom-consistency`、`layout-assist`、`version-impact-analysis` 契约技能；旧系统技能做显式契约补齐，不覆盖用户提示词 | `seed_data.py` |
| 技能数据门禁 | 契约技能缺少所需能力时整轮剔除：不注入模板、不授予其独占工具；提示词明确「不得给出已检查/无问题」 | `orchestrator.py`、`test_skill_gate.py` |
| 查询工具 | 所有离线查询返回来源契约；新增 `get_design_capabilities`；`get_review_findings` 返回运行状态、规则状态、证据与缺失数据 | `ai_tools/design_tools.py` |
| 前端证据化审查 | 展示运行状态、规则运行状态、证据引用、缺失数据提示；`partial/blocked` 不再显示绿色「未发现问题」 | `frontend/src/components/ReviewPanel.tsx` |
| 写操作前端链路 | 确认按钮改为「创建提案 → 审批 → 执行」，展示提案 ID、文档、风险、过期时间与验证状态 | `frontend/src/pages/WorkbenchPage.tsx` |
| 规则豁免 | `POST/GET/DELETE /files/projects/{id}/review-exemptions`：绑定规则/对象/快照版本/理由/批准人；仅当前版本 active 记录生效，撤销后重新报告 | `models/files/review_exemption.py`、`routers/files/reviews.py`、`review.py` |
| 结构化输出校验 | `POST /files/projects/{id}/reviews/{run_id}/validate` 校验 `design_review_v1`：findingId 必须存在，规则版本/级别/测量值/证据引用不得被模型改写 | `services/files/review_output.py`、`routers/files/reviews.py` |
| 原生报告接入（S2 部分） | 导入 Altium ERC/DRC 文本报告，绑定快照版本/目标文档；解析失败或无法绑定设计时 `evidenceUsable=false`，不产生「通过」结论；原生 findings 以 `category=native` 合并到统一审查 | `services/files/native_reports.py`、`routers/files/reviews.py`、`models/files/native_report.py` |
| 不可信写入的阻断与对账（S0 §8.1/§8.2/§11.2） | 此前 `audit.py` 与 README 都写着「阻断后续串联写入」，但只有提示词回喂，没有闸口。现在：写前闸口按对象（对象不可识别时退化到文档）拒绝叠加 `unknown/unverified/verification_failed` 的后续写入并返回 409；`GET .../commands/unresolved` 列清单；`POST .../commands/audit/{id}/reconcile` 读回并同时比对目标与执行前状态，结论 `applied→executed`、`unchanged→failed`、`drift→verification_failed`、`unreadable/inconclusive` 保持原状态与阻断（读不回或缺执行前快照时不做归因）；`POST .../manual-resolution` 记录人/时间/理由标为 `manual_review` 解除阻断但不标记已验证，原提案不得再执行；撤销路径不受闸口限制即为出口 | `services/altium/reconcile.py`、`services/altium/verification.py`（`reconcile_state`）、`services/altium/proposals.py`、`routers/altium/connections.py`、`tests/test_write_reconcile.py` |
| 制造产物清单（S2 部分） | 扫描工程目录登记 OutJob 真实产出的 Gerber/钻孔/贴片坐标（含 sha256、相对路径、修改时间）；缺类别、产物早于快照版本、只有 OutJob 配置都显式阻断 `releaseReady`；软链逃逸与深度受限。`configs_only` 与必需三类别（Gerber/NC Drill/贴片坐标）缺一不可放行 | `services/files/artifacts.py`、`routers/files/exports.py`（`GET /files/projects/{id}/exports/artifacts`） |
| 评测 | 规则金标准保留；新增缺数据板、审查契约测试、协议/提案/未知状态测试、原生报告解析/绑定测试，以及不可信写入测试：同对象叠加写被 409 阻断、跨位号不阻断、对账 `applied/unchanged/drift/unreadable/inconclusive` 五类结论各自的状态与阻断后果、对账读回不得携带过期 `expect_*`、人工收尾解除阻断但不标记已验证 | `backend/tests/`、`docs/evals/README.md` |

## 2. 验收命令

```bash
# gateway
cd gateway && ./.venv-gw/bin/python -m pytest tests -q

# backend（需要隔离测试库）
cd backend
TEST_DATABASE_URL='postgresql+asyncpg://postgres:postgres@127.0.0.1:5432/ai_drive_eda_test' \
  python -m pytest tests -q

# frontend
cd frontend && npx tsc -b && npm test
```

## 3. 明确未完成 / 需真机验证

以下事项依赖 Windows + Altium 真机或后续阶段，本次没有宣称已完成：

- 在 Altium 中真正运行 OutJob 产出 Gerber/钻孔（以及自动触发原生 ERC/DRC 检查）仍未实现，需要 Windows + Altium 真机；本次只交付「产物落盘后的登记与就绪判定」和「已有报告的导入与证据合并」。
- 原生 ERC/DRC 报告导入已实现解析、版本绑定、证据合并与「解析失败不算通过」语义，但报告字段语法按宽松匹配实现，仍需目标 Altium 版本真实报告样本验证键名兼容性（未识别键名已记入 `stats.unrecognizedKeys`）。
- 真实工程的单位、精度、旋转跨 0°、底层元件独立对照（需要 Altium 界面/原生报告）。
- Undo 分组、异常清理路径、`PreProcess/PostProcess` 崩溃恢复的真机演练。
- D3 走线/铜区/规则作用域几何、约束化布局候选、批量串行编辑与补偿（S3）；D2 元件位姿已采集但单位/精度仍需 Altium 独立对照。
- 隔离代码执行、Parquet/DuckDB、图数据库、向量检索、多 Agent（S4，按需求另行立项）。
- 对账（`reconcile`）的读回口径来自 gateway 的 dry-run 查询，与写命令使用的是同一条读数路径；真机上若两侧读数本身有偏差（单位、角度回卷、原点定义），`drift`/`unchanged` 判定需要 Windows + Altium 独立对照后才可信。`manual_review` 只表示「人给出了处理结论并解除阻断」，不代表该次写入已被验证。
- 「未解决写入清单 + 读回对账 + 人工收尾」目前只有 API 与 AI 提示文案，前端工作台没有入口；用户在 UI 上收到 409 后需要自行按文案里的路径处理。
- 文件桥 v2 的 Windows 端原子重命名/完成标记行为已在代码中实现，但需在目标 Windows 版本验证；`response.done` 缺失时网关仍以「完整帧 + ID 匹配」兼容旧桥。

## 4. 兼容性与迁移

- 数据库迁移：`0007_execution_contracts`（提案表、审计操作字段、技能契约、审查运行状态）。
- 既有 `ai_skills` 以 `contract_version=0` 保持旧语义；仅系统技能在种子阶段补齐契约字段，用户提示词不被覆盖。
- `/altium/connections/{id}/command` 的写命令现在要求 `proposalId`；读命令与旧 MCP 直连 gateway 的调用方式不变。
- 审查规则集版本从 `p2.0` 升至 `p3.0`，历史 `ReviewRun` 保留原版本号，不会被重写。
- 写前闸口是行为变更：同一连接、同一对象（位号/网络）上存在 `unknown/unverified/verification_failed` 的元件移动/旋转记录时，对该对象的新提案在**执行阶段**返回 409（提案仍可创建与审批，因为预览本身是只读的）；高亮等视觉命令与撤销调用不受限制。`manual_review` 是 `alt_command_audits.status` 的新取值（列为 `String(20)`），不需要额外迁移，但按状态过滤的旧代码需把它当作终态。
