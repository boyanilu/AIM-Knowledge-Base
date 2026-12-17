# 使用 dsh-kg

[English](usage.md) · [集成概览](../README.md)

`@aim-lab/dsh-kg` 让 DeepSeek Harness 检索和阅读 KG 知识库，上传文件、保存文本，并管理知识库与文档。此 KG 版本作为本地安装包分发。

默认 `local` 模式连接已经运行的 KG 应用，通过 KG REST 执行操作，并通过 MCP 检查检索能力。dsh 无需准备 Python 运行时。

## 兼容版本

插件 **0.0.4** 已在 DeepSeek Harness **0.3.0-rc.2** 上验证。安装本版后，DSH 在 `>=0.3.0-rc.1 <1.0.0-0` 范围内升级（含预发布版）时，无需同步升级插件。

准备 Node.js 24.22.3 和 pnpm 11.7.0，确保 `dsh` 与 `pnpm` 在 PATH 中。KG 需要包含 **设置 → 集成 → 连接 dsh** 和本地连接器 API。

## 安装并启动

先启动 KG。如果尚未安装 dsh，执行以下命令。

```sh
npm install --global @deepseek-ai/dsh@0.3.0-rc.2
```

在安装包所在目录执行以下命令。

```sh
dsh plugin --profile web add ./aim-lab-dsh-kg-0.0.4.tgz
dsh plugin --profile web exec dsh-kg doctor
dsh --profile web
```

`doctor` 显示 `KG 已连接` 后，即可在 dsh 对话中使用 KG。本机通常会自动连接，无需手工填写密钥。

使用 DSH 桌面应用时，先打开一次应用以初始化配置，再从托盘完全退出。用桌面应用自带的 CLI 执行 `dsh plugin --profile desktop add ./aim-lab-dsh-kg-0.0.4.tgz`，安装后重新打开应用。请保留安装包的存放位置。Web 和桌面应用各自管理插件列表。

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

上传文件、写入文本或管理文档时，若存在多个知识库且未配置默认项，请明确指定目标知识库。

内容问答可以直接引用 `kg_search` 返回的文字。本地词法命中可能只显示摘录，`kg_read` 可读取同一分块中省略的文字或链接。用户要求回读、工具明确截断输出或摘录缺少作答所需的具体内容时，传入该命中的完整 `evidence_ref`，需要下一页才使用返回的偏移量。缺少其他分块的依据时，定向检索缺项。`hasMore` 表示还有匹配项，已有证据足够时可以直接回答。启用图片向量的部署还会返回图片命中，包含说明、所在标题、来源名称和原图地址。

需要显示图片时，将图片命中的原始 `imageUrl` 原样传给 `kg_read_image`；如果正文中有图注明确的 KG 资产图片链接，也可以使用该完整链接。插件只接受当前 KG 源下的图片资产地址，按 DSH 附件大小限制下载，并通过附件服务保存图片。浏览器视图使用会话级授权加载附件，不会暴露 Connector Token，也不要求公开图片 URL。

## 问答 skill

配套的 [kg-knowledge-qa](../../../skills/kg-knowledge-qa/SKILL.md) 在普通本地问答中优先使用 `vector`，与网页 Agent 的常规检索策略一致。直接套用上一答已引用的规则时，沿用已有证据。换问题或范围时重新检索。

| 提问方式 | 何时继续，何时回答 |
| --- | --- |
| 普通问答或简单比较 | 默认查一次，最多补查一次。已有相关依据时只查缺项。首轮无相关命中时，可用题中确切编号或已知别名重写查询，保持原范围和策略。没有新线索就停。 |
| 跨章节关联、校核或冲突检查 | 两个独立主题在同一轮并行查。若下一次查询依赖之前的结果，就按顺序查。通常合计最多查 3 次，证据齐全就回答。无法裁决的冲突保留双方出处。 |
| “尽可能的搜索证据”“尽可能地搜索证据”“扩大搜索范围” | 在原有范围内另起一轮，找独立依据或反例。只沿能新增证据的线索继续，默认合计最多查 5 次。不自动跨库、切换策略或调大 `limit`。 |

并行发出两个请求算一轮、两次搜索。先并行查两项再补查一项，或先查一项再并行补查两项，都已经用了两轮、三次搜索。常规复杂题此时应作答，说明仍缺的关键依据。轮数和次数由提示词引导，用户指定的限制和范围优先。“不用扩大搜索范围”不会触发扩搜。校核推导时，查到公式和适用条件就可以代入题给数据，标明推导并引用公式，无需再找数值相同的例题。

### 选择检索参数

网页 Agent 可以按角色或全局 JEV 设置选择策略。需要 dsh 沿用服务端设置时，在问题中写明“使用知识库默认检索策略”。此时省略 `strategy`。显式选择只影响本次检索。

| `kg_search` 参数 | 选择依据 |
| --- | --- |
| `query` | 必填，不能全为空白。本地接口最多 4,000 字符。保留对象、适用条件、专有名词和编号。已有相关命中时，补查只写缺失的关系。 |
| `source_ids`（本地） | 把已选知识库 ID 放进同一非空数组，最多 256 个。仅知道库名时先用 `kg_list_sources` 解析 ID。书名放进 `query`。未限定知识库范围才省略。 |
| `strategy`（本地） | 日常语义检索优先 `vector`。需要词法实体匹配和多跳事项时可选 `multi_es_fast`，它跳过 LLM 精排。需要关系扩展和 LLM 精排时可选 `multi`。已配置 JEV 评分服务时可选 `multi_jev`。后端须支持词法检索才能用 `multi_es_fast` 或 `multi_jev`。 |
| `namespaces`（嵌入） | 只传已配置的命名空间 ID 数组。省略时检索全部已配置空间。 |
| `mode`（嵌入） | 省略时使用 `defaultMode`，默认 `fast` 做向量检索。需要完整扩展时用 `precise`。 |
| `limit` | 每次返回的证据条数上限。本地可传 1 至 50 的整数，省略时使用知识库的 `top_k`。嵌入模式使用正整数，省略或超过 `maxResults` 时取该上限，默认为 20。 |

普通本地问答省略 `limit`。并行检索每个主题、定向补查和普通嵌入问答各取 8 条。多项关系必须放在一个查询里时可以取 12 条。比如同时问拉杆伸长和圆轴扭转，就在同一轮分别查两个主题，各取 8 条，省去重复的综合查询。

引用按实际使用的资料编号，同一出处可以复用。原文有可用链接时，回答中可以直接打开。没有链接时，给出编号、书名或文档名和已知位置，例如 `[1]《展馆指南》· 第 2 章 2.3 节 · 图 2-3 展厅平面图`。`evidence_ref` 用于工具回读，不能在浏览器中打开。普通问答回读时，skill 要求单页最多读取 2,000 个字符。明确要求阅读全文时，可以在插件配置的上限内使用更大的页面。

请求看图时，skill 会引导模型把 DSH 返回的图片路径嵌入回答正文。Windows 路径从盘符开始，例如 `![展厅平面图](<C:/My Files/plan.png>)`。如果宿主没有提供可用路径，可以展开 `kg_read_image` 的工具结果查看已返回的附件。

### 知识库、文档与命中

| 工具 | 必填参数 | 可选参数与取值来源 |
| --- | --- | --- |
| `kg_list_sources`、`kg_status` | 无，传 `{}` | 无。前者解析库名或列库，后者用于连接诊断。 |
| `kg_list_documents` | 无 | `source_id` 为一个 `sources[].id` 字符串。只在目标是默认库或唯一库时省略。 |
| `kg_get_document` | `document_id` 为该库的 `documents[].id` 字符串 | `source_id` 同上。清单已给出所需状态时无需再查。 |
| `kg_read` | `evidence_ref` 为单条命中的原始引用字符串 | `offset` 为从 0 开始的 Unicode 字符偏移量。正整数 `max_chars` 省略时取配置上限 `maxReadChars`，默认 40,000。仅嵌入模式可用布尔值 `include_events` 附带相关事件摘要，默认 `false`。 |
| `kg_read_image` | `image_url` 为命中的完整 `imageUrl` 字符串，保留查询参数 | `caption` 为图注字符串，默认使用文件名。 |

`kg_search` 的 `source_ids` 按知识库限定范围。书名和文件名是 `query` 中的检索词，搜索仍可能返回同库其他文档。只允许使用指定文件时，逐条核对标题和出处，只引用该文件，忽略其他命中。无法确认归属时说明缺项。

例如，“只根据《研讨室 A 区公告》回答工作日几点关门。不要引用或提及其他文件。”如果该库还有值班表，就算时间不同，也只报告公告中的时间和出处。

### 常用工具参数示例

各行可以独立使用。示例中的 `src-demo` 代表 `kg_list_sources({})` 返回的 `sources[].id`，`doc-7` 代表该库的 `documents[].id`。调用时换成实际值。只知道书名时直接查书名和主题。用户指定了知识库名称时，先解析库 ID，无法确定时请用户澄清。

| 需求 | 工具 | JSON 参数 |
| --- | --- | --- |
| 按书名和主题查原文 | `kg_search` | `{"query":"《工程制图》剖面线方向","strategy":"vector"}` |
| 已选库内并行查拉杆伸长 | `kg_search` | `{"query":"等截面直杆 轴向伸长","source_ids":["src-demo"],"strategy":"vector","limit":8}` |
| 同轮查另一项独立依据 | `kg_search` | `{"query":"圆轴 扭转角","source_ids":["src-demo"],"strategy":"vector","limit":8}` |
| 读取指定命中的前 500 个字符 | `kg_read` | `{"evidence_ref":"<evidence_ref>","offset":0,"max_chars":500}` |
| 展示图片并自定图注 | `kg_read_image` | `{"image_url":"<imageUrl>","caption":"轴向变形示意图"}` |
| 查看库中文档 | `kg_list_documents` | `{"source_id":"src-demo"}` |
| 查询某份文档的处理状态 | `kg_get_document` | `{"source_id":"src-demo","document_id":"doc-7"}` |
| 仅嵌入模式，查已配置的命名空间 | `kg_search` | `{"query":"图纸比例","namespaces":["manual"],"mode":"fast","limit":8}` |

将 `<evidence_ref>` 和 `<imageUrl>` 替换为相应命中的原值，把 `manual` 换成配置中的命名空间 ID。不要把尖括号或示例 ID 作为参数发送。

### 安装问答 skill

dsh 会扫描 `<项目>/.dsh/skills`、`~/.dsh/skills`（`$DSH_HOME/skills`）和 `~/.agents/skills` 中的 `<name>/SKILL.md`。

在仓库根目录安装到当前项目：

```sh
mkdir -p .dsh/skills
cp -r skills/kg-knowledge-qa .dsh/skills/
```

复制到 `~/.dsh/skills/` 可对所有项目生效。新开会话或重启 dsh 后加载，使用前请确认已注册 `kg_*` 工具。

可以直接提问。未限定范围的事实问题，模型可以在同一轮加载 skill 并检索。也可以在新会话首条消息中写 `/kg-knowledge-qa 查一下产品手册中的上传限制`。此时 dsh 随消息加载 skill，无需模型另行调用 `skill` 工具。后续追问无需重复前缀。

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
dsh plugin --profile web add ./artifacts/aim-lab-dsh-kg-0.0.4.tgz
```

随后运行 `dsh plugin --profile web exec dsh-kg doctor`，再启动或重启对应 profile。

升级与恢复详见[包用户指南](../packages/dsh-kg/README.zh.md)，本地构建与验证详见[打包说明](releasing.md)。
