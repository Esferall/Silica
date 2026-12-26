# 构建、验证与源码分发

## 开发环境

建议在 Windows PowerShell 中使用 Python 3.13、uv 0.12.1、Node.js 24.18.0、pnpm 11.21.0 和 Chrome 或 Edge。根目录的 Python 锁文件和前端的 pnpm 锁文件分别固定依赖。浏览器交互测试在本地替代外部请求，不需要真实聊天账号。自动化收发测试使用模拟的 OneBot 11 服务。SnowLuma 用于本地接入联调，构建和运行自动化测试均无需安装它。非默认浏览器路径可用 `CHROMIUM_PATH` 指定。

在源码根目录逐步运行，出现错误先停止。重建界面后，复核 `scripts/release-files.txt` 中的静态文件名。只增加检查过的公开文件。

```powershell
uv sync --locked --python 3.13
pnpm --dir webui-frontend install --frozen-lockfile
npm --prefix webui-frontend run build
npm --prefix webui-frontend run test:browser
.\.venv\Scripts\python.exe scripts/check.py --webui
.\.venv\Scripts\python.exe scripts/check.py --all --test
.\.venv\Scripts\python.exe scripts/build_release.py
```

如依赖和构建后端已在本地缓存，最后一步可加 `--offline`。本地源码模式只需生成下载入口时用 `--source-only`。若代码或界面发生变化，需重新构建并复核。内嵌记忆库的静态检查独立执行，详见 [AGENTS.md](../AGENTS.md)。测试通过不代表外部账号授权、模型额度或 QQ 连接有效。

## 本地 Git 检查

只运行 Silica 无需安装 Git 钩子。开发者首次克隆并安装依赖后，在仓库根目录运行 `uv run --frozen python scripts/git_guard.py install`。仅写入本仓库的 Git 钩子目录，遇到其他钩子会保留原文件并报告。换仓库或移动虚拟环境后请重新安装。

- 提交前核对整个暂存区、同一版本的 `scripts/release-files.txt` 和常见敏感内容。增加、重命名或删除公开文件时同步调整并暂存清单。只改磁盘上的文件不会更新已暂存的内容。
- 推送前核对待推送分支和标签可达的提交、历史文件及说明。旧提交中的秘密即便已从最新版本移除也会被拦截。检查会标明有问题的提交。先处理历史和受影响的凭据，再决定如何发布。
- 两道检查和构建脚本会在本机对照实例配置、插件和部分授权字段。真实设置留在实例下的 `config/` 和 `data/`。公开默认值由配置模型生成，在 `examples/config.example.toml` 中可查阅。项目自己的 `.agents/hooks.json` 不参与分发。

钩子只对已安装它们的本机生效，也无法判断所有昵称、聊天原句和个人经历。提交前仍应检查作者名和邮箱、示例、界面占位符及测试素材，只用虚构数据。

## 自动检查

[Silica CI](../.github/workflows/ci.yml) 在推送、拉取请求或手动触发时使用全新 Windows 环境。先检查 Git 中的公开文件，再临时构建界面与仓库中的版本比对，接着运行浏览器和 Python 测试。通过后才构建并保存候选产物，保留七天。工作流只读取仓库，不创建 Release，也不发布到软件包仓库。

仓库启用后，请在 GitHub 设置中开启私密漏洞报告，让[安全反馈](../SECURITY.md)有独立入口。首次发布前确认自动检查通过，并下载候选产物复核。若手工构建，使用相同的工具版本。Python 依赖锁定到 PyPI，请勿将个人镜像地址或凭据写进锁文件。

## 发布边界

构建脚本按明细清单逐个读取文件，检查路径和常见秘密格式，在隔离目录构建 wheel。它会检查包内模块、界面、词表、记忆模板、许可及源码包是否与清单中的文件一致。发现新文件时请先人工检查内容和来源，再更新清单。出错时不要把工作目录直接打包。

- `dist/silica-source.zip` 包含对应版本源码、前端源文件、锁文件、构建和测试脚本、许可及说明。
- `dist/silica_mcp-0.1.0-py3-none-any.whl` 是本版本的安装包，其中也携带同一份源码。
- `dist/release-manifest.json` 给出两项产物及其公开输入的 SHA-256。使用 `Get-FileHash` 复核下载文件。仅生成源码时清单另存为 `source-manifest.json`，不会更新旧 wheel。
- 构建器会把同一份源码包放在包内的 `_release` 目录，供本地控制台的 `/source` 下载。此接口不打包运行目录，不接受自定义文件路径。

发布前解压审核候选，检查样例、测试数据、锁文件、许可证及前端资源。只有本次清单中的公开产物可以交付。任何实例目录、密钥、Token、数据副本、运行日志、用户模型、浏览器状态和认证目录均应独立存放。构建脚本没有上传或推送步骤。

## 提供对应源码

保留 [原作者及许可](../THIRD_PARTY_NOTICES.md) 和修改说明。若自行修改程序，记录修改日期及范围，更新被修改部分的声明，重新生成对应源码和安装包。

通过网络向远程用户提供交互前，把**正在运行版本**的完整源码包放到他们能免费访问的位置。在机器人介绍、欢迎说明或用户可见的服务页面放置清晰的下载链接，确保私聊、群聊和其他网络交互用户都能看到。用没有管理员权限的客户端实际下载并比对清单，不能把本机回环地址当作远程入口。没有必要开放管理端口，也不要在源码中写入用户信息或部署凭据。

## 原生插件如何装卸

公开版不附带任何插件。Silica 启动时查找用户自行安装的原生插件。增删插件后重启进程，启用、停用和会话放行仍在插件管理页操作。插件的 ID 用来匹配配置和启用状态，升级时保持 ID 不变。移除代码后，原有数据和开关保留在实例中。

### 写一个最小插件

在 `src/maibot_mcp/plugins/example.py` 放入下面的内容。多文件插件也可以使用 `example/__init__.py` 作为入口。名称以小写英文字母开头，后续可用小写字母、数字和下划线。不要让文件和目录同名。

```python
from maibot_mcp.plugin_runtime.contracts import NativePlugin, NativePluginMeta
from maibot_mcp.plugin_runtime.native import PluginHost


class Example(NativePlugin):
    meta = NativePluginMeta(
        plugin_id="example.hello", name="问候", version="1.0",
        description="用于验证插件装卸", default_enabled=False,
    )


def create_plugin(host: PluginHost) -> Example:
    return Example(data_dir=host.data_dir_for(Example.meta.plugin_id))
```

重新启动后检查插件管理页。移走示例并重启，列表中应不再出现它。本体发布清单拒绝插件实现和独立工作台。开发者应单独保存和分发插件，并保留各自的来源与许可。

### 接口和职责

- 宿主通过 [PluginHost](../src/maibot_mcp/plugin_runtime/native.py) 提供[服务接口](../src/maibot_mcp/plugin_runtime/ports.py)。插件自己装配依赖，使用自己的数据目录、配置和数据库映射。不要导入应用入口、读另一个插件的对象或让宿主注册专用名字。
- 用 [NativePlugin](../src/maibot_mcp/plugin_runtime/contracts.py) 的生命周期方法管理任务和连接。工具由 `get_tools` 声明。需要和正文一起发出的内容用 `reply_attachment` 声明，插件负责检查附件归属、逐项确认送达，宿主负责权限与回执。
- 源码插件在入口模块声明 `AGENT = AgentFeatures(...)` 可提供工具说明、预览路径和提示词。安装清单在进程启动期间固定。涉及专用会话的能力可使用 `SessionMode` 和 `BridgeHints`。权限检查仍在运行时执行。
- 管理接口用 `mount_routes` 挂载，宿主统一加上 `/api` 前缀。常规设置用插件配置表单，会话编辑可声明 `session_editor`。自定义工作台在 `webui-frontend/src/plugins/<workspace>/index.tsx` 导出 [Workspace](../webui-frontend/src/plugins/registry.ts) 并重新构建前端。只有后端已注册对应 `workspace`，界面才提供入口。
- 插件使用自己的配置，不需要往全局配置里加字段。原生插件在宿主进程内执行，仅安装信任的代码。插件市场提供的 SDK 插件仍走独立工作进程。

### 仅在本机使用的原生插件

从源码目录启动时，可以将自己信任的 Python 包放在本机的 `.silica-local/native_plugins/` 下。每个包以 `create_plugin(host)` 返回一个 `NativePlugin` 实例。插件与宿主拥有相同权限，只加载经过审查的代码。使用其他实例目录启动时不会加载源码目录的本地插件。

在该目录的 `enabled.txt` 中逐行填写要加载的包名，增删后重启。运行期间的开关和会话权限由插件管理页保存。插件可声明会话状态、独立记忆域、专用工具和会话编辑表单。工具执行仍由宿主检查授权。

将不应发布的唯一标识逐行写入同目录的 `nonpublic.txt`。提交、推送及打包时都会核对这些标识。检查只能识别列出的内容，仍需人工审查差异和发布文件清单。推送检查也会检查祖先提交。旧历史中存在私有内容时，请先整理历史。
