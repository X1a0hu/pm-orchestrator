# 按任务选模型

[返回首页](../README.md) · [工作台](workbench.md) · [跨模型代码复核](cross-review.md) · [模型用量与缓存](usage.md)

可以为重复性修改、常规开发和复杂分析分别配置快捷、均衡、深入三档。PM 根据任务建议档位，宿主按会话配置选择引擎、模型、思考强度和服务等级。所有档位默认关闭。只配置需要的档位即可，旧会话继续使用已有设置。

## 在工作台配置

1. 在「当前会话模型」或「新会话默认模型」中打开「应用范围」，选择「按任务档位」下的一档。新建真实会话时也可以展开「高级设置」里的「按任务选模型」。
2. 选择执行引擎以启用此档位，再设置模型和思考强度。保存时请核对引擎是否就绪。若需要指定独立复核人，请在「按角色或成员」中为 QA 或 PM 终审设置独立模型。
3. 生成计划。计划带有派工预览时，可以在确认前核对建议档位、实际选用的配置、成员分工和权限。「当前会话模型 → 应用范围 → 按会话成员」会列出预览或当前任务中拥有独立编号的成员。可单独为其中一人指定模型，其他同角色成员继续沿用各自设置。成员配置按编号生效，更新计划后请再次核对编号和模型。任务需要进一步分析时，系统会在确认计划后按常规流程组建团队。
4. 要关闭某一档时，在模型设置中选中该档，点「停用档位」并保存。已执行的工单会保留原派工记录。

宿主依次查找成员实例、角色、任务建议且已启用的档位、会话默认配置，采用先匹配的一项。比如为 `docs` 角色指定模型后，文档工单即使建议深入档也优先沿用该角色设置。如果没有为该角色指定模型，也未启用建议的档位，就会采用会话默认配置。继承会话默认 Codex 思考强度时沿用角色上限，显式指定的档位使用该档的设置。

快捷档 `fast` 和 Codex 的速度开关 Fast 相互独立。前者代表一组用户选择的模型参数，后者对应 `service_tier: "priority"`，可能增加用量。选择快捷档不会自动开启 Codex Fast。

在 **应用范围 → 仅用于只读咨询** 中可单独指定顾问模型，点名和 PM 自动咨询都会使用。以界面设计师为例，先查 `role_bindings["consult:ui"]`，未指定时查 `role_bindings["ui"]`，最后沿用会话默认模型。只读咨询不采用工单的任务档位。执行成员的编号不能使用保留前缀 `consult:`。参见 [Gemini 与 Codex 混合配置](gemini.md)。

## 配置示例

以下是创建真实会话时的 `harness_config` 示例。请将示例模型 ID 替换为相应引擎已支持的模型，按需省略未使用的档位。配置对象中不需要填入凭据。

```json
{
  "default_backend": "custom_api",
  "default_model": "default-model",
  "tier_bindings": {
    "fast": {"backend": "custom_api", "model": "small-model", "effort": "low"},
    "balanced": {"backend": "antigravity", "model": "general-model", "effort": "medium"},
    "deep": {"backend": "codex", "model": "analysis-model", "effort": "high"}
  },
  "role_bindings": {
    "qa": {"backend": "custom_api", "model": "review-model"},
    "review": {"backend": "custom_api", "model": "review-model"}
  }
}
```

## 核对工单与复核结果

- 任务可携带建议档位 `routing_tier`、建议依据 `routing_reason`（最多 240 字符）和任务提示 `task_guidance`（最多 1,200 字符）。PM 只能建议约定的档位，不能提交模型 ID、引擎或思考强度。提示属于本次任务的普通上下文，不能改变角色系统说明、路径、工具、命令、审批或验收条件。只读答复工单可以沿用答复人的档位，不复制原工单的额外提示。
- 展开工单的「派工与模型」或交付记录中的「工单授权记录」，核对本次执行。宿主在 `work.routed` 事件中保存工单号、执行轮次、建议档位、采用的配置来源和模型参数。重试产生新的轮次。查看较早记录时请按 `order_id` 和 `attempt_id` 同时匹配，缺少历史事件时无法从现有设置还原派工结果。
- `work.routed` 记录宿主发起调用时的选择。引擎回报实际模型时，`model.observed` 和交付中的 `model_identity` 会记录运行时身份。实际消耗见[模型用量与缓存](usage.md)。
- 开启工单后，宿主会检查独立复核。若两个模型都参与写入，PM 终审还需要另一名独立模型。预览仅依据计划中的写入成员给出提醒，运行时仍会校验实际作者和未验收的改动。发生冲突时只会尝试已指定的审查候选和项目默认模型。其他档位不会自动收到待审代码。找不到合格模型时会暂停复核，详见[跨模型代码复核](cross-review.md)。

可运行 `.venv/bin/python -m pytest -q tests/test_task_routing.py tests/test_dispatch_preview.py` 和 `node --test web/tests/task-routing.test.mjs` 离线验证。
