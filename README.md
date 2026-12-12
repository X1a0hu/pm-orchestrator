# PM Orchestrator

面向 AI 研发团队的 **Hub-and-Spoke（星型主从协同）多 Agent 项目经理编排器**，配备 **8 个内置角色插件** 与 **Web 交互式问答 / 五步进度看板**。同时支持 **从 0 新建项目（Greenfield）**、**存量项目修改扩展（Modify）** 与 **带行为保真契约的代码重构（Refactor）**，并可在 Web 工作台直接浏览和动态切换本地项目路径。

项目灵感来源于 `NirDiamant/GenAI_Agents` 的 `project_manager_assistant_agent`，将其升级为可执行、可审查、可插件扩展、具备可视化进度看板与人工审批门控的多角色研发协作底座。

## Web 会话（v0.3）

- 真实会话默认进入**对话**。PM 按需请求受控文件片段，并可并行咨询最多三位成员。对话和规划不派发工单、不写项目文件、不跑测试。消息支持最多三个 PNG、JPEG、WebP 或 UTF-8 文本附件。原件只发给本轮参与的引擎，历史保存文件名及对话摘要。
- **规划**生成可修改的方案。只有**确认执行**才会按已展示的版本、快照和写入范围尝试开工。新一轮消息或工作区变更使旧确认失效；高危操作另行审批。执行阶段串行写入。停止不撤销已写入的改动，排队中的消息仅留在当前聊天页面。
- 真实 Web API：创建时指定 `mode: "live"` 和可选的 `workflow: "plan"`；后续向 `/api/projects/{id}/turn` 提交 `text` 和 `mode`（chat 或 plan），向 `/execute` 提交完整的 `{"plan": workflow.plan}`，向 `/stop` 请求停止。旧版真实会话的 answer 和 iterate 入口只继续对话。演示和命令行保留独立工作流。
- 在「引擎与 API」中可实测本机引擎（会发起模型调用）。Linux 下 Codex 沙箱无法执行隔离读写时，保留受控只读讨论，拒绝启动依赖该沙箱的施工。

## 执行阶段的 5 步工作流

1. **需求输入**：用户用简短话语向主 Agent（PM）提出需求。
2. **分析与按需选角**：主 Agent 拆解可验证的验收项，按交付物和风险信号从插件角色池精准选角；交互模式下遇到待澄清问题可暂停在问答台等待用户回答。
3. **主/成员双向协商定方案**：交付负责人起草方案，QA / Security / UI / Architect / DevOps 等角色左移评审；跨角色契约强制包含至少 1 个正常样例 + 1 个关键异常样例；定向签核收敛出带版本的 `UnifiedSpec`（超轮次未收敛则暂停等待用户拍板，绝不自动通过）。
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
  orchestrator.py      # 5 步主控编排、澄清/拍板恢复、审批恢复与增量迭代引擎
  demo_team.py         # full_team 全角色交互演示脚本
  server.py            # FastAPI REST + SSE 实时事件流与前端静态托管服务
  cli.py               # 命令行入口（含 serve / demo / roles / start / status / spec / approve / iterate）
web/                   # React + Vite + TypeScript 交互式问答与五步进度看板前端
tests/                 # 单元测试 + 全角色交互场景 + FastAPI/SSE 集成测试
```

## 快速开始

### 1. 安装后端依赖

```bash
uv venv --python 3.12
uv pip install -e ".[dev]"
```

### 2. 构建前端工作台

```bash
cd web
npm install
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

### 5. CLI 常用命令

```bash
# 查看已加载的 8 个内置角色插件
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

## 运行测试

```bash
# 后端全量测试
pytest -v

# 前端类型检查与生产构建
cd web && npm run build
```
