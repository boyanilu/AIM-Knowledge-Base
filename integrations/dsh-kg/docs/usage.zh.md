# 使用 dsh-kg

[English](usage.md) · [集成概览](../README.md)

`@zleap-ai/dsh-kg` 让 DeepSeek Harness 检索和阅读 KG 知识库，上传文件、保存文本，并管理知识库与文档。此 KG 版本作为本地安装包分发。

默认 `local` 模式连接已经运行的 KG 应用，通过 KG REST 执行操作，并通过 MCP 检查检索能力。dsh 无需准备 Python 运行时。

## 兼容版本

当前 dsh-kg **0.2.0** 支持 DeepSeek Harness **0.2.0-rc.2**。

准备 Node.js 24 和 pnpm 11.7.0，确保 `dsh` 与 `pnpm` 在 PATH 中。KG 需要包含 **设置 → 集成 → 连接 dsh** 和本地连接器 API。

## 安装并启动

先启动 KG。安装当前支持的 dsh 宿主时，执行以下命令。

```sh
npm install --global @deepseek-ai/dsh@0.2.0-rc.2
```

在安装包所在目录执行以下命令。

```sh
dsh plugin --profile web add ./zleap-ai-dsh-kg-0.2.0.tgz
dsh plugin --profile web exec dsh-kg doctor
dsh --profile web
```

`doctor` 显示 `KG 已连接` 后，即可在 dsh 对话中使用 KG。本机通常会自动连接，无需手工填写密钥。

## 保存连接

如果自动发现没有成功，任选一种方式配置连接。

```sh
# 自动发现已经启动的本机 KG
dsh plugin --profile web exec dsh-kg setup

# 使用 KG“连接 dsh”设置导出的文件
dsh plugin --profile web exec dsh-kg setup ./kg-dsh.json

# 指定 KG 的本机地址
dsh plugin --profile web exec dsh-kg setup --url http://127.0.0.1:8000
```

使用导出文件时，请在文件所在目录执行命令，或将 `./kg-dsh.json` 替换为实际路径。配置后运行 `dsh plugin --profile web exec dsh-kg doctor`，再启动或重启 dsh。

所有步骤使用同一 profile 和相同的 `DSH_HOME`。自定义 profile 请一致替换所有命令中的 `web`。

## local 模式工具

插件注册以下 12 个工具。知识库与文档操作调用接口前，都会检查当前 KG 声明的对应能力。

| 工具 | 用途 |
| --- | --- |
| `kg_status` | 检查 KG 连接并报告可用能力。 |
| `kg_list_sources` | 列出知识库及其稳定 ID。 |
| `kg_create_source` | 创建可接收文件或文本的知识库。 |
| `kg_search` | 检索知识库，返回证据引用、图片命中和结果截断提示。 |
| `kg_read` | 使用检索返回的 `evidence_ref` 分页阅读证据命中的原文片段。 |
| `kg_read_image` | 使用已保存的 Connector Token 下载定位到的 KG 图片，并以 DSH 图片附件展示。 |
| `kg_list_documents` | 列出知识库中的文档和处理状态。 |
| `kg_get_document` | 查看单个文档及其当前处理状态。 |
| `kg_reprocess_document` | 提交文档重新处理任务并返回已接受的任务状态。 |
| `kg_delete_document` | 经 dsh 用户确认后删除文档。 |
| `kg_upload_file` | 上传一个 KG 允许的本机文件并返回处理状态。 |
| `kg_ingest_text` | 将文本保存为文档并返回处理状态。 |

文件上传、文本写入和重新处理均为异步操作。通过文档查看工具检查进度，状态变为 `ready` 后再检索。KG 声明允许的文件类型，文件大小需同时满足 KG 和插件的限制。

上传文件、写入文本或管理文档时，若存在多个知识库且未配置默认项，请明确指定目标知识库。先使用 `kg_search`，再将返回的 `evidence_ref` 原样交给 `kg_read`，后续分页使用返回的下一页偏移量。

当 KG 匹配到的证据多于 `kg_search` 返回的数量时，结果会标记 `hasMore`；此时应先细化查询或提高上限，再判断知识库中没有其他内容。启用图片向量的部署还会返回图片命中，包含说明、所在标题、来源名称和原图地址。

需要显示图片时，将图片命中的原始 `imageUrl` 原样传给 `kg_read_image`；如果正文中有图注明确的 KG 资产图片链接，也可以使用该完整链接。插件只接受当前 KG 源下的图片资产地址，按 DSH 附件大小限制下载，并通过附件服务保存图片。浏览器视图使用会话级授权加载附件，不会暴露 Connector Token，也不要求公开图片 URL。

## 安装问答 skill

仓库的 `skills/kg-knowledge-qa/` 是配套的问答 skill，约定检索范围、证据取舍、引用编号和图片处理方式，减少会话中的试探性检索。dsh 会扫描 `<项目>/.dsh/skills`、`~/.dsh/skills`（`$DSH_HOME/skills`）和 `~/.agents/skills` 中的 `<name>/SKILL.md`。

在仓库根目录安装到当前项目：

```sh
mkdir -p .dsh/skills
cp -r skills/kg-knowledge-qa .dsh/skills/
```

复制到 `~/.dsh/skills/` 可对所有项目生效。新开会话或重启 dsh 后加载；skill 只在 `kg_*` 工具可用时起作用。

## 直接告诉 dsh

- “在 KG 中查找上传限制，并给出原文依据。”
- “把 `./product-manual.pdf` 上传到产品文档知识库，处理就绪后总结内容。”
- “把下面的会议结论作为笔记保存到 KG。”
- “列出产品文档知识库中的文档，重新处理失败的文档。”

dsh 会使用已注册的工具执行这些任务。删除文档时会请求用户确认。

## embedded 模式

高级部署可以让 dsh 管理 Python 侧车，运行精确版本 `zleap-sag==0.15.0`。该模式只为已配置的 namespace 注册 `kg_search` 和 `kg_read`。

参阅 [embedded 指南](../packages/dsh-kg/docs/embedded.md)，准备 Python 3.11+、uv、引擎环境和 namespace 配置。

## 开发与源码安装

开发或调试插件修改时，在本地源码目录（包含 pnpm-workspace.yaml）构建本地包。

```sh
pnpm install --frozen-lockfile
pnpm run pack
dsh plugin --profile web add ./artifacts/zleap-ai-dsh-kg-0.2.0.tgz
```

随后运行 `dsh plugin --profile web exec dsh-kg doctor`，再启动或重启对应 profile。

升级与恢复详见[包用户指南](../packages/dsh-kg/README.zh.md)，本地构建与验证详见[打包说明](releasing.md)。
