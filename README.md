# PM Orchestrator

用一句话告诉 PM 想改什么。PM 先给出计划和允许写入的范围，确认后再安排开发。可以从零新建项目、修改已有代码，或在保持行为兼容的前提下重构。

## 从一次会话开始

1. **准备**　新建会话，选择工作区，描述需求。默认先规划，也可以只对话。确认前可以调整计划，PM 只读查看项目，不改文件、不跑测试。引擎、模型、角色分配和变更意图都在「高级设置」中。
2. **执行**　核对计划与写入范围，点击「确认并开工」。每次确认只对展示的版本、快照和范围生效。高危操作仍需单独审批。
3. **验收**　默认使用轻量执行，PM 汇总实现成员的交付和未解决问题。需要独立 QA 时，在「引擎与 API → 模块开关」同时开启测试角色和工单系统。代码验收和生产部署分别记录。

### Trip 自动交付

在已登录的工作台切到已授权的 Trip 工作区，选择「自动交付」并发送需求。授权只对本条需求有效。PM 生成新计划并核对范围、快照和沙箱后开工。如果有必须回答的问题，计划会停在讨论阶段。也可以先用「计划」检查方案，点击「确认并开工」后进入同一交付流程。普通对话、演示项目和其他工作区不会触发发布。

工作台分别记录代码验收与上线结果。服务按本批验收差异创建临时 Git 索引，允许交付的路径为 `src/travel_agent`、`tests` 和 `README.md`。改动涉及同一文件中预先存在的未提交内容、越界文件或已暂存内容时会停止。无关的暂存项原样保留。发布不会执行模型给出的命令。

1. 从候选 Git 树导出不含工作区状态和私有配置的副本。用 Linux Bubblewrap、libseccomp、项目虚拟环境、Node 和 Chromium 运行断网 pytest。只允许按约定跳过三项依赖独立真实模型服务的测试，其余跳过或失败均禁止发布。
2. 测试通过后创建本地候选提交，等待 Trip 空闲，切换服务版本。验证本机与公网的就绪状态、版本标记和首页，再普通推送到 `origin` 对应的 `main` 分支。确认远端提交后才更新本地主分支和交付状态。
3. 健康检查失败或确认推送未生效时恢复上一版。若推送结果暂时无法核实，保留已验证的运行版本与发布记录。点击「重新交付」会先核对远端和运行版本。工作区内容改变后需要重新验收。切换服务会重启 Trip 进程，内存中的历史会话状态无法跨重启保留。

服务只从环境变量 `PM_DELIVERY_CONFIG` 指定的外部 JSON 文件加载授权，要求 PM 启用令牌认证、文件归服务账户所有且权限为 0600。配置中的 `workspace` 和 `releases` 是彼此独立的绝对目录，`remote` 是不含凭据的 SSH 推送地址。生产服务固定为用户单元 `travel-planning-agent-web.service`，本地地址为 `http://127.0.0.1:8766`，公网地址为 `https://trip.chosen1.cv`。部署前需用当前已知可用的主分支版本初始化发布目录和 `current` 链接，单元从 `current/runtime.conf` 读取指向具体版本的 `PYTHONPATH`。每个运行版本单独链接原有的环境、配置与数据目录。发布目录与配置文件均应放在开发工作区之外。

API 在 `GET /api/config` 和会话详情返回 `auto_delivery_enabled`。真实规划可以在创建会话或发送下一轮时提供 JSON 布尔字段 `auto_execute`。对已验收且快照匹配的版本调用 `POST /api/projects/{id}/deliver` 并传入 `{"sync":false}` 可异步交付，详情中的 `delivery` 和 `delivery.*` 事件提供进度、错误和提交号。客户端无法指定仓库、分支、命令或服务。

### 默认模式与完整流程

默认启用 PM、开发、UI 和架构四个角色。轻量模式不进行独立 QA 签核或多轮返工，高危操作仍需人工审批。只有一个实现负责人时，测试文件随业务代码一起修改。多个独立模块并行时，单独负责测试文件的成员会等相关实现全部交付后再启动。隔离副本中的 Python 测试缓存不会写回工作区。

运维、QA、安全、文档和工单系统可分别开启。设置保存在服务启动目录对应工作区的 `.pm-agent/features.json`。没有保存的配置时，可以用环境变量 `PM_FEATURES_PRESET=full` 启用完整流程，或用 `PM_ENABLE_DEVOPS`、`PM_ENABLE_QA`、`PM_ENABLE_SECURITY`、`PM_ENABLE_DOCS`、`PM_ENABLE_WORK_ORDERS` 分别设置为 `1` 或 `0`。四个离线演示场景始终使用完整流程。

启用完整流程后，Web 真实会话按任务决定开工前的准备工作。

| 任务 | 确认后如何开工 |
| --- | --- |
| 修改按钮文案等低风险变更 | PM 列出验收项和负责人，从确认计划直接生成工单，开发完成后由 QA 验证 |
| 多项独立变更 | 每个验收项有唯一负责人、各自写入范围明确且互不冲突时，可直接分派，支持隔离的引擎可并行执行 |
| 涉及共享接口、权限、迁移、核心流程、发布、重构或有未决问题 | PM 整理规格，按需要安排定向签核、契约检查和重构基线。无法确认分工时也走此流程 |

直接派工仍保存版本化规格和审计事件。实际文件变更会再次检查范围和风险，必要时补充专业复核。CLI 和离线演练保留原有立项流程。

## Web 会话与高级设置

- PM 对话和成员记录在工作时显示最近三项进度和已用时间，点「查看全部」可回看本轮记录。工具活动只显示动作类别，测试结束不代表测试已通过。向上翻阅历史时，新进展会显示在输入区上方，点提示可回到最新位置。
- 成员页从最新任务的开头展示目标、实施步骤和交付结果。「验收明细」按任务对应的规格版本列出要求，「分工与文件范围」保留分工说明和允许改动的路径。
- 工作台通过 `GET /api/projects/{id}/events/stream?after_seq=0&after_message_seq=0` 订阅事件和已保存的完整消息。两类记录独立计数，断线时按 `Last-Event-ID` 中的「事件序号.消息序号」续传。仅传 `after_seq` 的旧客户端继续接收原有事件和数字序号。心跳只表示连接可用，不计入工作进度。
- 从侧栏「智能看板」或对话页右上角的关系图标进入。选择成员追踪收发记录，点转交记录查看两位成员的支援往来。交互数按整段会话统计，排除工具活动、人工审批和单方决策。工单进度、依赖和阻塞只看当前批次。看板复用实时事件流，无额外模型调用。
- 新的咨询事件保存发给对方的问答摘录，每条最多 1,200 字，遮盖常见凭据，含附件的咨询跳过正文。旧记录缺少的正文或时间会标明，私有记忆和模型推理不会写入看板。
- PM 按需请求受控文件片段，可并行咨询最多三位成员。消息支持最多三个 PNG、JPEG、WebP 或 UTF-8 文本附件。原件只发给本轮参与的引擎，历史保存文件名及对话摘要。
- Codex / Antigravity 使用隔离副本，主控按完成顺序校验并写入。范围重叠、发布和自定义 API 施工仍串行。
- 在「引擎与 API」调整并发：同一服务各工作区共用上限，默认全局 8、Codex 6、Antigravity 2、自定义 API 4。额度大于 1 时，全局和 PM 所用引擎各留出同一个对话名额。设置即时生效，不打断现有调用。自适应模式下，收到 429 后临时降低对应引擎上限并逐渐恢复；持续高 CPU 或低内存时暂缓新后台调用。设置位于服务初始目录的 `.pm-agent/concurrency.json`。
- Codex / Antigravity 单次调用默认连续 5 分钟无有效活动或累计 30 分钟超时。工具活动和模型增量可续空闲时限，进度事件不包含模型推理原文。时间限制不针对整个项目。Codex 继承全局思考强度时，开发、UI、QA、运维最高 high，文档最高 medium（按模型支持档位选择）；显式角色绑定、PM、架构和 Fast 设置不变。
- 断线时工作台会重新读取状态。发送失败的排队消息会暂停，核对会话后可手动重试或取消。详情和事件流省略内部文件哈希清单 `batch_base_files`，服务端保留完整断点，文件差异仍通过 `latest_changeset` 提供。
- 详情返回 `resume_available: true` 时，按阶段点击**继续派工**、**继续规划**、**继续评审**或**继续施工**（`POST /api/projects/{id}/resume`，请求体 `{}`）。只读选角遇到限流、中断或停止后，可以沿用原确认继续派工。首轮评审后的汇总中断可保留异议继续修订。施工中以已保存的交付为断点，本机隔离任务在写回和宿主操作前停止或遇到 429 时，可重新执行已丢弃的副本。不会自动重发模型请求。工作区快照、确认范围或规格不一致，或存在待审批、外部操作待核对等情况时拒绝续跑。
- 其他项目正在使用同一目录时，确认和续跑会保留原计划及断点，工作台会在目录空闲后刷新。执行期间切换了工单系统开关，需要恢复原模式才能续跑或批准操作。没有可用断点时，点击**重新规划**，PM 会参考上次受阻原因和最新文件整理剩余工作，等你确认后再开工。
- 施工期间可以同时讨论下一版。PM 根据已确认方案、进度和对话记录整理后续想法，不读取正在改写的文件，不扩大本次授权。执行结束后可用**规划下一版**结合最新代码生成新草稿，再次确认才会施工。停止讨论与停止施工相互独立，停止不撤销已写入的改动，排队中的消息仅留在当前聊天页面。
- 真实 Web API：创建时指定 `mode: "live"`，默认 `workflow: "plan"`，只想聊天可指定 `"chat"`。后续向 `/api/projects/{id}/turn` 提交 `text` 和 `mode`（chat 或 plan），向 `/execute` 提交完整的 `{"plan": workflow.plan}`。详情中的 `executing`、`discussing` 分别表示两个任务的状态。`current_order_ids` 仅包含当前批次，`view.work_orders` 保留完整历史。用 `/stop?lane=discussion` 或 `/stop?lane=execution` 单独停止，省略 lane 则全部停止。演示和命令行保留独立工作流。
- 在「引擎与 API」中可实测本机引擎（会发起模型调用）。Linux 下 Codex 沙箱无法执行隔离读写时，保留受控只读讨论，拒绝启动依赖该沙箱的施工。

## 返工与浏览器验证

启用工单系统后，Web 端确认计划时可为本批每张工单设置 1 至 20 次返工额度，默认 5 次。已确认工单保留原额度。PM 只派发终审明确要求修复的工单。对有写入权限的开发工单，按关联验收项比较历史最佳结果，优先看已验证项是否增加，数量持平时看失败项是否减少。代码快照不变不算改善。连续两轮没有改善或达到上限时暂停。

在 PM 对话、智能看板或工单页展开「追加返工」，核对工单，可选填复现信息，确认本次每单允许再修 1 至 5 次。每次追加都会重新计算连续无进展次数。服务端按原工单、文件权限、终审编号与快照复核，审批、目录变化和外部操作异常不会被自动放行。API 在确认计划时接受 `rework_limit`。会话详情的 `extra_rework_order_ids` 列出可选工单，向 `/resume` 提交 `extra_rework`，包含 `review_id`、`snapshot_hash`、`order_ids`、`attempts` 和可选 `note`。

使用 Python Playwright 的项目需要在项目虚拟环境中安装 `playwright`，用工作台运行账户执行 `.venv/bin/python -m playwright install chromium --only-shell`，并安装 Chromium 系统依赖。Linux 宿主回归会将已安装的浏览器缓存路径传入临时副本，支持默认缓存目录或服务配置的绝对路径 `PLAYWRIGHT_BROWSERS_PATH`。副本使用独立 HOME。连接真实服务的测试仍需单独配置隔离服务与授权，跳过项不计为通过。

## 内部流程与离线演练

1. **需求输入**：用户用简短话语向主 Agent（PM）提出需求。
2. **分析与按需选角**：主 Agent 拆解可验证的验收项，按交付物和风险信号从插件角色池精准选角；交互模式下遇到待澄清问题可暂停在问答台等待用户回答。
3. **方案与定向签核**：已确认的 Web 计划跳过逐人提案，分工明确的低风险任务也跳过模型重新撰写规格和开工前签核。其他立项流程先由交付负责人提案。跨角色契约强制包含至少 1 个正常样例和 1 个关键异常样例；定向签核收敛出带版本的 `UnifiedSpec`，未收敛时暂停，不自动通过。
4. **按契约与边界施工**：成员在各自 `write_scope` 与共享文件归属约束内执行，支持施工中途提交 `HelpRequest` 局部补拉角色，并通过 `PolicyEngine` 统一拦截高危操作等待人工审批。
5. **证据驱动审校与后续改进**：主 Agent 结合绑定当前代码快照的实测证据与二次路由 diff 复核决定放行或精准打回；“代码已验收”与“生产已部署”分开记账；交付后支持基于持久化状态做增量改进并自动作废旧版本证据。

## 内置 8 个角色插件

所有内置角色定义在 `src/pm_orchestrator/roles/*.yaml`：

- `pm`：主 Agent / 项目经理与架构协调人
- `implementer`：通用实现工程师（可按需实例化为前端、后端或模块负责人）
- `qa`：独立测试与集成回归验证者（`verification` 阶段产出绑定快照的 `VerificationEvidence`）
- `devops`：运维与受控发布工程师（生产发布与高危命令强制人工审批门控）
- `ui`：界面与交互设计师（组件状态、无障碍与样式 Token）
- `security`：独立安全与合规审查工程师（严格只读 `default_write_scope: []`，`verification` 阶段产出安全验证证据）
- `architect`：系统架构师与契约审查人（模块边界、共享文件归属与 ADR/Schema）
- `docs`：技术文档工程师（README、API 文档、Runbook 与 CHANGELOG 同步）

在目标工作区的 `.pm-agent/roles/` 目录下新建 `<role_id>.yaml` 即可无侵入扩展更多自定义角色；所有角色工具权限均受 `policy.py` 项目级安全策略交集约束。

## Sub-Agent 与模型引擎对接范围

支持 **3 种真实执行引擎 + 离线免配置演练（Demo）**，可在项目级别统一选择，也可**按角色混搭不同引擎**：

1. **本机 Codex Sub-Agent (`codex`)**：优先使用 `codex app-server --stdio`，初始化不可用时回退到 `codex exec`。两者读取同一份 Codex 配置，包括自定义模型网关（如 sub2api），不覆盖 `model_provider`；
2. **本机 Antigravity Sub-Agent (`antigravity`)**：优先使用 `agy acp --stdio`，初始化不可用时回退到 Headless（`stream-json`）。仅在没有 CLI 时尝试已安装的 Python SDK。两种本机主通道按项目和角色复用只读会话，空闲 5 分钟或累计 12 次调用后轮换。更换模型、快照变化或重启时按 SQLite 摘要和近期消息交接，不自动续跑施工。施工使用独立的脱敏暂存区和宿主写入范围校验。认证或策略错误不回退，任务发出后也不自动重试；
3. **自定义第三方兼容接口 (`custom_api`)**：支持在 Web「引擎与 API」弹窗中一键切换 **DeepSeek**、**OpenRouter**、**硅基流动 (SiliconFlow)**、**OpenAI 官方** 或任意自定义兼容网关（OneAPI / vLLM 等），密钥以 `0600` 权限脱敏持久化保存，也可回退读取 `.env`。

项目灵感来自 `NirDiamant/GenAI_Agents` 的 `project_manager_assistant_agent`。

## 目录结构

```text
src/pm_orchestrator/
  roles/               # 8 个内置 RoleManifest YAML（pm / implementer / qa / devops / ui / security / architect / docs）
  models.py            # 核心 Pydantic v2 数据契约、对话消息与 API 视图模型
  interfaces.py        # 跨模块 Protocol 接口与统一异常
  registry.py          # 角色插件加载与严格 Schema 校验
  policy.py            # 项目级权限交集、高危审批门控与二次路由 diff 审计
  state.py             # SQLite WAL 单写持久化、对话记录、事件监听与快照证据失效
  workspace.py         # 受控文件读写、写范围/共享文件保护与隔离环境变量命令执行
  llm.py               # OpenAI 官方 + 第三方 OpenAI 兼容客户端
  agent_runner.py      # 分阶段工具投影、成员执行循环与不可伪造的变更/快照采集
  conversation.py      # 对话、只读规划、单次确认和直接派工条件
  orchestrator.py      # 规格评审、派发、交付验收、审批与迭代
  project_session.py   # Web 与 CLI 共用的工作区绑定和审批范围
  spec_review.py       # 定向签核、评审异议和签名复用规则
  recovery.py          # 断点核对与续跑
  qa_recheck.py        # 宿主授权的只读 QA 补验
  review_evidence.py   # 补验证据校验及只读交接
  rework.py            # 返工与独立验证
  resolution.py        # 处理契约评审异议
  concurrency.py       # 确保对话与后台任务共用引擎额度
  demo_team.py         # full_team 全角色交互演示脚本
  server.py            # FastAPI REST + SSE 实时事件流与前端静态托管服务
  cli.py               # 命令行入口（含 serve / demo / roles / start / status / spec / approve / iterate）
web/                   # React + Vite + TypeScript 工作台
  src/api/projectSync.ts  # 从详情的事件序号订阅，增量同步活动和断线恢复
tests/                 # 单元测试 + 全角色交互场景 + FastAPI/SSE 集成测试
```

## 快速开始

### 1. 安装后端依赖

```bash
uv venv --python 3.12
source .venv/bin/activate
uv pip install -e ".[dev]"
```

### 2. 构建前端工作台

```bash
cd web
npm ci
npm run build
cd ..
```

### 3. 启动 Web 交互式问答与进度看板

```bash
pm-orchestrator serve --workspace ./my-app --host 127.0.0.1 --port 8765
```

打开浏览器访问 `http://127.0.0.1:8765`：
- 无需配置 API Key 即可直接在页面中一键体验 4 条离线演示场景（包含带交互式澄清暂停的 `full_team` 全角色场景与带人工审批暂停的 `devops` 场景）；
- 配置 `.env` 后可直接切换为 OpenAI 官方或第三方兼容 API 运行真实研发需求；
- 支持在侧栏或新建任务弹窗中**浏览与动态切换任意本地仓库路径**（目标仓库未单独配置 `.env` 时自动回退复用启动工作区凭据），并选择 `auto / greenfield / modify / refactor` 变更意图，实时查看 **重构保真契约（PreservationContract）**、**改动前基线测试（BaselineRun）** 与 **真实代码补丁（Unified Diff）**。

前端开发模式（支持热更新，自动代理 `/api` 到 `127.0.0.1:8765`）：

```bash
cd web
npm run dev
```

### 4. 配置 OpenAI 官方或第三方兼容 API

复制 `.env.example` 为 `.env` 并填写配置：

```env
OPENAI_API_KEY=your-api-key-here
# 留空走 OpenAI 官方；填写自定义地址接入第三方兼容 API
OPENAI_BASE_URL=
OPENAI_MODEL=gpt-4.1-mini
```

可按角色混用本机引擎和自定义 API。PM 与成员共用同一套配置规则。优先使用已保存的自定义 API 密钥。使用环境配置时，显式指定的 `--env-file` 优先于自动选择的文件。自动选择时，目标目录没有密钥就整体回退到启动目录的 `.env`，避免把启动目录的密钥发往目标目录设置的其他网关。进程环境变量会覆盖文件中的对应值。

### 5. CLI 常用命令

```bash
# 查看当前启用的角色插件
pm-orchestrator roles

# 离线体验全部 4 条场景（button / contract / devops / full_team），无需 API Key
pm-orchestrator demo --scenario all

# 启动 Web 看板服务
pm-orchestrator serve --workspace ./my-app --host 127.0.0.1 --port 8765

# 命令行方式运行真实项目（可通过 --intent 指定 auto / greenfield / modify / refactor）
pm-orchestrator start "给列表页增加按标签筛选的接口和前端页面" --workspace ./my-app --intent modify
pm-orchestrator start "拆分鉴权模块并保持对外接口兼容" --workspace ./my-app --intent refactor
pm-orchestrator status <project_id> --workspace ./my-app
pm-orchestrator spec <project_id> --workspace ./my-app
pm-orchestrator approve <project_id> <approval_id> --approver your-name --workspace ./my-app
pm-orchestrator iterate <project_id> "筛选栏改成顶部横向布局并补回归测试" --workspace ./my-app
```

对于在 Web 中创建的会话，CLI 的 `--workspace` 指向存放会话数据库的目录。审批会自动使用会话绑定的项目目录和已确认的写入范围。如果 Web 服务启动时指定了外部配置文件，在另一个进程中使用 CLI 时也需传入相同的 `--env-file`。要继续修改这类项目，请在工作台中选择**规划下一版**并确认新范围。直接使用 `iterate` 适用于 CLI 立项和离线演练。

## 运行测试

```bash
# 后端全量测试
pytest -v

# 前端测试、类型检查与生产构建
cd web && npm test && npm run build
```
