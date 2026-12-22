# PM 工作台与 API

[返回首页](../README.md) · [开发指南](development.md) · [Trip 自动交付](trip-delivery.md)

## 引擎与凭据

从左侧导航底部的 **引擎与 API** 检查本机引擎。点击实测会调用模型。离线演练使用内置脚本，可以直接跳过引擎配置。

侧栏底部的 **新会话默认模型** 用于以后的会话。进入已有真实会话后，点输入框旁的模型名可调整 **当前会话模型**、[任务档位](routing.md)或成员绑定。侧栏收起时，仍可用左下角的图标打开默认模型设置、切换主题或锁定退出。

| 引擎 | 启动和回退方式 |
| --- | --- |
| Codex · `codex` | 优先 `codex app-server --stdio`，初始化不可用时回退到 `codex exec`。沿用本机 Codex 的 `model_provider` 及自定义网关。 |
| Antigravity · `antigravity` | 优先 `agy acp --stdio`，初始化不可用时回退到 Headless（`stream-json`）。仅在没有 CLI 时尝试已安装的 Python SDK。 |
| OpenAI 兼容 API · `custom_api` | 工作台提供 OpenAI、DeepSeek、OpenRouter、硅基流动等预设，也可填写自己的服务地址。 |

两种本机引擎按项目和角色复用只读会话，空闲 5 分钟或累计 12 次调用后轮换。更换模型、快照变化或重启后，系统通过 SQLite 中的摘要和近期消息交接。认证或策略错误不会触发回退，已发出的任务不会自动重试。Linux 上 Codex 沙箱无法隔离读写时，仍可只读讨论，依赖该沙箱的开发任务会暂停。

### 使用环境文件

按 [`.env.example`](../.env.example) 在本地创建 `.env`，填入实际密钥。已有配置时直接编辑原文件。接入第三方服务时同时核对密钥、地址和模型名。

```env
OPENAI_API_KEY=your-api-key-here
# 留空走 OpenAI 官方。填写自定义地址接入第三方兼容 API
OPENAI_BASE_URL=
OPENAI_MODEL=gpt-4.1-mini
```

```bash
pm-orchestrator serve --workspace ../pm-demo --env-file .env
```

工作台保存的 API 密钥优先，配置文件权限为 `0600`，界面只显示掩码。使用环境文件时，`--env-file` 优先于自动选择。未指定文件时，先查目标项目的 `.env`。如果其中没有密钥，则整体回退到启动工作区的 `.env`，避免把启动密钥发往另一个网关。进程环境变量会覆盖文件中的对应值。

### 工作区与访问控制

`--workspace` 指定启动工作区。会话、历史记录和本地设置保存在工作区的 `.pm-agent/` 下。Web 演练使用其中的 `demos/` 目录。真实会话可以切换到其他项目，也可以选择新建目录。只允许访问指定目录时，设置 `PM_ALLOWED_WORKSPACE_ROOTS`，多个根目录按操作系统的路径分隔符分开。

服务默认监听 `127.0.0.1:8765`。如需启用登录，使用 `--auto-token`。未另行指定令牌或文件时，服务会在启动工作区的 `.pm-agent/auth_token` 中生成并保留令牌。也可用 `--auth-token-file`、`PM_AUTH_TOKEN_FILE` 或 `PM_AUTH_TOKEN`。请勿将令牌、私有配置或会话数据库提交到仓库。

单用户模式下，点击「批准并恢复」后会再次显示操作、目标环境和制品版本。核对无误后点「确认批准」。共享工作台需要区分审批人时，设置宿主进程的 `PM_APPROVERS_FILE`。审批卡会要求个人令牌，并按目标目录、项目和环境核对权限。详见 [个人审批身份](permissions.md#个人审批身份)。

## 执行模式

工作台打开工作区时优先进入[主会话](assistant.md)。在「智能」模式提问，PM 可以直接回答。明确要求改动时，PM 可以起草计划，等你确认。选「对话」只讨论，选「规划」明确请求草稿。执行中可以继续讨论后续需求。自动交付需要单独配置和授权，详见 [Trip 自动交付](trip-delivery.md)。

新建会话时可以选择 `auto`、`greenfield`、`modify` 或 `refactor`，分别用于自动判断、新建项目、修改代码和重构。重构任务可查看行为保留约定（`PreservationContract`）、基线测试（`BaselineRun`）和实际文件差异。

默认启用 PM、开发、UI 和架构四个角色。轻量模式不进行独立 QA 签核或多轮返工，高危操作仍需人工审批。只有一个实现负责人时，测试文件随业务代码一起修改。多个独立模块并行时，单独负责测试文件的成员会等相关实现全部交付后再启动。隔离副本中的 Python 测试缓存不会写回工作区。

运维、QA、安全、文档和工单系统可分别开启。设置保存在启动工作区的 `.pm-agent/features.json`。没有保存的配置时，可以用环境变量 `PM_FEATURES_PRESET=full` 启用完整流程，或用 `PM_ENABLE_DEVOPS`、`PM_ENABLE_QA`、`PM_ENABLE_SECURITY`、`PM_ENABLE_DOCS`、`PM_ENABLE_WORK_ORDERS` 分别设置为 `1` 或 `0`。四个离线演示场景始终使用完整流程。

独立 QA 同时依赖测试角色和工单系统。仅打开 QA 时，轻量模式仍只进行开发自测。需要独立验收时先绑定不同的开发模型和复核模型，涉及权限时建议启用安全角色。确认计划前留意模块和模型提示。遇到模型冲突时，等会话停止后更换复核模型，按提示从已有候选继续。详见 [跨模型代码复核](cross-review.md)。

「证据与审批」可逐项查看开发自测、静态检查或命令实测，以及检查命令、退出码、模型身份和临时授权。QA 与 PM 使用本批次开始时的文件状态查看差异。代码、规格或执行轮次变化后，旧报告仅供追溯。涉及权限、迁移、发布和重构等变更时，请先配置独立验证。详见 [任务授权与验收](permissions.md)。

启用完整流程后，Web 真实会话按任务决定开工前的准备工作。

| 任务 | 确认后如何开工 |
| --- | --- |
| 修改按钮文案等低风险变更 | PM 列出验收项和负责人，从确认计划直接生成工单，开发完成后由 QA 验证 |
| 多项独立变更 | 每个验收项有唯一负责人、各自写入范围明确且互不冲突时，可直接分派，支持隔离的引擎可并行执行 |
| 涉及共享接口、权限、迁移、核心流程、发布、重构或有未决问题 | PM 整理规格，按需要安排定向签核、契约检查和重构基线。无法确认分工时也走此流程 |

直接派工仍保存版本化规格和审计事件。计划卡显示[派工预览](assistant.md#确认前看什么)时，确认的成员、任务范围和模型配置会随计划一起校验。实际文件变更会再次检查范围和风险，必要时补充专业复核。CLI 和离线演练保留原有立项流程。

## 进度和智能看板

左侧导航可以在对话、看板、工单、方案和证据之间切换。手机点左上角菜单展开，桌面点左上角按钮收起或展开会话列表。按 Ctrl + K 或 ⌘ + K 直接搜索。查看同一会话的其他页面或成员记录时，PM 输入框的未发送文字和附件会保留在当前页面内存中。切换会话、切换工作区、刷新页面或锁定退出后会清空。

工作台先显示最近 80 条消息。向上翻到顶部可[加载更早的消息](history.md)。项目检查器中的[模型用量](usage.md)按需查询调用次数、已上报的 Token 和缓存数据。在模型选择的「应用范围」切到「默认模型」，可将每轮咨询人数设为 0 到 3。

PM 对话和成员记录在工作时显示最近三项进度和已用时间，点「查看全部」可回看本轮记录。工具活动只显示动作类别，测试结束不代表测试已通过。向上翻阅历史时，新进展会显示在输入区上方，点提示可回到最新位置。

成员页从最新任务的开头展示目标、实施步骤和交付结果。「验收明细」按任务对应的规格版本列出要求，「分工与文件范围」保留分工说明和允许改动的路径。

点左侧的「看板」进入智能看板。宽屏下也可以用对话页右上角的看板图标。从空白对话进入时，在看板顶部选择要查看的会话。选择成员追踪收发记录，点转交记录查看两位成员的支援往来。交互数按整段会话统计，排除工具活动、人工审批和单方决策。工单进度、依赖和阻塞只看当前批次。看板复用实时事件流，无额外模型调用。

PM 按需请求受控文件片段，可并行咨询最多三位成员。消息支持最多三个 PNG、JPEG、WebP 或 UTF-8 文本附件。原件只发给本轮参与的引擎，历史保存文件名及对话摘要。新的咨询事件保存发给对方的问答摘录，每条最多 1,200 字，遮盖常见凭据，含附件的咨询跳过正文。旧记录缺少的正文或时间会标明，私有记忆和模型推理不会写入看板。

智能看板的「本轮求助」按请求号保留转交、接收、答复和解决状态。目标成员已提交时，可以通过只读答疑单补充回复。详情见 [成员求助与交接](handoff.md)。

真实会话可从聊天页右上角的项目检查器打开「记忆与待办」。在这里检索来源、确认团队决策、指定负责人，或查看成员交接摘要的更新时间。确认计划时会固定本轮采用的决策版本。详情见 [项目记忆与待办](memory.md)。

### 并发和超时

Codex / Antigravity 使用隔离副本，主控按完成顺序校验并写入。范围重叠、发布和自定义 API 施工仍串行。

在「引擎与 API」调整并发。同一服务各工作区共用上限，默认全局 8、Codex 6、Antigravity 2、自定义 API 4。额度大于 1 时，全局和 PM 所用引擎各留出同一个对话名额。设置即时生效，不打断现有调用。自适应模式下，收到 429 后临时降低对应引擎上限并逐渐恢复。持续高 CPU 或低内存时暂缓新后台调用。设置位于启动工作区的 `.pm-agent/concurrency.json`。

Codex / Antigravity 单次调用默认连续 5 分钟无有效活动或累计 30 分钟超时。工具活动和模型增量可续空闲时限，进度事件不包含模型推理原文。时间限制不针对整个项目。Codex 继承全局思考强度时，开发、UI、QA、运维最高 high，文档最高 medium（按模型支持档位选择）。显式角色绑定、PM、架构和 Fast 设置不变。

## 中断后继续

排队列表显示每条消息的模式和当前状态。点击消息可展开全文。要撤回排队消息，点右侧的 × 并选择「确认移除」。停止当前回复会暂停队列，待发消息仍然保留。

断线时工作台会重新读取状态。发送失败的排队消息会暂停，核对会话后可手动重试或取消。详情和事件流省略内部文件哈希清单 `batch_base_files`，服务端保留完整断点，文件差异仍通过 `latest_changeset` 提供。

详情返回 `resume_available: true` 时，按阶段选择「继续派工」「继续规划」「继续评审」或「继续施工」（`POST /api/projects/{id}/resume`，请求体 `{}`）。只读选角遇到限流、中断或停止后，可以沿用原确认继续派工。首轮评审后的汇总中断可保留异议继续修订。施工中以已保存的交付为断点，本机隔离任务在写回和宿主操作前停止或遇到 429 时，可重新执行已丢弃的副本。不会自动重发模型请求。工作区快照、确认范围或规格不一致，或存在待审批、外部操作待核对等情况时拒绝续跑。

其他项目正在使用同一目录时，确认和续跑会保留原计划及断点，工作台会在目录空闲后刷新。执行期间切换了工单系统开关，需要恢复原模式才能续跑或批准操作。没有可用断点时，点击「重新规划」，PM 会参考上次受阻原因和最新文件整理剩余工作，等你确认后再开工。

施工期间可以同时讨论下一版。PM 根据已确认方案、进度和对话记录整理后续想法，不读取正在改写的文件，不扩大本次授权。执行结束后可用「规划下一版」结合最新代码生成新草稿，再次确认才会施工。停止讨论与停止施工相互独立，停止不撤销已写入的改动。

普通文字消息按会话保存在服务端，刷新、切换成员或重启后仍可查看。每个会话最多保留 100 条待发消息。打开聊天页时会按顺序发送。停止讨论或点击「暂停排队」后，可以从队首逐条手动继续或取消。每条消息按编号去重。附件、审批、自动执行、恢复和发布请求不进入自动发送队列。

## 返工与浏览器验证

启用工单系统后，Web 端确认计划时可为本批每张工单设置 1 至 20 次返工额度，默认 5 次。已确认工单保留原额度。PM 只派发终审明确要求修复的工单。对有写入权限的开发工单，按关联验收项比较历史最佳结果，优先看已验证项是否增加，数量持平时看失败项是否减少。代码快照不变不算改善。连续两轮没有改善或达到上限时暂停。

在 PM 对话、智能看板或工单页展开「追加返工」，核对工单，可选填复现信息，确认本次每单允许再修 1 至 5 次。每次追加都会重新计算连续无进展次数。服务端按原工单、文件权限、终审编号与快照复核，审批、目录变化和外部操作异常不会被自动放行。API 在确认计划时接受 `rework_limit`。会话详情的 `extra_rework_order_ids` 列出可选工单，向 `/resume` 提交 `extra_rework`，包含 `review_id`、`snapshot_hash`、`order_ids`、`attempts` 和可选 `note`。

使用 Python Playwright 的项目需要在项目虚拟环境中安装 `playwright`，用工作台运行账户执行 `.venv/bin/python -m playwright install chromium --only-shell`，并安装 Chromium 系统依赖。Linux 宿主回归可以只读使用项目外的 `ms-playwright` 浏览器缓存目录。可用默认目录，或将 `PLAYWRIGHT_BROWSERS_PATH` 设为名称为 `ms-playwright` 的无链接绝对路径。副本使用独立 HOME。宿主命令禁止联网，也会限制进程操作，依赖本地服务或完整浏览器环境的测试可能无法运行。需要这些条件时，应另行在获授权的环境收集证据，不能将跳过项当作通过。

## 命令行

在安装好 PM 的虚拟环境里运行以下命令。`roles` 和 `harnesses` 分别列出启用的角色和检测到的引擎。

```bash
pm-orchestrator roles
pm-orchestrator harnesses
pm-orchestrator demo --scenario full_team
```

`start` 会在真实工作区执行任务。下表用 `./my-app` 表示目标仓库，将 `PROJECT_ID` 和 `APPROVAL_ID` 换成实际编号。审批前核对操作、目标环境和影响范围。

| 操作 | 示例 |
| --- | --- |
| 修改已有项目 | `pm-orchestrator start "给列表页增加标签筛选" --intent modify --workspace ./my-app` |
| 重构 | `pm-orchestrator start "拆分鉴权模块并保持接口兼容" --intent refactor --workspace ./my-app` |
| 查看状态 | `pm-orchestrator status PROJECT_ID --workspace ./my-app` |
| 查看方案 | `pm-orchestrator spec PROJECT_ID --workspace ./my-app` |
| 查看工作区主会话 | `pm-orchestrator status --primary --workspace ./my-app` 或 `pm-orchestrator spec --primary --workspace ./my-app` |
| 批准操作 | `pm-orchestrator approve PROJECT_ID APPROVAL_ID --workspace ./my-app` |
| 仅重试独立复核 | `pm-orchestrator review PROJECT_ID --review-model reviewer-model --workspace ./my-app` |
| 增量迭代 | `pm-orchestrator iterate PROJECT_ID "将筛选栏移到顶部并补回归测试" --workspace ./my-app` |

对于在 Web 中创建的会话，CLI 的 `--workspace` 指向存放会话数据库的目录。审批会自动使用会话绑定的项目目录和已确认的写入范围。如果 Web 服务启动时指定了外部配置文件，在另一个进程中使用 CLI 时也需传入相同的 `--env-file`。要继续修改这类项目，请在工作台中选择「规划下一版」并确认新范围。直接使用 `iterate` 适用于 CLI 立项和离线演练。

## Web API

使用 `POST /api/projects` 创建会话。真实任务需要 `"mode": "live"` 和非空的 `user_request`。`workflow` 默认为 `plan`，仅讨论时使用 `chat`，智能判断使用 `assistant`。首次建立或切换主会话见[主助手接口](assistant.md#接口)。下面的请求会创建一个离线演示。

```bash
curl -sS http://127.0.0.1:8765/api/projects \
  -H 'Content-Type: application/json' \
  -d '{"mode":"demo","demo_scenario":"button","sync":true}'
```

启用登录时，受保护的请求需要携带登录 Cookie、`Authorization: Bearer <token>` 或 `X-PM-Token`。表中的短路径相对于 `/api/projects/{id}`。

| 方法和路径 | 用途 |
| --- | --- |
| `GET /api/projects/{id}` | 查看 `executing` 和 `discussing`。`current_order_ids` 只含当前批次，`view.work_orders` 保留历史。 |
| `POST /turn` | 提交 `text` 和 `mode`（`assistant`、`chat` 或 `plan`），继续讨论或制定计划。 |
| `POST /history` | 按序号读取[早期消息或事件](history.md)，可与 `X-PM-History-Limit` 配合使用。 |
| `POST /usage` | 按成员、模型、阶段或执行轮次查询[用量](usage.md)。 |
| `POST /queue` | 排队、暂停、取消或发送普通文字。传 `queue_action`（`add`、`pause`、`cancel`、`send`）、`workspace`、`created_at` 和 `queued_id`。新增时带 `text` 和 `mode`。 |
| `POST /memory/search`、`POST /memory`、`POST /memory/forget` | [检索和管理项目记忆](memory.md#存储与接口)。 |
| `POST /execute` | 提交 `plan` 字段，值为详情中完整的 `workflow.plan` 对象。 |
| `POST /stop?lane=discussion` | 停止讨论。`lane=execution` 停止执行，省略 `lane` 则停止两者。 |
| `POST /resume` | 以 `{}` 请求从可用断点继续。追加返工的请求字段见上文。 |
| `GET /events/stream` | 订阅事件和已保存的消息。 |

工作台通过 `GET /api/projects/{id}/events/stream?after_seq=0&after_message_seq=0` 订阅事件和已保存的完整消息。两类记录独立计数，断线时按 `Last-Event-ID` 中的「事件序号.消息序号」续传。仅传 `after_seq` 的旧客户端继续接收原有事件和数字序号。心跳只表示连接可用，不计入工作进度。

演示和命令行沿用各自的工作流。生产交付接口及其授权边界见 [Trip 自动交付](trip-delivery.md)。
