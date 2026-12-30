# AIM 知识库本机启动指南

## 快速启动

在**仓库根目录**打开 PowerShell。首次运行请先[安装依赖](#首次安装依赖)。

### Node 统一启动

以飞机制造工艺版 `b` 为例，在一个终端中任选一条命令。

| 启动内容 | 命令 |
| --- | --- |
| API 和 Web | `node scripts/edition.mjs dev b` |
| API、Web 和 [DSH 智能体](#dsh-插件) | `node scripts/edition.mjs dev b --dsh` |
| API、Web 和[桌面窗口](#桌面窗口) | `node scripts/edition.mjs dev b --desktop` |
| API、Web、桌面窗口和 DSH | `node scripts/edition.mjs dev b --desktop --dsh` |

打开[知识库页面](http://localhost:4007)。使用 DSH 时，另行打开终端打印的登录链接。

### 旧版前后端分开启动

继续使用原有开发库时，在两个终端分别执行以下命令。首次运行请先[准备后端配置](#终端-1-启动-api-后端)。

```powershell
# 终端 1 启动后端
uv --directory apps/api run --no-sync uvicorn sag_api.main:app --reload --host 127.0.0.1 --port 8000
```

```powershell
# 终端 2 启动前端
npm --prefix apps/web run dev
```

打开 [http://localhost:3000](http://localhost:3000)。在对应终端按 `Ctrl+C` 停止服务。

## 选择启动方式

| 启动方式 | 适用场景 | 默认数据目录 |
| --- | --- | --- |
| [方式一 用 Node 统一启动](#方式一-用-node-统一启动) | 一个终端同时启动 API 和 Web，可选火箭版、飞机制造工艺版或通用版，也可加开桌面窗口和 DSH 智能体 | `.data/editions/<id>/` |
| [方式二 旧版前后端分开启动](#方式二-旧版前后端分开启动) | 继续使用原有开发库，或单独调试后端、前端。两者都要运行时用两个终端 | `apps/api/.data/` |

**如果要打开原有开发库，请选方式二。** 方式一的 `dev default` 使用独立的通用版库。两种方式不会自动迁移或同步数据。Git 不包含本机知识库，全新检出默认从空库开始。

## 首次安装依赖

两种方式都需要 Python 3.12、uv、Node.js 24 和 npm。建议使用 Node.js 24.22.3，兼容下方的 DSH 插件。用 `node --version` 检查版本。使用 NVM 且已安装该版本时，可用 `nvm use 24.22.3` 切换。

```powershell
uv --directory apps/api sync --frozen --extra dev --python 3.12
npm --prefix apps/web ci
```

`--directory` 和 `--prefix` 分别指定后端和前端的项目目录。`--frozen` 按现有锁文件安装，`--extra dev` 加装开发依赖，`--python 3.12` 指定 Python 版本。`npm ci` 按前端锁文件重新安装依赖。依赖已就绪时可跳过这一步。

## 方式一 用 Node 统一启动

每个版本只需一个终端。**从下表选一条命令**，等终端打印 Web 地址后打开对应页面。启动器先启动 API，健康检查通过后再启动 Web。只用浏览器访问知识库时，无需添加选项。

| 版本 | 启动命令 | Web | API 端口 | DSH 端口（加 `--dsh` 时） |
| --- | --- | --- | --- | --- |
| 火箭结构设计知识库 | `node scripts/edition.mjs dev a` | [localhost:3963](http://localhost:3963) | 8963 | 4963 |
| 飞机制造工艺知识库 | `node scripts/edition.mjs dev b` | [localhost:4007](http://localhost:4007) | 9007 | 5007 |
| AIM 知识库（通用版） | `node scripts/edition.mjs dev default` | [localhost:3348](http://localhost:3348) | 8348 | 4348 |

需要 [Electron 桌面窗口](#桌面窗口)时加 `--desktop`，需要 [DSH 网页智能体](#dsh-插件)时加 `--dsh`。两项可以同时使用。首次使用请先安装对应依赖，详见[命令和选项](#node-启动器命令和选项)。

不同版本可以同时运行，无需切换 Git 分支。按 `Ctrl+C` 停止当前版本。Web 支持热更新，改动后端代码或更改启动选项时需先停止该版，再重新启动。

`a`、`b` 和 `default` 是版本 ID，分别对应 `.data/editions/` 下的同名目录。各版分别登录和配置模型。首次启动后，可在该版目录下创建 `.env`，例如 `.data/editions/b/.env`，重启后生效。已有库要保持嵌入模型和维度一致。

只有 `b` 启用 [PCD 精确检索](docs/pcd-search.md)。在完整搜索页选择 **PCD 精确检索**，输入完整编号，点击结果行号核对原页。普通搜索仍可检索文档正文。

## 方式二 旧版前后端分开启动

两个终端都从仓库根目录执行。只调试其中一端时，可以单独运行对应命令。需要在网页中登录和检索时，请保持后端运行。

### 终端 1 启动 API 后端

第一行仅在缺少 `apps/api/.env` 时复制示例配置，保留已有配置。

```powershell
if (-not (Test-Path apps/api/.env)) { Copy-Item apps/api/.env.example apps/api/.env }
uv --directory apps/api run --no-sync uvicorn sag_api.main:app --reload --host 127.0.0.1 --port 8000
```

打开[后端就绪检查](http://127.0.0.1:8000/api/v1/system/ready)，`status` 为 `ready` 即可使用。`--no-sync` 复用已安装的依赖，`--reload` 在代码变更后自动重启，`--host 127.0.0.1` 仅监听本机，`--port 8000` 指定 API 端口。

### 终端 2 启动 Web 前端

```powershell
npm --prefix apps/web run dev
```

打开 [http://localhost:3000](http://localhost:3000)。前端默认连接本机 `8000` 端口。若后端改用 `--port 18000`，在 `apps/web/.env.local` 中设置 `NEXT_PUBLIC_API_BASE=http://127.0.0.1:18000`，然后重启前端。

如果只允许本机访问前端，或想更换前端端口，可用 `npm --prefix apps/web run dev -- --hostname 127.0.0.1 --port 3200`。`--` 把后面的参数传给 Next.js，`--hostname` 指定监听地址，`--port` 指定 Web 端口。

在各自终端按 `Ctrl+C` 可单独停止服务。其他端口配置、启动 MinerU 和查看日志的步骤见[本地启动命令速查](docs/startup.md)。

## Node 启动器命令和选项

方式一的命令格式为 `node scripts/edition.mjs <子命令> <版本 ID> [选项]`。以 `node scripts/edition.mjs dev b --dsh` 为例，`dev` 启动开发服务，`b` 选择飞机制造工艺版，`--dsh` 额外启动 DeepSeek Harness（DSH）网页智能体。首次使用先完成下方的 [DSH 插件准备](#dsh-插件)。

| 子命令 | 用途 |
| --- | --- |
| `dev` | 启动所选版本的 API 和 Web，可加 `--desktop`、`--dsh` 或同时加两项。 |
| `env` | 只打印该版的连接地址和配置路径，不创建数据目录或启动服务。例如 `node scripts/edition.mjs env b`。 |
| `build` | 只构建产物。默认构建 Web，`--desktop` 构建桌面包，`--dsh` 构建该版的 DSH 品牌插件。 |
| `aimkb` | 用个人身份执行命令，如登录、列出信源。 |
| `dsh-kg` | 用该版 API 导出的连接文件执行知识插件命令，如检查连接。 |

| 选项 | 作用和示例 |
| --- | --- |
| `--desktop` | `dev` 时加开 [Electron 桌面窗口](#桌面窗口)，与浏览器共用本版 API 和知识库。`build` 时打包桌面应用。 |
| `--dsh` | `dev` 时为本版安装或更新品牌插件和知识插件，启动独立的 DSH 网页，登录链接由终端打印。`build` 时只打包品牌插件。 |
| `--api-port 18000` | 将后端 API 端口改为 `18000`，启动器会同步设置前端的 API 地址。 |
| `--web-port 3101` | 将知识库 Web 地址改为 `http://localhost:3101`。 |
| `--dsh-port 4101` | 将 DSH 网页端口改为 `4101`。仅当 `dev` 同时指定 `--dsh` 时可用。 |
| `--data-home "D:\AIM"` | 指定各版本的公共父目录，默认是 `.data/editions/`。启动器自动追加版本 ID，例如 `b` 打开 `D:\AIM\b`。换目录不会搬移已有数据。 |
| `--` | 仅用于 `aimkb` 和 `dsh-kg`。左侧是启动器参数，右侧原样传给对应的[命令行工具](#命令行)。 |

端口被占用或 Windows 提示无法绑定端口（`EACCES`）时，只需改动报错的端口。例如，通用版 API 的 `8348` 端口不可用时，运行 `node scripts/edition.mjs dev default --api-port 18000`，Web 仍使用 `3348`。

也可以同时指定三个不同的空闲端口。下例需要先准备好 DSH 插件。

```powershell
node scripts/edition.mjs dev b --dsh --api-port 18000 --web-port 3101 --dsh-port 4101
```

重启或调用 `env`、`aimkb`、`dsh-kg` 时，沿用相同的 `--api-port`、`--web-port` 和 `--data-home`。这三个子命令不接受 `--desktop`、`--dsh` 或 `--dsh-port`。例如，用上面的端口检查插件连接时，运行 `node scripts/edition.mjs dsh-kg b --api-port 18000 --web-port 3101 -- doctor`。

## 桌面窗口

首次使用先安装和编译 Electron 桌面端，再启动所选版本。以下以 `b` 为例，换成 `a` 或 `default` 即可启动其他版本。

```powershell
npm --prefix apps/desktop ci
npm --prefix apps/desktop run build
node scripts/edition.mjs dev b --desktop
```

各版任务栏图标统一为蓝色 AIM，窗口内左上角显示对应的公司图标和知识库名。若安装版升级后任务栏固定项仍显示旧图标，可以取消固定，再从新版快捷方式重新固定。

在 Windows 本地构建独立安装包时，`--extra desktop` 会加装桌面打包依赖。

```powershell
uv --directory apps/api sync --frozen --extra desktop --extra dev --python 3.12
node scripts/edition.mjs build b --desktop
```

逐版构建，产物在 `apps/desktop/release/<id>/`。安装版有独立的应用身份与数据目录，安装包不携带开发库或模型密钥。详见[桌面构建说明](apps/desktop/README.md)。

## DSH 插件

准备兼容的独立 DSH 命令行工具（已验证 `0.3.0-rc.5`）、pnpm 11.7.0 和 tar。首次使用或更新知识插件时，在仓库根目录执行以下两行。`--dir` 指定插件目录，`--frozen-lockfile` 要求按现有锁文件安装依赖，`run pack` 编译并打包知识插件。

```powershell
pnpm --dir integrations/dsh-kg install --frozen-lockfile
pnpm --dir integrations/dsh-kg run pack
```

完成准备后，按需要选择一条命令。

| 要启动的服务 | 命令 |
| --- | --- |
| API、Web 和 DSH | `node scripts/edition.mjs dev b --dsh` |
| API、Web、桌面窗口和 DSH | `node scripts/edition.mjs dev b --desktop --dsh` |

1. 在知识库 Web 完成本版首次登录。`b` 的默认地址是 [localhost:4007](http://localhost:4007)。
2. 手动打开终端打印的 **DSH 本机登录链接**。只输入 DSH 端口地址可能返回 `401`。完整链接包含临时凭据，请勿转发。

`a`、`b` 和 `default` 的智能体分别为火箭设计智能体、钻铆工艺智能体和 AIDesigner。

各版 DSH 的配置、聊天和插件保存在该版数据目录下的 `dsh/`。启动器会清除从终端继承的常见模型凭据，可在该版 DSH 中单独设置。若只需[构建品牌插件](integrations/dsh-brand/README.md)，运行 `node scripts/edition.mjs build b --dsh`。

## 命令行

保持所选版本的 API 和 Web 运行，在另一个终端执行。以下以 `b` 为例。

**个人 CLI** 首次使用或升级时，先安装并构建。`--ignore-scripts` 会跳过安装阶段的脚本。

```powershell
npm --prefix integrations/aimkb-cli ci --ignore-scripts
npm --prefix integrations/aimkb-cli run build
```

个人 CLI 需单独登录。本地模式下按提示输入该版 Web 中已有的用户名，密码模式下在浏览器中授权。登录后用 `source list` 列出当前账号可见的信源。

```powershell
node scripts/edition.mjs aimkb b -- auth login
node scripts/edition.mjs aimkb b -- source list
```

**DSH 知识插件** 使用本版 API 自动导出的连接文件。完成[知识插件打包](#dsh-插件)和知识库 Web 首次登录后，可直接检查连接，无需启动 DSH 网页。

```powershell
node scripts/edition.mjs dsh-kg b -- doctor
```

查询 PCD 时，将 `--source` 或 `--source-id` 后的 `SOURCE_ID` 替换为可见信源 ID，将 `PCD_NUMBER` 替换为完整编号。个人 CLI 直接接收编号，知识插件用 `--identifier` 指定编号。

```powershell
node scripts/edition.mjs aimkb b -- pcd search PCD_NUMBER --source SOURCE_ID
node scripts/edition.mjs dsh-kg b -- pcd --source-id SOURCE_ID --identifier PCD_NUMBER
```

## 可选的本机推理

已配置模型接口时无需额外操作。若希望开发启动器同时运行本机 Ollama，可在本版数据目录的 `.env` 中设置 `AIM_OLLAMA_LLM_DIR` 或 `AIM_OLLAMA_EMBEDDING_DIR`，值为已安装相应模型、包含 `manifests/` 的绝对路径。对应的 `SAG_LLM_BASE_URL` 和 `SAG_EMBEDDING_BASE_URL` 应使用不同的本机回环端口，例如 `http://127.0.0.1:16540/v1` 和 `http://127.0.0.1:16539/v1`。

需要能从终端执行 `ollama`。启动器只启动本地服务，不下载模型。已有服务在运行时，请直接配置接口地址并留空相应的 `AIM_OLLAMA_*_DIR`。若 Ollama 编译抽取规则时报重复次数过多，将 `SAG_OLLAMA_BASE_URL` 设为与本机 Ollama 生成接口相同的完整地址，并使用 `SAG_LLM_STRUCTURED_OUTPUT_MODE=json_schema`。这仅调整发给该地址的长度约束，入库前仍按原规则校验。首次加载模型可能较慢。PCD 结构化检索本身不调用模型。

## 数据位置与恢复

- 用 `node scripts/edition.mjs env b` 核对本版地址和路径。使用默认端口时，还可查看 [A 健康状态](http://127.0.0.1:8963/api/v1/system/health)、[B 健康状态](http://127.0.0.1:9007/api/v1/system/health) 或[通用版健康状态](http://127.0.0.1:8348/api/v1/system/health)，核对 `edition` 和 `features`。
- 请勿把不同版本嵌套存放。同一个工作树一次只构建一版。意外断电后若提示仍在构建，查看 `output/editions/.build.lock` 中的进程号，确认构建进程和子进程都已结束，再移除该文件重试。
- 首次接管旧库前，停止写入并备份业务库、引擎、向量、原件、快照和对应配置。旧库可能有相对路径、绝对路径和活动引擎指针。只在副本中迁移并校验，切勿手工修改 `.edition` 或只移动 `sag.db`。详见[版本管理与恢复](docs/edition-implementation-plan.md)。
