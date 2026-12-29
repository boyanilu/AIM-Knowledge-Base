# 在本机启动火箭版和飞机制造工艺版

在**主项目根目录**打开终端。已经安装依赖并准备好数据时，任选一行。两版可以在两个终端同时启动。

```powershell
node scripts/edition.mjs dev a
node scripts/edition.mjs dev b
```

| 入口 | Web 和桌面 | DSH 智能体 | API | 独立数据目录 |
| --- | --- | --- | --- | --- |
| `a` | [火箭结构设计知识库](http://localhost:3963) | 火箭设计智能体 | 8963 | `.data/editions/a/` |
| `b` | [飞机制造工艺知识库](http://localhost:4007) | 钻铆工艺智能体 | 9007 | `.data/editions/b/` |
| `default` | [通用版](http://localhost:3348) | AIDesigner | 8348 | `.data/editions/default/` |

通用版使用蓝色 AIM 图标。运行 `node scripts/edition.mjs dev default` 即可启动，它有自己的数据目录。

等终端输出 Web 地址后打开对应页面。按 `Ctrl+C` 停止这一版。换版无需切 Git 分支、复制数据库或改共享环境变量。只更新后端代码时重启对应进程，Web 开发服务支持热更新。

**只有 B 开启 PCD。** 在完整搜索页选择 **PCD 精确检索**，输入完整编号。点击结果中的行号核对原页。普通搜索仍可检索文档正文。参见[建库、版本和工况匹配规则](docs/pcd-search.md)。

## 第一次安装

使用 Python 3.12、uv、Node.js 24.22.3 和 npm。用 `node --version` 检查当前版本。使用 NVM 且尚未选择版本时，可在已安装对应版本后运行 `nvm use 24.22.3`。在新检出的工作树中运行以下命令。

```powershell
uv --directory apps/api sync --frozen --extra dev --python 3.12
npm --prefix apps/web ci
```

Git 只包含代码、公开品牌和功能配置。**全新检出会创建空库。** 已经重建好的本机资料在对应主项目的数据目录中。先确认当前目录，再判断是否缺少数据。各版分别登录和设置模型，文件配置可在首次启动后写入该版数据目录下的 `.env` 并重启。已有库要保持嵌入模型和维度一致。

## 桌面窗口

各版的任务栏图标统一为蓝色 AIM，窗口内左上角显示对应的公司图标和知识库名。若安装版升级后任务栏固定项仍显示旧图标，可以取消固定，再从新版快捷方式重新固定。

首次使用前安装桌面依赖。开发窗口与同版 Web 使用同一份知识库和后端，在该版停止后运行以下命令。

```powershell
npm --prefix apps/desktop ci
npm --prefix apps/desktop run build
node scripts/edition.mjs dev a --desktop
node scripts/edition.mjs dev b --desktop
```

在 Windows 本地构建独立安装包前运行 `uv --directory apps/api sync --frozen --extra desktop --extra dev --python 3.12`，再运行 `node scripts/edition.mjs build b --desktop`。A 使用 `a`。逐版构建，产物在 `apps/desktop/release/<id>/`。安装版有独立的应用身份与数据目录，安装包不携带开发库或模型密钥。详见[桌面构建说明](apps/desktop/README.md)。

## DSH 插件

安装兼容的独立 DSH（实测 0.3.0-rc.5）和 pnpm 11.7.0 后，首次使用或更新知识插件时运行前两行。

```powershell
pnpm --dir integrations/dsh-kg install --frozen-lockfile
pnpm --dir integrations/dsh-kg run pack
node scripts/edition.mjs dev b --dsh
```

在知识库 Web 中完成本版首次登录，使用 DSH 终端打印的本机登录链接。链接包含临时凭据，请勿转发。DSH 的配置、聊天和插件放在该版的 `dsh/`。模型凭据可在该版 DSH 中单独设置，启动器会清除从其他终端继承的常见模型凭据。也可以组合使用 `--desktop --dsh`。单独构建品牌插件用 `node scripts/edition.mjs build b --dsh`。

## 命令行

保持所选版本运行，在另一个终端执行。前两行仅在首次使用或升级 CLI 时需要。

```powershell
npm --prefix integrations/aimkb-cli ci --ignore-scripts
npm --prefix integrations/aimkb-cli run build
node scripts/edition.mjs aimkb b -- auth login
node scripts/edition.mjs aimkb b -- source list
node scripts/edition.mjs dsh-kg b -- doctor
```

个人 CLI 需要单独登录，DSH 使用本版自动导出的连接文件。查询时将 `SOURCE_ID` 替换为可见信源 ID，将 `PCD_NUMBER` 替换为完整编号。

```powershell
node scripts/edition.mjs aimkb b -- pcd search PCD_NUMBER --source SOURCE_ID
node scripts/edition.mjs dsh-kg b -- pcd --source-id SOURCE_ID --identifier PCD_NUMBER
```

## 可选的本机推理

已配置模型接口时无需额外操作。若希望开发启动器同时运行本机 Ollama，可在本版数据目录的 `.env` 中设置 `AIM_OLLAMA_LLM_DIR` 或 `AIM_OLLAMA_EMBEDDING_DIR`，值为已安装相应模型、包含 `manifests/` 的绝对路径。对应的 `SAG_LLM_BASE_URL` 和 `SAG_EMBEDDING_BASE_URL` 应使用不同的本机回环端口，例如 `http://127.0.0.1:16540/v1` 和 `http://127.0.0.1:16539/v1`。

需要能从终端执行 `ollama`。启动器只启动本地服务，不下载模型。已有服务在运行时，请直接配置接口地址并留空相应的 `AIM_OLLAMA_*_DIR`。若 Ollama 编译抽取规则时报重复次数过多，将 `SAG_OLLAMA_BASE_URL` 设为与本机 Ollama 生成接口相同的完整地址，并使用 `SAG_LLM_STRUCTURED_OUTPUT_MODE=json_schema`。这仅调整发给该地址的长度约束，入库前仍按原规则校验。首次加载模型可能较慢。PCD 结构化检索本身不调用模型。

## 端口冲突、数据位置与恢复

- `node scripts/edition.mjs env b` 只显示连接地址和路径。查看 [A 健康状态](http://127.0.0.1:8963/api/v1/system/health) 或 [B 健康状态](http://127.0.0.1:9007/api/v1/system/health)，核对 `edition` 和 `features`。
- 在版本 ID 后追加 `--api-port 8101 --web-port 3101` 可指定端口。使用 DSH 时还可追加 `--dsh-port 4101`。调用 CLI 时沿用同一组 Web 和 API 端口。
- `--data-home` 指定各版本的公共父目录，启动器自动追加版本 ID。已有库请保持原目录，切换目录只会打开该目录中的库。请勿把不同版本嵌套存放。
- 同一个工作树一次只构建一版。意外断电后若提示仍在构建，查看 `output/editions/.build.lock` 中的进程号，确认构建进程和子进程都已结束，再移除该文件重试。
- 首次接管旧库前，停止写入并备份业务库、引擎、向量、原件、快照和对应配置。旧库可能有相对路径、绝对路径和活动引擎指针。只在副本中迁移并校验，切勿手工修改 `.edition` 或只移动 `sag.db`。详见[版本管理与恢复](docs/edition-implementation-plan.md)。
- 原有未指定版本的[开发入口](docs/startup.md)继续使用 `apps/api/.data/`。它与新实例独立，后续写入不会互相同步。
