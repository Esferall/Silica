# 更新记录

## [0.1.0](https://github.com/Esferall/Silica/releases/tag/v0.1.0) · 2026-12-26 · 首次公开发布

Silica 从 [MaiBot](https://github.com/Mai-with-u/MaiBot) 移植了聊天、记忆和学习等功能。前台改由外部 Agent 组织一轮对话，Silica 通过 MCP 提供工具并管理权限和发送结果。各部分的原作者、版本和改动见[来源及许可](THIRD_PARTY_NOTICES.md)。

- 可用 Antigravity ACP 或 Codex app-server 接入前台聊天，按私聊和群聊分别维护会话。
- 保留本机长期记忆、人物画像、图片记忆和后台学习。前台与后台可以分开配置账号。
- 新实例自动生成默认配置和管理凭据，默认在线启动。接入 QQ 和开启值守需要手动设置。
- 在「关于 Silica」查看版本、来源、许可和对应源码。正式构建自带源码包，源码安装可在本机生成。

首次使用请看[接入指南](docs/setup.md)。

### 2026-12-27 · 重新构建 v0.1.0

- 本次只发布 Silica 本体，不预装插件。聊天、记忆和学习保留在本体中。需要扩展时，可通过[原生插件接口](docs/release.md#原生插件如何装卸)自行接入。
- 同步更新源码、安装包和校验清单。版本号保持不变，旧包的校验值已不适用。需要替换旧安装时，请下载本次构建，在安装命令中加上 `--reinstall-package silica-mcp`。
