# Silica 许可、来源与修改说明

**2026-12-26 · Silica 贡献者**。Silica 是独立维护的项目，包含从 MaiBot 及其集成组件移植和修改的代码。原作品的版权和许可归其各自权利人所有。除另有标注的部分外，Silica 自有代码按 [GNU GPL 第 3 版](LICENSE)（GPL-3.0-only）提供。软件按各许可的免责条款提供，不附带担保。

## 项目沿革与修改范围

Silica 以 [Mai-with-u/MaiBot](https://github.com/Mai-with-u/MaiBot) 的聊天、记忆、学习、插件接口和管理界面为基础。早期开发直接移植了多处源码、词表和提示词，也按原项目的交互与行为重写了部分功能。原作者及上游贡献者的署名和许可随相应内容保留。

本项目的主要修改是重新划分程序与模型的职责。移植基准中的规划与回复流程可参见 [MaiBot 的动作判断](https://github.com/Mai-with-u/MaiBot/blob/478f671e64467121fd3e39205c8d3507b5ce0bd6/src/maisaka/planner_action_judge.py) 和 [回复生成](https://github.com/Mai-with-u/MaiBot/tree/478f671e64467121fd3e39205c8d3507b5ce0bd6/src/chat/replyer)。Silica 由 [OneBot 接入](src/maibot_mcp/onebot)接收消息，[Agent 桥接](src/maibot_mcp/bridge)把当前会话交给 Antigravity 或 Codex，[MCP 工具](src/maibot_mcp/mcp_gateway)处理按会话授权的检索、回复、发送和回执。后台学习另行调度。

下文按可核实的来源区分原文保留、代码移植、行为参考和接口兼容。文件路径用于定位相关部分，部分文件也包含后续改写。无法确认首次引入版本、作者或直接复制范围的条目，会注明现有证据的边界。

## 组合程序与源码

本项目同时包含 GPLv3 与 AGPLv3 组件。按照 [GPLv3 第 13 条](https://opensource.org/license/gpl-3.0) 和 [AGPLv3 第 13 条](https://opensource.org/license/agpl-3.0)，各部分保留相应许可，AGPLv3 的远程网络交互要求适用于组合程序整体。分发时请一并保留本说明、原有署名、修改声明和各组件许可全文。

部署修改版提供网络交互时，请让所有远程用户都能清楚地看到免费获取**该运行版本完整对应源码**的入口，包括聊天端和控制台用户。Silica 的控制台入口为 `/source`。部署者需确保用户实际可达，源码应包含修改、前端源文件、构建和安装所需脚本。单独提供上游地址或未修改版本不能覆盖本地改动。请将密钥、聊天记录、个人配置和运行数据与源码分开。

## MaiBot 主体与插件接口

感谢 [Mai-with-u/MaiBot](https://github.com/Mai-with-u/MaiBot) 团队和贡献者。核对基准为 [v1.4.5，478f671](https://github.com/Mai-with-u/MaiBot/tree/478f671e64467121fd3e39205c8d3507b5ce0bd6)，不代表全部文件都从这次提交首次引入。上游 [GPLv3 许可](https://github.com/Mai-with-u/MaiBot/blob/478f671e64467121fd3e39205c8d3507b5ce0bd6/LICENSE) 及 [EULA 第 1.2、2.1、2.2 条](https://github.com/Mai-with-u/MaiBot/blob/478f671e64467121fd3e39205c8d3507b5ce0bd6/EULA.md) 区分了主体与另行授权的组件。这里对 GPLv3 主体采用第 3 版。原有 GPL-3.0-or-later 部分保留其后续版本选择权。

下表按功能列出移植、改写和兼容关系。左栏相对于 [src/maibot_mcp](src/maibot_mcp)，中栏源码路径相对于 [MaiBot v1.4.5](https://github.com/Mai-with-u/MaiBot/tree/478f671e64467121fd3e39205c8d3507b5ce0bd6)。

| Silica | 上游或参考实现 | 适配内容 |
| --- | --- | --- |
| `focus/debouncer.py`、`focus/turn_gate.py`、`focus/group_manager.py` | `src/chat/debounce/controller.py`、`src/maisaka/turn_trigger/`、`src/chat/message_receive/bot.py` | 移植连发消息合并、群聊发言时机判断和指令目标检查，接入逐会话队列 |
| `postprocess/quote.py`、`postprocess/splitter.py`、`postprocess/guard.py` | `src/maisaka/scenes/` 中群聊与私聊的 `quoting.py`、`src/chat/utils/utils.py`、`src/chat/replyer/gemini_output.py` | 移植引用概率、拆分、打字延迟和草稿过滤，在消息实际发送前执行 |
| `learning/expression_selector.py`、`learning/review_store.py`、`learning/service.py`、`postprocess/anti_slop.py` | `src/learners/`、`src/chat/replyer/maisaka_expression_selector.py`、`src/chat/replyer/expression_vector_index.py`、`src/maisaka/jargon_context_matcher.py` | 移植表达清洗、加权采样、相似度筛选和黑话匹配规则，改写学习任务与审核流程 |
| `emoji/manager.py` | `src/emoji_system/emoji_manager.py`、`src/emoji_system/semantic_match.py` | 沿用表情语义检索、最近使用记录和按使用次数加权淘汰的设计，接入本地索引和发送回执 |
| `memory/injection.py`、`media/images.py` | `src/maisaka/lightweight.py`、`src/maisaka/memory/`、`src/maisaka/visual/emoji_image_cache.py`、`src/maisaka/visual/message_limiter.py` | 适配轻量会话、记忆注入及来源范围，沿用图片尺寸和数量限制 |
| `memory/admin_service.py`、`webui/memory_router.py` | `src/webui/routers/memory.py` | 段落检索条件、事实编辑字段与上游对应，接入本机管理接口 |
| `core/schedule.py` | `src/maisaka/builtin_tool/schedule.py`、`src/services/schedules/` | 沿用创建、持久化和触发提醒的设计，交由 Silica 调度并投递到对应会话 |
| `core/config.py`、`core/maibot_importer.py`、`core/data_migrator.py` | MaiBot 的 `bot_config.toml`、`MaiBot.db`、人物和会话标识、学习与表情数据格式 | 兼容并映射配置项、会话组、人格和已有数据。导入的用户内容不随项目分发 |
| `plugin_market/sources.py`、`plugin_market/service.py`、`plugin_runtime/` | `src/plugin_market/`（含 `releases.py`、`statistics.py`）、`src/common/git_source.py`、`src/core/plugin_usage.py` | 插件版本、统计字段、镜像命名和权限规则与 MaiBot 对应，增加面向外部 Agent 的兼容性检查与运行管理 |
| `media/files.py`、`core/event_loop_watchdog.py`、`core/llm_client.py` | `src/files/network.py`、`src/common/event_loop_watchdog.py`、`src/common/http_client.py` | 移植下载地址检查和事件循环监测，共享 SSL 上下文的实现与上游对应 |

草稿过滤还移植了 `reply_draft_guard` 1.0.2 的 `guard.py`，插件清单标注 GPL-3.0-or-later，作者栏为“本机插件”。本次选用第 3 版，未找到可引用的公开仓库。

### MaiBot 1.5 增量移植

2026-12-26，Silica 从下述 MaiBot v1.5.0 的 A_Memorix 移植了 SQ8 分块读取、向量元数据与输入指纹的紧凑存储、话题图批量检索及索引恢复逻辑（`storage/windowed_sq8.py`、`storage/packed_hashes.py`、`storage/vector_metadata.py`、`storage/input_fingerprints.py` 等）。适配了 Silica 旧索引无文件校验值的情形，保留原后台任务和会话边界。`core/utils/atomic_file.py` 中的共享读取与原子替换函数来自同版本 MaiBot 的 [src/common/atomic_file.py](https://github.com/Mai-with-u/MaiBot/blob/63208b6c22e29d8a2918e9624ab1ee3222bbcee7/src/common/atomic_file.py)，适用 MaiBot 本体的 GPL 第 3 版条款。

2026-12-26，Silica 参考 [MaiBot v1.5.0，63208b6](https://github.com/Mai-with-u/MaiBot/tree/63208b6c22e29d8a2918e9624ab1ee3222bbcee7) 的 `src/maisaka/memory/person_profile.py`、`src/services/recent_chat_memory.py` 和 `src/webui/routers/agent.py`，适配了会话画像、群聊话题召回及控制台向选中会话回传的交互。Silica 使用自己的 MCP 批次、会话授权和前台账号桥接。

同版本 [src/A_memorix/core](https://github.com/Mai-with-u/MaiBot/tree/63208b6c22e29d8a2918e9624ab1ee3222bbcee7/src/A_memorix/core) 的 `retrieval/topic_graph_*.py`、`storage/person_verification.py`、画像服务、图存储、向量存储及检索范围处理按下文 A_Memorix 的 AGPL-3.0-only 条款使用。移植时调整了导入路径、索引接口、来源消息核验及会话过滤，沿用 Silica 的证据和消息存储。

### 错字词表与提示词

- [中文错字处理](src/maibot_mcp/postprocess/chinese_typo.py) 移植了 MaiBot 团队 [chinese_typo 1.0.0](https://github.com/Mai-with-u/MaiBot/tree/478f671e64467121fd3e39205c8d3507b5ce0bd6/src/plugins/built_in/chinese_typo) 的同音字、词典替换及关键词反应。按清单的 GPL-3.0-or-later 授权选用第 3 版，合并到宿主后处理模块。
- [typo_words.tsv](src/maibot_mcp/postprocess/typo_words.tsv) 是 MaiBot 提取的词对表，保留了原内容及随附的 [Apache-2.0 全文](src/maibot_mcp/postprocess/typo_words.LICENSE) 和 [来源、版本与提取过程](src/maibot_mcp/postprocess/typo_words.NOTICE)。原说明列出 [pycorrector](https://github.com/shibing624/pycorrector/blob/fc8aa56c336276fbd8cdd3a49eef505dc67b8a6e/tests/custom_confusion.txt) 和 [shibing624/CSC](https://huggingface.co/datasets/shibing624/CSC/tree/40f6a4b1a42c0bcb74aaf1ea3c8bba5ce140b021)（SIGHAN、Wang271K）。这里不分发原始训练句。
- [记忆提示词](src/maibot_mcp/memory/prompts) 中的 `a_memorix_chat_summary.prompt`、`a_memorix_fact_deduplication.prompt` 和 `memory_fuzzy_modify_plan.prompt` 保留 [MaiBot 主项目中文模板](https://github.com/Mai-with-u/MaiBot/tree/478f671e64467121fd3e39205c8d3507b5ce0bd6/prompts/zh-CN/main) 原文，按主体 GPLv3 处理。Silica 另行调整了模板加载、关系提取和学习任务组装。

## A_Memorix

[A_Dawn / A_memorix](https://github.com/A-Dawn/A_memorix) 采用 [AGPL-3.0-only](https://github.com/A-Dawn/A_memorix/blob/main/LICENSING.md)。Silica 的 [内嵌目录](src/maibot_mcp/memory/a_memorix) 来自 [MaiBot 集成版](https://github.com/Mai-with-u/MaiBot/tree/478f671e64467121fd3e39205c8d3507b5ce0bd6/src/A_memorix)（该处模块标注 2.0.0）。本项目修改了宿主接口、配置、模型与检索接入等部分。保留 [AGPLv3 全文](src/maibot_mcp/memory/a_memorix/LICENSE)、上游 [2026-03-18 给 MaiBot 的附加授权](src/maibot_mcp/memory/a_memorix/LICENSE-MAIBOT-GPL.md) 及相关贡献者权利。该特许限定在 MaiBot 项目范围内，Silica 未主张享有它。Silica 对内嵌 A_Memorix 按 AGPLv3 处理。

2026-12-27，Silica 将可选功能从本体分离，本版仅包含插件接口和管理功能，不随包分发插件。上述集成的记忆模块仍属于本体。

## 管理界面

[WebUI 源码](webui-frontend/src) 使用独立的路由、表单和后台接口。配置和学习页面参考 [MaiBot Dashboard 1.10.5](https://github.com/Mai-with-u/MaiBot/tree/478f671e64467121fd3e39205c8d3507b5ce0bd6/dashboard) 的页面组织和操作方式。随附其 [AGPLv3 全文](LICENSES/AGPL-3.0-only.txt)，来自 Dashboard 的部分沿用该许可。

- [记忆管理类型](webui-frontend/src/pages/memory/types.ts)中的部分接口定义与上游 `dashboard/src/lib/memory-api.ts` 对应。
- [快捷聊天控制](webui-frontend/src/components/bot-config/BasicTab.tsx)、[学习页面](webui-frontend/src/pages/learning/LearningPage.tsx)和[黑话分类](webui-frontend/src/pages/learning/JargonTab.tsx)沿用 MaiBot 的界面设计，黑话统计字段与上游 `dashboard/src/routes/resource/jargon/index.tsx` 对应。Silica 改为读写本机设置、学习记录和会话权限。

[前端随包声明](src/maibot_mcp/webui/static/THIRD_PARTY_NOTICES.txt) 由构建过程按实际依赖版本生成，含 React、React DOM、React Router、React Router DOM、Scheduler、Tailwind CSS、Vite 运行时代码及 Lucide React 的许可和版权信息。Lucide 标注的 Feather 图标部分另附 [Cole Bemis 的 MIT 许可](LICENSES/MIT-Feather.txt)，参见 [Feather 上游](https://github.com/feathericons/feather/blob/main/LICENSE)。

## 协议、运行依赖和外部服务

以下列出接口和依赖关系。使用某个服务的接口，不代表分发了该服务的程序、模型、账号、媒体或数据集。

- **QQ 接入测试。** Silica 在本地使用 SnowLuma 进行过 OneBot 11 接入测试。此处列出名称仅为说明测试环境。Silica 与 SnowLuma 独立维护，未随源码或安装包分发 SnowLuma 的程序、资源或账号数据。所需接口见[接入指南](docs/setup.md#接上-qq)。
- **会话和工具。** [OneBot 11](https://github.com/botuniverse/onebot-11) 用于接收事件与调用发送动作。[MCP](https://modelcontextprotocol.io/) 用于提供工具，运行时使用 Python `mcp` 包。[Antigravity 桥接](src/maibot_mcp/bridge/agy_acp.py)使用 [ACP](https://agentclientprotocol.com/)，[Codex 桥接](src/maibot_mcp/bridge/codex_process.py)使用本机 `codex app-server`。QQ 协议端和两种 Agent 客户端由使用者另行安装。
- **MaiBot 插件。** [插件工作进程](src/maibot_mcp/plugin_runtime/sdk_worker_client.py)使用 [Mai-with-u/maibot-plugin-sdk](https://github.com/Mai-with-u/maibot-plugin-sdk) 的 v2 接口，按插件在独立环境安装 SDK 与依赖。插件市场的目录和下载来源由相应服务与插件作者提供。安装后的外部插件遵循各自许可。
- **语音服务。** [语音模块](src/maibot_mcp/media/tts.py)支持对接 [GPT-SoVITS](https://github.com/RVC-Boss/GPT-SoVITS)。
- **图片插件。** 未从现有记录确认该模块有可单列的外部插件版本。
- **依赖清单。** Python 运行、开发和构建依赖见 [pyproject.toml](pyproject.toml)，具体解析版本和下载来源见 [uv.lock](uv.lock)。前端直接依赖见 [package.json](webui-frontend/package.json)，直接及间接依赖版本见 [pnpm-lock.yaml](webui-frontend/pnpm-lock.yaml)。安装时的依赖清单和实际编译进界面的组件范围不同，后者以上面的前端随包声明为准。

本说明针对仓库中的代码、数据和随包构建产物。另行安装的依赖、插件、模型、字体及用户导入的媒体或数据需按各自的来源和许可使用。
