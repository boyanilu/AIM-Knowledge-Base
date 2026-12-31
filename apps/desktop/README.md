# AIM Knowledge Base 桌面版

从 0.0.7 原地升级到 0.0.8 时，请沿用原安装目录和向量模型配置。默认本机库可继续查询旧文档、接着原对话提问，无需重新计算向量。首次在某列执行关键词检索时，LanceDB 会更新该列的全文索引，查询可能较慢。升级后可用一条之前查过的问题核对原文和引用。

AIM Knowledge Base 桌面版用 Electron 承载现有 Next.js 工作台，并在本机管理两个随包运行的服务。

- Next.js standalone 本地 Web 运行时；
- PyInstaller `onedir` 形式的 FastAPI/Python sidecar。

桌面版默认打开完整主面板，产品界面和路由继续来自 `apps/web`。首版不拆分宠物窗口，也不维护第二套前端。

## 本地开发

要求：

- Node.js 22.12 及以上，建议使用 22 或 24 的最新补丁版；
- Python 3.11；
- `apps/web`、`apps/api` 和 `apps/desktop` 的依赖已经安装。

首次准备：

```bash
cd apps/web
npm ci

cd ../api
uv sync --frozen --extra dev --extra desktop

cd ../desktop
npm ci
```

启动 Web、API 和 Electron：

```bash
cd apps/desktop
npm run dev
```

Windows 开发版使用 `%APPDATA%\AIM Knowledge Base Development\`，单独启动 Web 和 API，首选端口分别是 32101 和 8000。端口占用时自动选择空闲端口。macOS 开发版继续复用 3000 和 8000 上已有的服务。退出 Electron 时，开发脚本会关闭自己启动的子进程。

### 按版本启动和打包

完成依赖安装后，在仓库根目录运行以下任一命令。开发版由同一个启动器管理 Web、API 和 Electron。同一版本的桌面和浏览器共用知识库，可以直接在浏览器访问启动日志中的地址。

```powershell
node scripts/edition.mjs dev a --desktop
node scripts/edition.mjs dev b --desktop
```

开发数据默认保存在仓库的 `.data/editions/<id>/`，窗口会话和本机权限保存在该目录的 `desktop/` 下。关闭桌面窗口后再切换同版的启动方式。不同版本可以同时运行。启动器会在桌面端 TypeScript 变更后重新编译。

Windows 上按顺序构建客户版。每次构建会刷新 Web 构建缓存，安装器分别写入 `apps/desktop/release/a/` 和 `apps/desktop/release/b/`。

```powershell
node scripts/edition.mjs build a --desktop
node scripts/edition.mjs build b --desktop
cd apps/desktop
npm run test:windows-backend -- release/b/win-unpacked --edition b
npm run test:packaged-web -- release/b/win-unpacked
```

安装包固定携带选定的 [版本配置](../../editions) 和图标，首次启动创建独立空库。请为 A 和 B 选择同级目录，例如 `D:\AIM\a` 和 `D:\AIM\b`，安装器会拒绝共用目录或嵌套安装。安装后的数据位于所选目录的 `data/<id>/`，免安装预览版位于 `%APPDATA%\AIM Knowledge Base-<id>\data\<id>\`。按 `Ctrl+Shift+W` 可查看实际位置。桌面版只连接本版的本机工作区，连接信息写在该库的 `connection.json`。安装程序不会接管未标注版本的旧知识库或复制开发数据。客户版关闭公共自动更新，请使用相同 ID 的安装包原地升级。

下文的默认安装位置、NAS 和公共更新渠道适用于未指定版本的桌面端。

## 用户下载与更新

桌面版仅发布 Windows x64 安装包。[Latest](https://github.com/boyanilu/AIM-Knowledge-Base/releases/latest) 指向最新代码版本。若是修订版，请点发布说明中的 Windows 链接，到上一个桌面版下载 `AIM-Knowledge-Base-Setup-<版本>-win-x64.exe`。桌面版的安装包在 Windows 构建和质量检查通过后出现。

- NSIS 安装器和 Windows「已安装的应用」中的发布方为 `aimlab`。安装器当前未签名，Windows 安全提示仍可能显示“未知发布者”。可用 PowerShell 的 `Get-FileHash -Algorithm SHA256` 对照同一版本的 `SHA256SUMS.txt`。
- 客户端后台检查更新。点击“下载更新”后才下载，完成后点击“重启并安装”才安装。普通退出或重启会保留原版本。

## GitHub 发布流程

以下流程从 v0.0.9 之后生效。历史版本沿用各自标签上的工作流。

1. 在最新 `dev` 上汇总本批改动。修订版可用 `node scripts/release-public.mjs --next-patch` 计算下一版本，桌面版由维护者指定 `X.Y.0`。准备版本与更新日志，测试后通过发布 PR 合入 `main`。
2. 对合并提交执行 `node scripts/release-public.mjs --tag-only X.Y.Z --dry-run`，确认后去掉 `--dry-run` 推送注解标签。推送本身不会发布。确认标签与提交一致，再从该标签启动 [Release](../../.github/workflows/release.yml)。

   ```powershell
   $tag = Read-Host "已推送的稳定标签 (vX.Y.Z)"
   gh workflow run release.yml --repo boyanilu/AIM-Knowledge-Base --ref "$tag"
   ```

3. 在 [Release 运行记录](https://github.com/boyanilu/AIM-Knowledge-Base/actions/workflows/release.yml)核对标签和提交。验证 Latest、源码、[个人版 CLI](../../integrations/aimkb-cli/README.md) 和[三个 DSH 包](../../integrations/dsh-kg/docs/releasing.md)。修订版到此结束，确认只有四个附件，Windows 链接和更新通道仍指向原桌面版。
4. 仅对明确批准的 `X.Y.0`，按下节启动 [Desktop Release](../../.github/workflows/desktop-release.yml)。完成[更新验收](#更新验收)后再发布下一版。中断时用原构建产物重跑失败的任务，保留已有标签和附件。

### 手动测试与补发

需要提前验证打包或为支持 Windows 的旧流程补发时，打开 **[Actions → Desktop Release](https://github.com/boyanilu/AIM-Knowledge-Base/actions/workflows/desktop-release.yml) → Run workflow**。可选的 [Desktop Dependency Cache](../../.github/workflows/desktop-dependency-cache.yml) 在 `main` 预热依赖。需要比较缓存和打包耗时时，参见 [Windows 发布性能核对](../../docs/desktop-release-performance.md#核对-windows-构建耗时)。

| 运行来源 | `publish_tag` | 结果 |
| --- | --- | --- |
| `main` | 留空 | 完成质量检查、Windows 打包、安装和更新测试。构建产物保留 7 天，不对外发布。 |
| 与目标标签同一提交的 `main` 或该标签 | 最新稳定标签 `vX.Y.0` | 检查通过后向已有的稳定版追加 Windows 文件，再更新应用内渠道。 |

补发前检查对应版本的 Release 和 Desktop Release 记录，确认四个包已齐全，桌面版尚未发布且没有正在进行的构建。旧标签沿用当时的工作流，例如 `v0.0.6` 的安装包就通过手动流程补发。即使 `main` 已前进，也可在 PowerShell 指定最新稳定标签。

```powershell
$tag = Read-Host "获准发布桌面端的最新标签 (vX.Y.0)"
gh workflow run desktop-release.yml --repo boyanilu/AIM-Knowledge-Base --ref "$tag" -f "publish_tag=$tag"
```

## 本地构建与排查

在 Windows x64 主机上完成[开发环境准备](#本地开发)后，运行以下命令生成安装器。PyInstaller 打包的 API 含平台相关的原生库。

```powershell
cd apps/desktop
npm run dist:win
```

构建依次编译 Electron、构建 Next.js standalone、冻结 Python API、组装资源和生成安装器。产物位于 `apps/desktop/release/`。仅需应用目录时，运行 `npm run package:dir`。

本地构建默认不连接更新渠道。要验证正式版所用的更新配置，可在 `apps/desktop` 目录运行以下命令，生成并检查安装器、blockmap 和 `latest.yml`。检查命令不会上传任何文件。

```powershell
$env:SAG_UPDATE_GITHUB_REPOSITORY = "boyanilu/AIM-Knowledge-Base"
$env:CSC_IDENTITY_AUTO_DISCOVERY = "false"
npm run dist:win
npm run test:packaged-web -- release/win-unpacked --public
$version = node -p "require('./package.json').version"
node ../../scripts/desktop-update-feed.mjs --verify "v$version" release
```

## 构建与发布配置

| 变量 | 默认值 | 用途 |
| --- | --- | --- |
| `SAG_DESKTOP_APP_ID` | Windows `io.github.boyanilu.aimkb`，macOS `ai.aimlab.sag` | 应用唯一标识。更新已签名的 macOS 发行版时，显式传入原有的 Bundle ID，避免改变签名身份。 |
| `SAG_DESKTOP_API_PORT` | `8000` | 本地 API 首选端口，运行时自动处理冲突 |
| `SAG_DESKTOP_WEB_PORT` | `32100` | 本地 Web 首选端口；被占用时向后寻找可用端口 |
| `SAG_UPDATE_GITHUB_REPOSITORY` | 未设置 | GitHub 更新源，格式 `owner/repository`。正式流水线传入 `boyanilu/AIM-Knowledge-Base` |
| `SAG_UPDATE_BASE_URL` | 未设置 | 备用通用更新源根地址；不能与 GitHub 更新源同时设置 |
| `SAG_DESKTOP_PYTHON` | `apps/api/.venv` 中的 Python | 构建 sidecar 使用的解释器 |
| `SAG_PYTHON_DIST_DIR` | API 默认冻结产物目录 | 复用 CI 中已构建的 sidecar |

GitHub 的 Windows 安装包从[默认版配置](../../editions/default/profile.json)读取「AIM 知识库」和欢迎语，登录页和侧栏使用[默认版图标](../../editions/default/icon.png)。安装向导、快捷方式、启动页和工作区连接窗口显示相同的名称。公共包不含甲方徽标，保留远程工作区、原有本机知识库和公共更新通道。

发布公共包时不要指定版本 ID。Windows 仍使用 `io.github.boyanilu.aimkb`、`AIM Knowledge Base.exe` 和原有的 `AIM Knowledge Base` 用户目录。显式选择 `default` 会生成独立安装包，使用单独的数据目录并关闭公共更新。两者外观相同，升级时请核对安装包文件名。

各版的系统任务栏、应用和安装器统一使用[蓝色 AIM 图标](assets/aim.png)。指定版本的桌面和网页读取所选配置，快捷方式在知识库名后附加版本 ID，例如「火箭结构设计知识库 (a)」。普通独立 Web 部署保留原有显示名称。智能体名称由 [DSH 品牌插件](../../integrations/dsh-brand/README.md)单独设置。

本机窗口通过受限的 preload 获取实际 API 地址。已有服务占用首选 API 端口时，主进程将空闲端口同时传给窗口、API 和 DSH。远程工作区继续使用各自的服务器和独立会话。

## 运行与数据目录

正式客户端只监听 loopback：

- Web 首次启动从 `localhost:32100` 开始选取端口，之后保留同一浏览器来源。
- API/MCP 首选 `127.0.0.1:8000`。

### Windows 安装位置与数据保留

安装向导允许当前用户选择可写的独立目录。默认位置通常为 `%LOCALAPPDATA%\Programs\AIM Knowledge Base`。以选择 `D:\AIM Knowledge Base` 为例，首次安装会创建以下目录。

| 子目录 | 内容 | 升级和卸载 |
| --- | --- | --- |
| `app\` | 程序、内置 Web 和 API | 升级时替换，卸载时删除 |
| `data\` | `sag.db`、`engine\` 索引、`uploads\` 原始文件和存储升级备份 | 保留 |
| `config\` | 本机后端配置 `.env` | 保留 |
| `logs\` | 桌面端与本机服务日志 | 保留，运行时按大小轮换 |

按 `Ctrl+Shift+W`，在本机工作区查看实际路径，点击“打开数据目录”即可在资源管理器中访问。远程连接的数据由相应服务器管理。

- 自动升级沿用当前安装位置。卸载后重新安装时，选回原目录即可继续使用保留的知识库。另选目录时，原目录仍会保留，安装器不会复制、合并或移动知识库。
- 请勿将个人文件放入 `app\`。安装器遇到其他程序占用的 `app\` 会停止。旧版一键安装的程序目录如果包含数据或配置，安装器会在调用旧卸载器前停止。
- 旧版 AIM 已在 `%APPDATA%\AIM Knowledge Base\.data\` 存有知识库、所选目录还没有知识库时，继续从原位置读写，沿用旧版配置和日志目录。所选目录中已有知识库时优先使用它。不会自动导入 SAG、开发环境或远程服务器的数据。
- 运行密钥、登录状态、工作区连接和本机端口授权仍由 Windows 用户配置 `%APPDATA%\AIM Knowledge Base\` 管理。需要完整备份时，请退出应用并一并备份实际数据目录、配置和用户配置，妥善保管其中的凭据。

从 0.0.6 原地升级到 0.0.7 时，保留原有目录名即可。桌面端会将上传目录的绝对路径传给本机 API。旧文档、历史对话图片和快照仍从原位置读取，新文档和快照使用较短的 Base32 目录名。[两种目录可以共存](../../docs/document-storage.md#原地升级)，无需搬动文件或重建索引。

macOS 继续使用 `~/Library/Application Support/SAG/`。直接运行 Windows 的 `win-unpacked` 仍使用用户配置目录，以免重新打包覆盖数据。

### Windows 首次配置

- 仅在没有 `.env` 且未发现已有知识库时创建初始配置。默认上传上限为 256 MB，MinerU 轮询超时为 7200 秒。已有数据或外部向量配置会保留原有向量空间。
- 未设置任何 `SAG_EMBEDDING_*` 环境变量时，新工作区默认选用百炼 `qwen3-vl-embedding`（2560 维），写入 `SAG_EMBEDDING_MAX_TOKENS=8192`。在快速设置中单独填写向量密钥，也可选择纯文本预设。客户端不附带密钥。
- 在 **设置 → 模型 → 向量模型** 查看实际生效的 **向量输入 Token 上限**。升级保留原配置。若本地索引维度不匹配，只有系统确认索引为空时才会提供 **重新初始化空索引**。已有入库文档时，切换模型或维度需要[重建全部向量](../../docs/chatbot-connections.md#rebuilding-vectors)。
- 使用[本机 MinerU](../../docs/mineru-setup.md) 时，在 `Ctrl+Shift+W` 的工作区窗口授权一个可信端口，再在文档解析设置填写同一地址。仅允许 `http://127.0.0.1:<端口>`，随时可以撤销。
- DSH 插件优先读取显式指定的连接文件。Windows 安装版将连接文件写入 `%APPDATA%\AIM-KB\connection.json`，与安装位置无关。

### 本地服务生命周期

桌面主进程管理一组 Web/API 服务，启动、停止和重试互斥。启动中退出会取消健康探测并等待清理；任一服务异常退出时，先清理同组服务，再显示“退出 / 重试”。重试沿用已保存的 Web 端口，保留同一浏览器 origin 下的登录和本地设置；不会自动反复重启服务或替用户重跑任务。

退出或“重启并安装”前，会检查在途请求、排队/执行中的文档任务、OCTX 导入导出及存储重建。有未完成任务或暂时无法确认状态时，默认取消，用户可以明确选择中断。Windows 关闭主窗口也经过此检查；macOS 关闭窗口仍按原行为保留后台运行。开发模式的 Web/API 由开发启动脚本管理。

打包 API 在原监听端口额外挂载私有控制入口，仅接受 loopback 与每次启动随机令牌；普通 Web 部署不挂载该入口，令牌不发送给渲染页面或继承给 worker。退出先请求 Uvicorn 执行现有 lifespan 清理，最多等待 20 秒，再强制结束进程树；Web 最多等待 5 秒。macOS 使用独立 API 进程组清理残留 worker，Windows 使用不继承句柄的 Job Object 将 worker 绑定到 API 生命周期。清理失败时阻止启动替代服务；更新安装器仅在清理完成后启动，安装失败会恢复本地服务。

完整安装包需在 Windows x64 验证启动中退出、带任务退出、崩溃重试、后台进程回收、手动安装更新和用户数据保留。

## 更新约束

桌面版采用整包版本和整包更新：Electron、Next.js、Python API 及其原生依赖使用同一个 `apps/desktop/package.json` 版本发布。不要分别更新 Web 或 Python sidecar，否则无法保证接口和数据迁移兼容。

正式构建的 `app-update.yml` 将更新源指向 `https://github.com/boyanilu/AIM-Knowledge-Base/releases/download/desktop-manual-updates`。该预发布渠道中的 `latest.yml` 包含版本、EXE 绝对下载地址、大小和 SHA-512。安装器、配套的 `.exe.blockmap`、构建生成的 `latest.yml` 和 `SHA256SUMS.txt` 保存在 `vX.Y.Z` 正式版中。

### 发布更新通道

[发布脚本](../../scripts/desktop-update-feed.mjs) 会重新计算安装器的 SHA-512，和构建元数据中的版本、文件名及摘要一起核对。上传前会检查已有正式版的三个 DSH 包和一个 CLI 包，保留原有标题、更新日志和附件。

脚本先上传桌面文件的 `SHA256SUMS.txt`，再上传三个桌面文件。上传中断时，用原构建产物重跑失败的发布任务。只有清单相同时才补传缺失的文件。如果发布后的校验失败，重跑时会核对更新通道的版本、下载地址、文件大小和摘要。全部一致时保留原有 `latest.yml` 和发布时间。遇到未知附件、包不齐全、已有桌面文件缺少清单或清单冲突时，先查明原因，切勿重建标签或覆盖原文件。

上传成功后，脚本创建或更新预发布渠道 `desktop-manual-updates`，仅替换 `latest.yml`。替换前备份旧文件，失败时重试并尝试恢复。渠道始终保持预发布状态，正式版仍为 Latest。

### 更新验收

从上一个实际提供安装包的版本升级，跳过中间的修订版。在隔离的旧库副本上核对数据、配置、查询和历史对话。更新通道应直接指向新的安装包。

在 Windows x64 确认客户端能发现新版本。拒绝下载时不应下载文件，反复点击和定时检查不应覆盖当前下载。下载完成后退出和重新启动应保留原版本，只有点击“重启并安装”才升级。请用实际安装包验收。

备用自托管场景可以设置 `SAG_UPDATE_BASE_URL` 使用 generic provider，但必须自行保证同一稳定 URL 始终提供最新元数据和对应载荷。未配置 provider 的开发/本地产物不会生成更新配置，也不会检查更新。

## 发布前检查

至少完成：

```bash
npm run typecheck
npm run prepare:release
```

Windows 生成安装包后，在 `apps/desktop` 运行以下检查。安装器测试使用随机应用标识和临时目录，在当前账户下安装并卸载不含业务代码的测试程序，验证旧版升级、目录冲突、原地更新、卸载和重装。其余检查启动打包的 API 与 Web 组件，验证实际数据位置、服务发现、登录页资源和正常退出。

```powershell
npm run test:windows-installer
npm run test:windows-backend
npm run test:packaged-web -- release/win-unpacked
```

在干净的目标机器验证：

- 首次安装和首次冷启动；
- Web 登录页与 `/api/v1/system/ready`；
- 文档导入、搜索、对话、探索模式和 MCP；
- 应用退出后两个本地服务均结束；
- 覆盖升级保留用户数据；
- Windows “未知发布者”提示、下载更新和重启安装流程。
