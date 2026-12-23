# 用 Gemini 和 Codex 一起讨论

[返回首页](../README.md) · [主助手](assistant.md) · [模型路由](routing.md) · [模型用量](usage.md)

可以让 Codex 担任 PM，Gemini 分析界面，另一位成员检查架构。点名后，各成员同时收到问题，PM 收齐意见后汇总。实际并行数量受[并发设置](workbench.md)和服务商配额影响。

## 接入 Gemini

| 已有条件 | 在「引擎与 API」里操作 |
| --- | --- |
| 本机已登录 Antigravity | 刷新检测，确认 Antigravity 已认证。给角色指定 Antigravity，再从该引擎的模型列表选择 Gemini。可保留已有的兼容 API。 |
| 持有 [Google AI Studio 密钥](https://aistudio.google.com/apikey) | 在兼容接口中选 **Gemini**，核对 Google 官方地址，填入 API Key 并保存。模型默认选用 `gemini-helium`，也可填入账号有权使用的模型 ID。 |

**一个服务共用一份兼容接口配置。** 保存 Gemini 预设会替换当前兼容接口，所有使用 `custom_api` 的会话后续都将连接该地址。请同时核对已有的模型指定。若要同时使用其他兼容服务和 Gemini，可以通过 Antigravity 选择 Gemini。

工作台将密钥保存在启动工作区的 `.pm-agent/custom_api.json`，文件权限为 `0600`。只调整同一接口的模型时可留空密钥。切换服务商或修改地址后需重新输入。使用环境配置时，首次保存到工作台也需填写密钥。请勿把密钥放在对话、模型名或地址中。

若希望使用环境文件，在未保存工作台密钥时，可将以下三项一起填入启动目录的 `.env`，或用 `--env-file` 明确指定文件。

```dotenv
OPENAI_API_KEY=替换为你的_Gemini_API_Key
OPENAI_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai/
OPENAI_MODEL=gemini-helium
```

兼容接口沿用 OpenAI SDK 的变量名。进程提供 `OPENAI_API_KEY` 时，切换工作区仍使用进程和启动配置中的接口参数，避免把这把密钥发给另一个项目指定的网关。使用第三方网关时请选择 **自定义**，核对其数据处理和计费规则。

## 在主会话中试用

1. 点输入框里的模型名，在 **应用范围 → 默认模型** 选择 Codex，将 **每轮最多咨询** 设为至少两人，保存。
2. 点 **点名**，在界面设计师旁打开咨询模型设置。选择 **Gemini · 兼容接口** 和可用模型，保存。也可给架构师指定 Antigravity，或让它沿用 Codex。只修改咨询模型会保留该角色原有的执行模型。
3. 选中两位成员，确认点名后发送「保存按钮点击后怎么防止重复提交，同时方便键盘用户继续编辑？」。可以在消息下查看各自的回复和 PM 的汇总，在检查器中核对模型用量。模型列表或额度取决于实际账号，保存配置不会向模型发送测试消息。

如果使用 Web API，在 `POST /api/projects` 的请求中指定咨询成员与模型即可。以下示例假定 Codex 已登录、兼容接口已选 Gemini。需要的身份验证见[工作台说明](workbench.md#web-api)。

```json
{
  "mode": "live",
  "workflow": "assistant",
  "user_request": "保存按钮点击后怎么防止重复提交，同时方便键盘用户继续编辑？",
  "consultants": ["ui", "architect"],
  "harness_config": {
    "default_backend": "codex",
    "role_bindings": {
      "consult:ui": {"backend": "custom_api", "model": "gemini-helium"}
    }
  }
}
```

所选引擎会收到本轮问题、相关上下文和附件，可能产生费用。咨询只读，修改文件仍需确认计划。后续执行时，宿主继续检查工具权限与写入范围。Gemini 返回的工具调用签名仅在本次连续调用中随原调用回传，汇报、事件和用量记录均不保存该字段。协议见 [Google 的 OpenAI 兼容接口](https://ai.google.dev/gemini-api/docs/openai)和[工具调用签名说明](https://ai.google.dev/gemini-api/docs/thought-signatures?generate-content=true#openai)。
