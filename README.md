# PM Orchestrator

面向 AI 研发团队的 **Hub-and-Spoke（星型主从协同）多 Agent 项目经理编排器** MVP。

项目灵感来源于 `NirDiamant/GenAI_Agents` 的 `project_manager_assistant_agent`，将其从静态立项排期 Demo 升级为完整可执行、可审查、可插件扩展的 5 步多角色协同底座。

## 核心 5 步工作流

1. **需求输入**：用户用简短话语向主 Agent（PM）提出需求。
2. **分析与按需选角**：主 Agent 拆解可验证的验收项，按交付物和风险信号从插件角色池精准选角（每个交付物唯一负责人，避免改按钮文案拉全员开会）。
3. **主/成员双向协商定方案**：交付负责人起草方案，QA / DevOps / 安全等角色左移评审；跨角色契约强制包含至少 1 个正常样例 + 1 个关键异常样例；定向签核收敛出带版本的 `UnifiedSpec`（超轮次有未解阻塞绝不自动通过）。
4. **按契约与边界施工**：成员在各自 `write_scope` 与共享文件归属约束内执行，支持施工中途提交 `HelpRequest` 局部补拉角色（如 DevOps），并通过 `PolicyEngine` 统一拦截高危操作等待人工审批。
5. **证据驱动审校与后续改进**：主 Agent 结合绑定当前代码快照的实测证据与二次路由 diff 复核决定放行或精准打回；“代码已验收”与“生产已部署”分开记账；交付后支持基于持久化状态做增量改进并自动作废旧版本证据。

## 模型对接范围

本项目**仅对接 OpenAI 官方 API 与第三方 OpenAI 兼容 API**（直接使用官方 `openai` Python SDK）：

- 留空 `OPENAI_BASE_URL` → 直连 OpenAI 官方接口；
- 填写 `OPENAI_BASE_URL` → 接入任意第三方 OpenAI 兼容端点（如 DeepSeek、OpenRouter、OneAPI、vLLM 等），并内置对不支持 `response_format` 端点的优雅 JSON 降级提取与一次校验纠错重试。

## 目录结构

```text
src/pm_orchestrator/
  roles/               # 插件式 RoleManifest 清单（pm / implementer / qa / devops）
  models.py            # 核心 Pydantic v2 数据契约与双状态流（方案流 & 工单流）
  interfaces.py        # 跨模块 Protocol 接口与统一异常
  registry.py          # 角色插件加载与校验（支持 .pm-agent/roles/ 自定义扩展角色）
  policy.py            # 项目级权限交集、高危审批门控与二次路由 diff 审计
  state.py             # SQLite 单写持久化、事件日志、外部操作记录与快照证据失效
  workspace.py         # 受控文件读写、写范围/共享文件保护与隔离环境变量命令执行
  llm.py               # OpenAI 官方 + 第三方 OpenAI 兼容客户端
  agent_runner.py      # 分阶段工具投影、成员执行循环与不可伪造的变更/快照采集
  orchestrator.py      # 5 步主控编排、审批恢复与增量迭代引擎
  cli.py               # 命令行入口
tests/                 # 单元测试 + 3 条黄金场景验收 + 全栈端到端集成测试
```

## 快速开始

### 1. 安装依赖

```bash
uv venv --python 3.12
uv pip install -e ".[dev]"
```

### 2. 配置 OpenAI 官方或第三方兼容 API

复制 `.env.example` 为 `.env` 并填写配置：

```env
OPENAI_API_KEY=your-api-key-here
# 留空走 OpenAI 官方；填写自定义地址接入第三方兼容 API
OPENAI_BASE_URL=
OPENAI_MODEL=gpt-4.1-mini
```

### 3. CLI 使用

```bash
# 查看已加载的角色插件
pm-orchestrator roles

# 离线体验 3 条黄金验收场景（无需 API Key）
pm-orchestrator demo --scenario all

# 启动真实项目（连接 .env 配置的 OpenAI / 第三方兼容 API）
pm-orchestrator start "给列表页增加按标签筛选的接口和前端页面" --workspace ./my-app

# 查看项目状态与方案
pm-orchestrator status <project_id> --workspace ./my-app
pm-orchestrator spec <project_id> --workspace ./my-app

# 审批高危操作并恢复执行
pm-orchestrator approve <project_id> <approval_id> --approver your-name --workspace ./my-app

# 发起后续增量改进
pm-orchestrator iterate <project_id> "筛选栏改成顶部横向布局并补回归测试" --workspace ./my-app
```

## 扩展更多角色插件

在目标工作区的 `.pm-agent/roles/` 目录下新建 `<role_id>.yaml`（如 `ui.yaml`、`security.yaml`、`architect.yaml`），按 `RoleManifest` 字段填写即可自动加载。所有角色插件的工具权限均受 `policy.py` 项目级安全策略交集约束，插件无法自行提权或绕过生产审批门控。

## 运行测试

```bash
pytest -v
```
