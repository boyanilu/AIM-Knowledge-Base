# dsh-kg

dsh-kg 是 [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness) 的 KG 知识库插件，让 dsh 检索和阅读知识、上传文件、写入笔记并管理文档。

插件与 [AIM Knowledge Base](../../README-CN.md) 独立编号。构建安装包时使用[插件清单](packages/dsh-kg/package.json)中的版本号。

## 安装和连接

插件 `0.0.5` 已在 DeepSeek Harness `0.3.0-rc.4` 上验证。默认连接已运行的 KG，无需 Python。高级 embedded 模式使用 `zleap-sag==0.15.0`。

从旧版插件升级时，在原 profile 中用下面的 `add` 命令覆盖安装一次。此后，DSH 在 `>=0.3.0-rc.1 <1.0.0-0` 范围内升级（含预发布版）时，无需同步升级插件。

先启动 KG，准备 Node.js 24.22.3 和 pnpm 11.7.0。如果尚未安装 dsh，可以运行 `npm install --global @deepseek-ai/dsh@0.3.0-rc.4`。

从 [GitHub Releases](https://github.com/boyanilu/AIM-Knowledge-Base/releases) 下载 `aim-lab-dsh-kg-*.tgz`，在下载目录执行以下命令。请按实际文件名调整版本号。

```sh
dsh plugin --profile web add ./aim-lab-dsh-kg-0.0.5.tgz
dsh plugin --profile web exec dsh-kg doctor
dsh --profile web
```

`doctor` 显示“KG 已连接”后，直接在 dsh 中提出任务，例如“在 KG 里查找上传限制，并引用原文”。如果未发现 KG，可自动发现、使用 KG 导出的连接文件，或指定本机地址：

```sh
dsh plugin --profile web exec dsh-kg setup
dsh plugin --profile web exec dsh-kg setup ./kg-dsh.json
dsh plugin --profile web exec dsh-kg setup --url http://127.0.0.1:8000
```

使用导出文件时，请在文件所在目录执行命令，或将 `./kg-dsh.json` 替换为实际路径。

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
dsh plugin --profile web add ./artifacts/aim-lab-dsh-kg-0.0.5.tgz
```

随后运行 `dsh plugin --profile web exec dsh-kg doctor`，再启动或重启对应 profile。

## 开发验证

```sh
pnpm run lint
pnpm run typecheck
pnpm run test
pnpm run test:python
pnpm run test:release
pnpm run check:pack
```

`check:pack` 使用 `DSH_BIN` 指定的宿主（默认 PATH 中的 dsh），验证干净 profile 的实际安装、CLI、Web 起停、错误配置拒绝和 Cordis 共享。Python 测试验证已安装的 0.15.0 引擎及 stdio 生命周期。

在完整仓库中，先执行 `npm --prefix ../dsh-brand run pack`，再执行 `pnpm run check:pack --with-web-integrations`，可同时验证品牌插件和无联网搜索预设。详见[打包说明](docs/releasing.md)。

在完整仓库的 integrations 目录下使用本工程时，可运行真实后端验收。单独存放时用 AIM_API_ROOT 指定 apps/api 的绝对路径。

```sh
uv sync --project ../../apps/api --frozen --extra dev
pnpm run build
node scripts/run-live-kg.mjs
```

脚本使用临时目录和动态本机端口，启动真实 KG API 与已发布的 0.15.0 引擎，逐项调用 12 个工具，检查上传处理、检索阅读、图片缺失响应、删除审批及 API 重启后的连接恢复。外部模型由本机固定响应代替。脚本结束时停止所创建的服务，并输出验证结果所在的目录。
