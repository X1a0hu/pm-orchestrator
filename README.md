<p align="center">
  <img src="web/public/icon.svg" width="88" height="88" alt="">
</p>

<h1 align="center">PM Orchestrator</h1>

<p align="center">在同一个主会话里提问、规划和跟进交付。用 @ 邀请多位成员并行分析，PM 汇总建议，改哪些文件由你确认。</p>

<p align="center">
  <a href="#快速开始">快速开始</a> ·
  <a href="#接入自己的项目">接入项目</a> ·
  <a href="docs/assistant.md">主助手</a> ·
  <a href="docs/gemini.md">Gemini 协作</a> ·
  <a href="docs/workbench.md">工作台</a> ·
  <a href="docs/development.md">开发指南</a>
</p>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/board-dark.png">
  <img src="docs/images/board-light.png" alt="全角色离线演练的智能看板。PM 协调架构、设计、开发、测试、安全和文档成员，七张工单均已提交。">
</picture>

## 快速开始

用离线演练体验一次完整交付。脚本会在临时目录里把按钮文案从「提交」改成「保存」，无需模型密钥。以下命令适用于 Bash，需要 Python 3.12+ 和 [uv](https://docs.astral.sh/uv/getting-started/installation/)。

```bash
git clone https://github.com/X1a0hu/pm-orchestrator.git
cd pm-orchestrator
uv venv --python 3.12
source .venv/bin/activate
uv pip install -e ".[dev]"
pm-orchestrator demo --scenario button
```

最后一行包含 `completed` 和 `code_accepted=True` 就表示演练通过。运行 `pm-orchestrator demo --scenario all` 还可以体验前后端契约、受控发布和全角色协作。演示中的发布也是模拟的。

### 打开 Web 工作台

在同一终端继续操作，需安装 Node.js 18.19+ 和 npm。工作台由 FastAPI 托管，构建后只需启动一个服务。

```bash
npm --prefix web ci
npm --prefix web run build
mkdir -p ../pm-demo
pm-orchestrator serve --workspace ../pm-demo
```

打开 [127.0.0.1:8765](http://127.0.0.1:8765)，在 PM 主控室选择 **全角色协作**。如果已连接模型，先展开输入框下方的 **离线演练**。已有主会话时，可点右上角 **新建任务 → 离线演练**，选择 **全角色协作** 并启动。PM 会询问谁能查看权限矩阵、是否同步文档。试着回复下面这句话。

> 普通成员只读，只有管理员能修改。同步更新接口文档和 CHANGELOG。

进入 **智能看板**，选中一位成员查看任务交接，再打开 **证据与审批** 核对验收依据。默认看板显示已完成的任务数。要查看截图中的工单统计，可在 **引擎与 API → 模块开关** 启用工单系统。

## 邀请多位成员一起讨论

连接真实引擎后，在 PM 输入框里输入 `@` 或点击 **点名**。选中 **界面设计师** 和 **系统架构师**，然后发送一个问题。

> 保存按钮怎样防止重复提交，同时支持键盘操作？

问题下方会显示两位成员的进度。展开一行查看建议，点 **追问** 可以继续请这位成员分析。PM 会把各方意见汇总成一条回复。每轮可选 1 到 3 人，也能让 PM 自己决定，或只让 PM 回答。讨论和规划全程只读。

想让不同模型分别给出意见，可以在点名窗口给一位顾问指定 [Gemini](docs/gemini.md)，让另一位沿用 Codex。下图用示例数据展示 **经典蓝** 外观下的双人咨询。

![同一问题下，Gemini 界面设计师与 Codex 系统架构师分别提出建议，PM 在下方汇总。](docs/images/consultation-classic.png)

## 接入自己的项目

1. 在 **引擎与 API** 中检查已登录的本机 Codex、Antigravity，或配置 OpenAI 兼容 API。可以为不同角色指定不同的引擎和模型。使用环境文件时，按 [配置模板](.env.example) 填写密钥和模型，启动服务时可用 `--env-file` 指定文件。
2. 打开目标工作区，在 **智能** 模式直接提问或描述改动。首条消息会建立[主会话](docs/assistant.md)，下次打开会自动回到这里。也可以从已有会话的 **…** 菜单选择 **设为主会话**。需要独立任务或不同的目标目录时，点右上角的 **新建任务**。
3. PM 先只读讨论或起草计划。核对计划、文件范围和可用的派工预览后，点击 **确认并开工**。确认仅对这版计划和代码快照生效，高危操作需要单独审批。完成后可以继续提问或规划下一版。

给 PM 描述需求时，可以把预期行为和测试范围一起写进去。

> 给订单列表增加「待付款」筛选。刷新页面后保留选项，清空筛选恢复全部订单。沿用现有查询接口，补一条空结果测试。

**默认采用轻量执行。** PM、开发、UI 和架构角色按需参与。工作台会区分已执行、开发自测和独立验证。没有当前版本的检查记录时，提交结果会保留并提示待核验。代码验收与生产部署各自记录。

需要独立验收时，在 **引擎与 API → 模块开关** 同时启用测试角色和工单系统。给开发成员指定模型 A，给 QA 和 PM 终审指定未参与写入的模型 B。在模型选择的「应用范围」中可单独指定「代码终审」。模型冲突时会暂停复核，保留已提交的文件。宿主运行检查命令需要支持 Landlock 和 seccomp 的 Linux 环境，详见 [任务授权与验收](docs/permissions.md)。

## 常用入口

| 想做什么 | 去哪里 |
| --- | --- |
| 配置引擎、访问令牌、工作区和并发上限 | [工作台设置](docs/workbench.md#引擎与凭据) |
| 在同一个会话接着做、限制每轮咨询人数 | [主助手与派工预览](docs/assistant.md) |
| 用 Antigravity 或 Google AI Studio 接入 Gemini，与 Codex 分工 | [Gemini 协作](docs/gemini.md) |
| 按 Ctrl + K 或 ⌘ + K 查找其他会话中的原话 | [跨会话搜索消息](docs/message-search.md) |
| 筛选进行中的会话、切换经典蓝或跟随系统 | [工作台外观与会话](docs/workbench.md#外观和会话筛选) |
| 让 PM 按任务选择模型和思考强度 | [任务档位与模型路由](docs/routing.md) |
| 查看调用次数、Token、缓存命中和本机会话复用 | [模型用量与缓存](docs/usage.md) |
| 翻阅早期对话、按页获取事件和订阅新消息 | [长会话与历史翻页](docs/history.md) |
| 查看进度、恢复中断任务或追加返工 | [会话与恢复](docs/workbench.md#中断后继续) |
| 查找历史结论、管理成员记忆和后续事项 | [记忆与待办](docs/memory.md) |
| 核对求助是否收到、答复及解决 | [成员求助与交接](docs/handoff.md) |
| 为不同模型配置交叉互审或只重试复核 | [跨模型代码复核](docs/cross-review.md) |
| 配置任务权限、隔离检查命令和个人审批 | [任务授权与验收](docs/permissions.md) |
| 从命令行操作项目或订阅实时事件 | [CLI 与 Web API](docs/workbench.md#命令行) |
| 新增角色、理解派工流程、运行测试 | [开发指南](docs/development.md) |
| 了解特定 Trip 工作区的发布条件与回滚 | [Trip 自动交付](docs/trip-delivery.md) |

项目灵感来自 [GenAI Agents](https://github.com/NirDiamant/GenAI_Agents) 的 `project_manager_assistant_agent`。点名、并行回复卡片、会话搜索和经典蓝外观的交互设计参考了 [DoroBot](https://github.com/IwannaYuJie/dorobot)。
