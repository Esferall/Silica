<div align="center">

# Silica

**让 Antigravity 或 Codex 在 QQ 里用上麦麦的聊天、记忆和学习能力。**

[下载最新版](https://github.com/Esferall/Silica/releases/latest) · [快速上手](docs/setup.md) · [接入 Antigravity](docs/setup.md#用-antigravity) · [接入 Codex](docs/setup.md#用-codex) · [项目来历](#从-maibot-移植了什么) · [开发与构建](docs/release.md)

</div>

做 Silica 的起因很简单。我们用惯了 [MaiBot（麦麦）](https://github.com/Mai-with-u/MaiBot)，想让 Antigravity 里的 Gemini 来聊。手里有账号、有额度，却没有能填进 Bot 配置的 API Key。我们还想把麦麦对群友的印象、学到的群梗和说话习惯一起带过去。

于是我们把麦麦的聊天、记忆和学习流程移植了过来，直接沿用了其中不少代码。长期记忆用的是麦麦集成的 [A_Memorix](https://github.com/A-Dawn/A_memorix)。**Silica 把这套能力做成 MCP 工具，交给外部 Agent 在聊天时调用。** 前台聊天直接用本机登录的 Antigravity 或 Codex 账号，消耗对应账号的额度，无需另填模型 API Key，也不用自建反向代理。

## 把麦麦接到 Agent 上，具体多了什么？

**换模型，之前的积累还能接着用。** 聊天记录、人物画像、图片记忆和学到的表达保存在本机的 Silica 实例里。从 Antigravity 换到 Codex，仍能查同一套资料。已经在用麦麦的用户，可以在「长期记忆 → 从 MaiBot 迁移」里先只读扫描，再按需导入兼容的记忆库、黑话、表情包和共享设置。

**不用自己给 Agent 拼一套记忆流程。** 群里有人问「上次那家店叫什么来着」，Silica 会把近期群聊一起用于检索，按当前话题和参与者整理线索。信息不够，Agent 还可以通过 MCP 补查聊天记录。群聊和私聊默认不跨会话召回。你可以单独配置哪些会话共享记忆、表达和黑话。

**群里聊得快，少等一次交接。** 在我们移植的麦麦版本里，规划和写回复分两步。Silica 让同一个 Agent 在一轮里决定要不要接话、查什么、怎么回，写好就能直接发。需要翻记录、看图时，一轮里仍可能有多次模型推理和工具调用。

## 聊久了，怎么少一点「AI 味」？

- **分清是谁说的。** 群友说「小林喜欢天文摄影」，和小林自己说「我喜欢天文摄影」，是两回事。如果「喜欢天文摄影」还是画像里一条未确认的线索，只有话题相关、能查到小林本人的原话时，Silica 才会把它作为参考交给 Agent。原话撤回后，这条线索就不再自动带入。
- **允许别人打断。** 一段回复分三条发，第一条刚出去，对方又补了一句。Silica 会停下还在排队的两条，下一轮告诉 Agent 哪句发了、哪句没发，聊天记录里只留实际发出的部分。
- **留意自己的口头禅。** 如果 Bot 最近总用「确实」开头，或每次都用「对吧」收尾，Silica 会在合适的闲聊回合提醒它换个说法。这个检查按会话进行，不需要再请一个模型逐句改稿。

[记忆和对话调试](docs/setup.md#记忆和对话调试) · [人物画像核验用例](tests/test_silica_profile.py) · [分段发送用例](tests/test_stage2_architecture.py) · [重复表达用例](tests/test_anti_slop.py)

## 为什么目前只接 Antigravity 和 Codex？

有的模型很会调工具，一回到群里却像在写工作汇报。我们希望模型既能选对工具、传对参数，又能保持角色的口吻。

这套单回合流程主要围绕 Antigravity 里的 **Gemini 4 Neon、Gemini 4 Carbon** 和 Codex 里的 **GPT-6.3 Astra** 设计。按我们的使用体验，试过的大多数模型很难兼顾这两件事，这三个模型比较符合我们的要求。两个后端里的其他模型也可以试，实际可选项由账号决定。其他 Agent 在技术上也可能接入，目前还没有适配和验证。

## 接入方式和权限

**你决定它能做什么。** 可以先只接一个私聊，让它发文字。想扩大到群聊，或者开放图片和文件权限，再按会话授权。控制台里能看收到的消息、这一轮的处理过程和发送回执。

| 你想用什么 | Silica 怎么接 |
| --- | --- |
| 在 Antigravity 里用 Gemini | 通过本机 `agy acp` 维持会话，文字和入站图片一起交给 Agent |
| 用 Codex 聊天 | 通过本机 `codex app-server` 运行，单独登录 Bot 账号、选择模型 |
| 聊天和后台学习分开用额度 | 前台继续用选定的 Agent，后台学习可另配 Codex 账号池或模型 API |

两种前台都通过 MCP 使用 Silica 的聊天和记忆工具。**公开版只包含 Silica 本体，默认不安装任何插件。** 基础聊天、记忆和学习都属于本体。向量检索、语音和后台学习等功能按需配置，部分服务需要另外提供凭据。扩展功能见[插件接入说明](docs/release.md#原生插件如何装卸)。

## 跑起来试试

准备好 [uv](https://docs.astral.sh/uv/)，在源码目录打开 PowerShell。下面的命令会在 `my-instance` 里新建一个实例。

```powershell
uv sync --frozen --python 3.13 --no-dev
.\.venv\Scripts\silica.exe --root .\my-instance
```

打开[本机控制台](http://127.0.0.1:18780/)，用 `my-instance\data\webui_auth.json` 中的 `access_token` 登录。第一次启动会生成[默认配置](examples/config.example.toml)，不需要从头填一遍。

### 接 QQ 要用什么？

**OneBot 11** 是 Silica 用来收发 QQ 消息的通信协议。你需要另行准备一个能登录 Bot QQ 号、同时提供 **HTTP API** 和 **正向 WebSocket** 的服务。

我们用 **SnowLuma** 做过本地 QQ 接入测试。Silica 不附带 SnowLuma。如果你已经有其他 OneBot 11 服务，可以按[接入指南](docs/setup.md#接上-qq)核对接口，先试通一个私聊。

Silica 默认在线启动，新实例的 QQ 接入和值守开关初始都关闭。确认能收消息后，再登录 Agent、开启值守。

[使用 wheel 安装](docs/setup.md#安装和启动) · [收不到回复怎么办](docs/setup.md#收不到回复怎么办) · [记忆和对话调试](docs/setup.md#记忆和对话调试)

## 数据放在哪里？

`my-instance` 保存这个实例的配置、凭据、聊天和记忆。Bot 登录目录另存，位置见[账号与后台任务](docs/setup.md#账号与后台任务)。请勿公开实例目录、授权文件或含令牌的截图。

使用外部 Agent 或模型服务时，处理请求所需的消息、图片和相关记忆可能发给服务方，并消耗相应账号额度。接入群聊前，请先确认允许处理哪些会话和内容。

## 从 MaiBot 移植了什么？

群里连发几条消息时先等一等，回复时引用其中一句，把长回复拆成几个气泡，慢慢学会群里的黑话和常用表情，这些做法都来自 MaiBot。控制台也沿用了 MaiBot Dashboard 的部分布局和交互。

**Silica 主要改的是前台对话架构。** 我们把移植版本中 Planner 和 Replyer 的工作交给同一个外部 Agent，把查记忆、取图片、发消息等能力做成 MCP 工具。Silica 为每个私聊和群聊维护独立会话，检查权限并记录发送结果。后台学习另行调度，可以和前台使用不同的账号或模型。

感谢 MaiBot 团队、A_Memorix 作者、插件作者和各位上游贡献者。Silica 由我们独立维护，与 MaiBot 官方仓库没有隶属关系。

[来源、署名和许可](THIRD_PARTY_NOTICES.md) 里可以查到对应的上游版本、文件和改动，也列出了词表、提示词和集成组件的来源。

## 许可及对应源码

Silica 自有部分采用 [GPL 第 3 版](LICENSE)，随附的 AGPL、MIT、Apache 等组件保留各自许可。完整说明和相关条款见 [许可与来源](THIRD_PARTY_NOTICES.md)。请在分发时一同保留原有许可、署名及修改记录。

正式构建包含同一版本的完整源码，可在控制台「关于 Silica」下载。使用源码安装时，如需提供这个下载入口，安装依赖后在源码根目录运行 `.\.venv\Scripts\python.exe scripts/build_release.py --source-only`。若向远程用户提供聊天等网络交互，请先按[发布说明](docs/release.md)提供他们能实际访问、免费获取的对应源码链接，并在修改部署版本后同步更新。控制台只监听本机。

## 参与项目

[更新记录](CHANGELOG.md) · [贡献指南](CONTRIBUTING.md) · [安全问题私下反馈](SECURITY.md) · [构建与发布检查](docs/release.md)
