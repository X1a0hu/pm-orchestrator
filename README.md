# PM Orchestrator

面向 AI 研发团队的 **Hub-and-Spoke（星型主从协同）多 Agent 项目经理编排器**，配备 **8 个内置角色插件** 与 **Web 交互式问答 / 五步进度看板**。

项目灵感来源于 `NirDiamant/GenAI_Agents` 的 `project_manager_assistant_agent`，将其升级为可执行、可审查、可插件扩展、具备可视化进度看板与人工审批门控的多角色研发协作底座。

## 核心 5 步工作流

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

## 模型对接范围

本项目**仅对接 OpenAI 官方 API 与第三方 OpenAI 兼容 API**（直接使用官方 `openai` Python SDK）：

- 留空 `OPENAI_BASE_URL`：直连 OpenAI 官方接口；
- 填写 `OPENAI_BASE_URL`：接入任意第三方 OpenAI 兼容端点（如 DeepSeek、OpenRouter、OneAPI、vLLM 等），内置对不支持 `response_format` 端点的优雅 JSON 降级提取与一次校验纠错重试。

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
- 配置 `.env` 后可直接切换为 OpenAI 官方或第三方兼容 API 运行真实研发需求。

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

# 命令行方式运行真实项目
pm-orchestrator start "给列表页增加按标签筛选的接口和前端页面" --workspace ./my-app
pm-orchestrator status <project_id> --workspace ./my-app
pm-orchestrator spec <project_id> --workspace ./my-app
pm-orchestrator approve <project_id> <approval_id> --approver your-name --workspace ./my-app
pm-orchestrator iterate <project_id> "筛选栏改成顶部横向布局并补回归测试" --workspace ./my-app
```

## 运行测试

```bash
# 后端全量测试（88 项）
pytest -v

# 前端类型检查与生产构建
cd web && npm run build
```
