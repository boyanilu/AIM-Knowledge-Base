# dsh-kg

dsh-kg 是 [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness) 的 KG 知识库插件，让 dsh 检索和阅读知识、上传文件、写入笔记并管理文档。

本地 KG 版本基于 [AIM Knowledge Base 官方源码](https://github.com/boyanilu/AIM-Knowledge-Base/tree/d538cfe8b05f22362c4eaf7e7370d63b8aff3053)。

## 安装和连接

本源码版本为 `0.2.0`，适配 DeepSeek Harness `0.2.0-rc.2`。默认连接已运行的 KG，不需要 Python；高级 embedded 模式使用 `zleap-sag==0.15.0`。

先启动 KG，准备 Node.js 24、pnpm 11.7.0 和 dsh 0.2.0-rc.2。如果尚未安装 dsh，可以运行 `npm install --global @deepseek-ai/dsh@0.2.0-rc.2`。

在安装包所在目录执行以下命令。

```sh
dsh plugin --profile web add ./zleap-ai-dsh-kg-0.2.0.tgz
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
dsh plugin --profile web add ./artifacts/zleap-ai-dsh-kg-0.2.0.tgz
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

`check:pack` 使用 `DSH_BIN` 指定的宿主（默认 PATH 中的 dsh），验证干净 profile 的真实 tarball 安装、CLI、Web 起停、错误配置拒绝和 Cordis 共享。Python 测试验证 installed 0.15.0 引擎及 stdio 生命周期；模型服务使用隔离的确定性响应，不能代表外部模型质量。

在完整仓库的 integrations 目录下使用本工程时，可运行真实后端验收。单独存放时用 AIM_API_ROOT 指定 apps/api 的绝对路径。

```sh
uv sync --project ../../apps/api --frozen --extra dev
pnpm run build
node scripts/run-live-kg.mjs
```

脚本使用临时目录和动态本机端口，启动真实 KG API 与已发布的 0.15.0 引擎，验证全部 11 个插件工具、上传处理、检索阅读及 API 重启后的连接恢复，结束时停止所创建的服务。它输出证据目录；外部模型由本机确定性响应代替。
