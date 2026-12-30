# dsh-kg

dsh-kg 是 [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness) 的 KG 知识库插件，让 dsh 检索和阅读知识、上传文件、写入笔记并管理文档。

插件与 [AIM Knowledge Base](../../README-CN.md) 独立编号。构建安装包时使用[插件清单](packages/dsh-kg/package.json)中的版本号。

## 安装和连接

插件 `0.0.6` 已在 DeepSeek Harness `0.4.0-rc.2` 上验证。默认连接已运行的 KG，无需 Python。高级 embedded 模式使用 `aimlab-sag==0.1.1`。

已安装 `@aimlab/dsh-kg` 的用户可在原 profile 直接执行下方的 `add` 命令，保留原有 `DSH_HOME` 和已保存的连接。只有仍在使用旧包名 `@aim-lab/dsh-kg` 的 Web 用户需要先执行 `dsh plugin --profile web remove @aim-lab/dsh-kg`，并同步更新自定义补丁中的包名。使用 embedded 模式时，请先[更新 Python 侧车](packages/dsh-kg/docs/embedded.md)，再重启 DSH。插件支持 `>=0.3.0-rc.1 <1.0.0-0`（含预发布版）。

先启动 KG，准备 Node.js 24.22.3 和 pnpm 11.7.0。如果尚未安装 dsh，可以运行 `npm install --global @deepseek-ai/dsh@0.4.0-rc.2`。

从 [GitHub Releases](https://github.com/boyanilu/AIM-Knowledge-Base/releases) 下载 `aimlab-dsh-kg-*.tgz`，在下载目录执行以下命令。请按实际文件名调整版本号。

```sh
dsh plugin --profile web add ./aimlab-dsh-kg-0.0.6.tgz
dsh plugin --profile web exec dsh-kg doctor
dsh --profile web
```

在 DSH 桌面版或 Web 中打开 **插件 → 已安装插件 → AIM 知识库 → 知识库连接**。本机可以选 **自动发现**，也可以填写后端地址（如 `http://127.0.0.1`）和端口（如 `18000`）。首次连接远程后端时，从 AIM **设置 → 集成 → Agent 插件 → 下载配置** 获取 `agent-connection.json`，再选 **导入配置**。文件含访问令牌，请勿上传到聊天。

**测试连接** 只检查目标后端。**保存** 会重新验证 REST 和 MCP，通过后在当前 profile 生效，无需重启。此时可直接提问，例如“在 KG 里查找上传限制，并引用原文”。[连接说明](docs/usage.zh.md#保存连接)介绍了远程改端口和凭据的处理。

无图形界面时，可用命令行保存连接。

```sh
dsh plugin --profile web exec dsh-kg setup
dsh plugin --profile web exec dsh-kg setup ./agent-connection.json
dsh plugin --profile web exec dsh-kg setup --url http://127.0.0.1:8000
```

使用导出文件时，请在文件所在目录执行命令，或将 `./agent-connection.json` 替换为实际路径。

## 在 AIM 仓库中按版本运行

安装完本仓库的依赖并打包后，从**仓库根目录**运行 `node scripts/edition.mjs dev b --dsh`。首次使用先在知识库页面登录，再在另一个终端运行 `node scripts/edition.mjs dsh-kg b -- doctor`。将 `b` 换成 `a` 即可检查另一个版本。启动器为每个版本提供各自的本地连接和 DSH 目录，版本模式禁用 `setup` 和 embedded 引擎。

每次连接都会核对版本、功能清单和本次启动的实例 ID。若更换数据目录或重启后出现连接错误，请确认对应版本的 API 已就绪，使用相同的 `--data-home` 重新启动 DSH，避免沿用旧的 `connection.json`。

启用 PCD 的版本增加只读工具 `kg_search_pcd`。先用 `kg_list_sources` 取得信源 ID。按编号查询时明确指定信源，保留前导零。以下示例中的编号和 ID 需换成本库实际值。

```sh
node scripts/edition.mjs dsh-kg b -- pcd --source-id SOURCE_ID --identifier PCD-T1-FX5-RI-07-001-B
node scripts/edition.mjs dsh-kg b -- pcd --source-id SOURCE_ID --device R-020-L01 --layer-count 2 --entry-mm 1.8 --exit-mm 1.6
node scripts/edition.mjs dsh-kg b -- pcd --source-id SOURCE_ID --device R-020-L01 --group-by row
node scripts/edition.mjs dsh-kg b -- pcd --source-id SOURCE_ID --device R-020-L01 --group-by total_mm
```

多次传入 `--source-id` 可限定多个信源。全部条件须匹配同一工况行，默认每页 10 份文件，每份列出匹配的 `row_numbers`。明确查工况明细时用 `--group-by row`，查单项参数时按字段去重，例如 `--group-by total_mm`。翻页时保留条件和分组，使用 `next_offset` 作为 `--offset`。返回字段见 [PCD 精确检索](../../docs/pcd-search.md)。请区分模拟资料、原件和待复核行。查 CPS 条款时在指定标准信源中用 `kg_search` 和 `kg_read` 核对正文。

在支持 PCD 工况预览的本地 AIM 中，DSH 对话里的 `kg_search_pcd` 为每项提供当前会话的 `citation_href`。文件链接指向首个匹配行，工况链接指向该行，参数链接指向一个实际出处。有坐标时会标出该行。若文档已重新发布或信源不可见，请重新查询。独立 CLI 输出保留文号、页码和行号，不生成会话链接。

## 安装问答 skill

`skills/kg-knowledge-qa/` 是配套的问答 skill，约定检索范围、证据取舍、引用编号和图片处理方式，减少会话中的试探性检索。dsh 会扫描项目根目录的 `.dsh/skills/`、`~/.dsh/skills/`（或 `$DSH_HOME/skills/`）以及 `~/.agents/skills/`，每个 skill 使用 `<name>/SKILL.md` 形式。

在仓库根目录安装到当前项目：

```sh
mkdir -p .dsh/skills
cp -r skills/kg-knowledge-qa .dsh/skills/
```

复制到 `~/.dsh/skills/` 可对所有项目生效。新开会话或重启 dsh 后加载；skill 只在 `kg_*` 工具可用时起作用。

插件能力与使用指南：[中文](docs/usage.zh.md) · [English](docs/usage.md)。包安装指南：[中文](packages/dsh-kg/README.zh.md) · [English](packages/dsh-kg/README.md) · [embedded 模式](packages/dsh-kg/docs/embedded.md)。

## 工程结构

- `packages/dsh-kg/src/`：dsh 工具、KG 连接、命令行和 sidecar 协议。
- `python/runtime/`：embedded Python 运行时的唯一编辑源。
- `scripts/`：CLI 打包、运行时同步、安装验收和发布验证。
- `packages/dsh-kg/runtime/`：由 `scripts/sync-runtime.mjs` 从 canonical Python 源生成的 npm 交付副本。
- `examples/`：隔离测试示例。

默认 local 模式通过 KG REST 执行操作，通过 MCP 握手检查检索能力。embedded 模式直接托管 Python 引擎，只提供检索和阅读。

## 开发与源码安装

开发或调试插件修改时，在本目录构建并安装本地包。

```sh
pnpm install --frozen-lockfile
pnpm run pack
dsh plugin --profile web add ./artifacts/aimlab-dsh-kg-0.0.6.tgz
```

随后运行 `dsh plugin --profile web exec dsh-kg doctor`，再启动或重启对应 profile。

## 开发验证

日常开发按改动范围选用下列检查。提交 PR 前按[贡献指南](../../CONTRIBUTING.md#checks)执行。

```sh
pnpm run lint
pnpm run typecheck
pnpm run test
pnpm run test:python
pnpm run test:release
pnpm run check:pack
```

`check:pack` 会自行构建、打包并在干净的 profile 中安装验证，日常验证无需另跑 `pack`。需要在 `artifacts/` 生成独立安装包或检查打包命令本身时，用 `pnpm run pack`。

默认宿主是 PATH 中的 dsh，可用 `DSH_BIN` 指定。检查覆盖 CLI、Web 起停、错误配置拒绝和 Cordis 共享。Python 测试验证已安装的 0.1.1 引擎及 stdio 生命周期。

在完整仓库中，若要同时验证品牌插件和无联网搜索预设，先执行 `npm --prefix ../dsh-brand run pack`，再用 `pnpm run check:pack --with-web-integrations` 代替上面的单插件检查。详见[打包说明](docs/releasing.md#verify-and-pack)。

在完整仓库的 integrations 目录下使用本工程时，可运行真实后端验收。单独存放时用 AIM_API_ROOT 指定 apps/api 的绝对路径。

```sh
uv sync --project ../../apps/api --frozen --extra dev
pnpm run build
node scripts/run-live-kg.mjs
```

脚本使用临时目录和动态本机端口，启动真实 KG API 与锁定的 AIM Knowledge Engine，逐项调用 12 个工具，检查上传处理、检索阅读、图片缺失响应、删除审批及 API 重启后的连接恢复。外部模型由本机固定响应代替。脚本结束时停止所创建的服务，并输出验证结果所在的目录。
