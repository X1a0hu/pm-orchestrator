# 开发指南

[返回首页](../README.md) · [工作台与 API](workbench.md) · [Trip 自动交付](trip-delivery.md)

## 本地开发

先完成 [快速开始](../README.md#快速开始) 中的 Python 环境安装和前端依赖安装。在一个终端运行 `pm-orchestrator serve --workspace ../pm-demo`，另一个终端从仓库根目录启动 Vite。

```bash
npm --prefix web run dev
```

访问 [127.0.0.1:5173](http://127.0.0.1:5173)。Vite 提供热更新，`/api` 请求代理到 `127.0.0.1:8765`。直接使用 8765 端口时，FastAPI 读取 `web/dist/`，前端修改需要重新构建。网页和 README 共用 [SVG 图标](../web/public/icon.svg)。

## 运行测试

在已激活的 Python 虚拟环境中，从仓库根目录执行下列命令。前端构建会先执行 TypeScript 类型检查。

```bash
pytest -q
npm --prefix web test
npm --prefix web run build
```

宿主命令测试需要支持 Landlock ABI 3 及以上的 Linux 和 `libseccomp.so.2`。默认功能测试带有 `default_features` 标记，其他很多用例使用完整预设。可以单独运行协作可靠性测试。

```bash
pytest -q tests/test_verification_gate.py tests/test_task_grants.py tests/test_cross_review.py \
  tests/test_handoff_inbox.py tests/test_project_memory.py tests/test_turn_queue.py
node --test web/tests/{verification,memory,collaboration}.test.mjs
```

主会话和调度可以通过临时工作区与模拟引擎单独验证。以下测试不需要模型凭据。

```bash
pytest -q tests/test_primary_session.py tests/test_assistant_turn.py tests/test_dispatch_preview.py \
  tests/test_task_routing.py tests/test_usage.py tests/test_history_window.py
node --test web/tests/{assistant,task-routing,usage,project-sync}.test.mjs
```

点名、Gemini 兼容协议、搜索和外观可以在离线环境里单独回归。Gemini 接口测试使用内存中的 HTTP 响应，覆盖了 OpenAI SDK 的实际序列化，不会消耗 API 额度。

```bash
pytest -q tests/test_direct_consultation.py tests/test_gemini_api.py tests/test_message_search.py \
  tests/test_task_routing.py tests/test_turn_queue.py tests/test_history_window.py
node --test web/tests/{consultation,gemini,message-search,appearance,workbench-ui}.test.mjs
```

### 离线场景

用 `pm-orchestrator demo --scenario all` 运行所有场景，或将 `all` 换成下表中的名称。命令行在临时目录中运行，自动完成模拟审批。工作台能在需要回答问题或审批时暂停，便于检查交互过程。

| 场景 | 用来验证什么 |
| --- | --- |
| `button` | 单个开发成员修改按钮文案并自测 |
| `contract` | 前后端对空列表和错误响应达成一致 |
| `devops` | 分开记录代码验收、人工审批和模拟发布 |
| `full_team` | 澄清权限需求、修订契约、分派工单并独立复核 |

## 从需求到验收

1. [智能模式](assistant.md)让 PM 在回复中选取回答或规划。用户可以[点名咨询](assistant.md#点名咨询)，也可以由 PM 按需选人。制定计划时，PM 将需求拆成可验证的验收项，根据交付物和风险选择成员。交互模式下，遇到需要用户决定的问题会暂停。
2. 已经确认的 Web 计划跳过逐人提案。分工明确、风险较低的任务可直接派工，其余任务按需准备版本化的 `UnifiedSpec` 和定向签核。跨角色契约要覆盖至少一个正常样例和一个关键异常样例。签核超时不会自动通过。
3. 成员在各自的 `write_scope` 内工作，遵守共享文件的归属规则。需要协助时通过 `HelpRequest` 引入相关角色。`PolicyEngine` 拦截高危操作，等待人工审批。
4. 终审将文件差异与当前快照对应的验证记录一起核对，决定通过或退回相关工单。代码变化会使旧证据失效。生产部署有独立的状态和审批记录。

完整流程和默认轻量模式的差异见 [执行模式](workbench.md#执行模式)。

### 只读咨询和实时记录

- `consultants` 使用具体的角色 ID。未传时，PM 可先提出分角色问题。非空列表直接并行调用指定成员，汇总前按点名顺序整理回复。每个角色独立使用 `consult:<role_id>` 的路由和记忆。咨询与执行仍共用并发控制器，取消信号会传到各个工作线程。
- 首条消息、后续对话和排队消息共用名单约束。消费队首时，在保存用户消息的事务中核对编号、文本、模式和名单。旧数据库中缺少该字段的记录继续按 PM 自动选择处理。
- `conversation.consulting` 保存消息编号、发起方和当时的成员配置。历史翻页保留这个事件和各成员的公开摘录。一个项目同时最多有一路讨论，因此可以按事件顺序归组。检查器和主对话共用当前项目的事件流，其他会话的运行状态来自列表接口。
- [消息搜索](message-search.md)只扫描当前工作区数据库中的公开对话，按行数和文本量分页。消息定位使用会话编号、创建时间和消息序号。旧命中先显示摘录，翻页载入原文后自动转到对应消息，避免跳过实时游标。

### 升级已有工作区

首次打开 SQLite 时会创建授权、交接、项目记忆、排队消息、主会话绑定和用量表，并为长会话建立查询索引。升级不会自动设置主会话，也不追算过去的模型用量。旧的计划和模型配置可以继续使用。交付历史按执行轮次追加，旧版已被覆盖的记录无法恢复。旧的非空备忘会在没有待办时导入。升级前建议在服务停止时备份工作区的 `.pm-agent/`。不要在新旧服务之间同时共享一个数据库。

验收时，先看 [任务授权](permissions.md) 和 [跨模型复核](cross-review.md) 中的版本与身份证据，再通过 [求助记录](handoff.md) 和 [记忆与待办](memory.md) 核查阻断原因及交接。旧版缺少作者身份的改动无法凭新模型配置补签。

## 内置角色

[角色目录](../src/pm_orchestrator/roles/) 内置八份 YAML。默认启用前四种，另外四种可在模块开关中启用。

| 标识 | 分工 |
| --- | --- |
| `pm` | 项目经理，拆分验收项、安排工作和终审 |
| `implementer` | 通用开发，可以按前端、后端或模块创建多个实例 |
| `ui` | 组件状态、交互、无障碍与样式规范 |
| `architect` | 模块边界、共享文件、架构决策和接口契约 |
| `qa` | 独立测试和集成回归，生成绑定代码快照的 `VerificationEvidence` |
| `devops` | 运维与受控发布，生产发布和高危命令需要审批 |
| `security` | 只读审查，`default_write_scope: []`，验证阶段提供安全证据 |
| `docs` | 同步 README、接口文档、操作手册和变更记录 |

扩展角色时，在目标工作区的 `.pm-agent/roles/` 下添加 `<role_id>.yaml`。角色和执行实例的 ID 应避开只读咨询专用的 `consult:` 前缀。角色声明的工具权限仍受[项目策略](../src/pm_orchestrator/policy.py)限制。

## 目录结构

```text
src/pm_orchestrator/
  roles/               # 8 个内置 RoleManifest YAML（pm / implementer / qa / devops / ui / security / architect / docs）
  models.py            # 核心 Pydantic v2 数据契约、对话消息与 API 视图模型
  interfaces.py        # 跨模块 Protocol 接口与统一异常
  registry.py          # 角色插件加载与严格 Schema 校验
  policy.py            # 项目级权限交集、高危审批门控与二次路由 diff 审计
  approvals.py         # 宿主认证的审批身份与每人可审批的目标
  _command_sandbox.py  # Linux Landlock 文件访问规则与 seccomp 系统调用限制
  verification.py      # 逐项核对自测、检查回执、风险和验证者
  cross_review.py      # 追踪实际写入模型与独立复核来源
  handoff.py           # 求助收件、只读答疑与阻塞依赖
  memory.py            # 个人摘要、版本化决策、待办和来源检索
  state.py             # SQLite WAL 单写持久化、对话记录、事件监听与快照证据失效
  workspace.py         # 受控文件读写、写范围/共享文件保护与隔离环境变量命令执行
  llm.py               # OpenAI 官方 + 第三方 OpenAI 兼容客户端
  agent_runner.py      # 分阶段工具投影、成员执行循环与变更与快照采集
  conversation.py      # 对话、只读规划、单次确认和直接派工条件
  dispatch.py          # 核对派工建议、固定模型与决策版本、复用已确认的分工
  usage.py             # 按调用记录传输层用量并按模型、成员、阶段与轮次聚合
  orchestrator.py      # 规格评审、派发、交付验收、审批与迭代
  project_session.py   # Web 与 CLI 共用的工作区绑定和审批范围
  spec_review.py       # 定向签核、评审异议和签名复用规则
  recovery.py          # 断点核对与续跑
  qa_recheck.py        # 宿主授权的只读 QA 补验
  review_evidence.py   # 补验证据校验及只读交接
  rework.py            # 返工与独立验证
  resolution.py        # 处理契约评审异议
  concurrency.py       # 确保对话与后台任务共用引擎额度
  features.py          # 可选角色和工单系统开关
  harnesses.py         # 本机引擎与兼容接口的选择和隔离
  delivery*.py         # Trip 交付、测试、Git 和运行版本切换
  demo_team.py         # full_team 全角色交互演示脚本
  server.py            # FastAPI REST + SSE 实时事件流与前端静态托管服务
  cli.py               # 命令行入口（含 serve / demo / harnesses / roles / start / status / spec / approve / iterate / review）
web/                   # React + Vite + TypeScript 工作台
  public/icon.svg      # 标签页、侧栏、登录页和 README 共用图标
  src/api/projectSync.ts  # 从详情的事件序号订阅，增量同步活动和断线恢复
tests/                 # 单元测试 + 全角色交互场景 + FastAPI/SSE 集成测试
```
