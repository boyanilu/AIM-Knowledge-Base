# 使用 dsh-kg

[English](usage.md) · [集成概览](../README.md)

`@aimlab/dsh-kg` 让 DeepSeek Harness 检索和阅读 KG 知识库，上传文件、保存文本，并管理知识库与文档。此 KG 版本作为本地安装包分发。

默认 `local` 模式连接已经运行的 KG 应用，通过 KG REST 执行操作，并通过 MCP 检查检索能力。dsh 无需准备 Python 运行时。

## 兼容版本

插件 **0.0.10** 已在 DeepSeek Harness **0.4.0-rc.2** 上验证。安装本版后，DSH 在 `>=0.3.0-rc.1 <1.0.0-0` 范围内升级（含预发布版）时，无需同步升级插件。

准备 Node.js 24.22.3 和 pnpm 11.7.0，确保 `dsh` 与 `pnpm` 在 PATH 中。KG 需要包含 **设置 → 集成 → Agent 插件** 和连接器 API。

## 安装并启动

先启动 KG。如果尚未安装 dsh，执行以下命令。

```sh
npm install --global @deepseek-ai/dsh@0.4.0-rc.2
```

从 `@aim-lab/dsh-kg` 升级时，请先执行 `dsh plugin --profile web remove @aim-lab/dsh-kg`，再安装新包。保留原有 `DSH_HOME`，将 `cordis.patch.yml` 中显式指定的旧包名改为 `@aimlab/dsh-kg`。各个使用中的 profile 需分别操作。桌面版使用自带 CLI，将 `web` 换成 `desktop`。

```sh
dsh plugin --profile web add ./aimlab-dsh-kg-0.0.10.tgz
dsh plugin --profile web exec dsh-kg doctor
dsh --profile web
```

`doctor` 显示 `KG 已连接` 后，即可在 dsh 对话中使用 KG。本机通常会自动连接，无需手工填写密钥。

使用 DSH 桌面应用时，先打开一次应用以初始化配置，再从托盘完全退出。用桌面应用自带的 CLI 执行 `dsh plugin --profile desktop add ./aimlab-dsh-kg-0.0.10.tgz`，安装后重新打开应用。请保留安装包的存放位置。Web 和桌面应用各自管理插件列表。

## 保存连接

### 桌面版和 Web

打开 **插件 → 已安装插件 → AIM 知识库 → 知识库连接**。默认的 `local` 模式支持本机和远程 AIM 后端。直接托管 Python 引擎的 `embedded` 模式不使用此设置。

| 场景 | 操作 |
| --- | --- |
| 本机自动连接 | 选择 **自动发现**，核对插件找到的地址。 |
| 本机使用其他端口 | 在 **后端地址** 输入 `http://127.0.0.1`，在 **端口** 输入实际端口，如 `18000`。也可以粘贴完整地址。 |
| 首次连接远程服务，或更换主机、协议、路径、令牌 | 登录目标 AIM，在 **设置 → 集成 → Agent 插件 → 下载配置** 获取 `agent-connection.json`。在 DSH 选择 **导入配置**。文件内含令牌，请妥善保管。远程服务建议使用 HTTPS。 |
| 同一远程后端只改了端口 | 修改端口并确认新端口仍由该服务使用。确认后插件才会把已保存的凭据发往新端口。 |

**测试连接** 只检查当前填写的地址。**保存** 会再次检查 REST 和 MCP，验证失败时保留原配置。成功后，下一次知识库操作立即使用新连接。插件会同步更新 `/api/v1` 和 `/mcp/`，并保留共同的反向代理路径前缀。端口留空时使用协议默认值。

界面保存的令牌由 DSH Credentials 按 profile 分开管理。旧版 `setup` 保存的共享令牌仍可读取。每台电脑都要单独导入远程配置，AIM 重建连接后需重新导入新文件。

### 命令行

```sh
# 自动发现已经启动的本机 KG
dsh plugin --profile web exec dsh-kg setup

# 使用「Agent 插件」设置导出的文件
dsh plugin --profile web exec dsh-kg setup ./agent-connection.json

# 指定 KG 的本机地址
dsh plugin --profile web exec dsh-kg setup --url http://127.0.0.1:8000
```

使用导出文件时，请在文件所在目录执行命令，或将 `./agent-connection.json` 替换为实际路径。配置后运行 `dsh plugin --profile web exec dsh-kg doctor`，再启动或重启 dsh。

所有步骤使用同一 profile 和相同的 `DSH_HOME`。自定义 profile 请一致替换所有命令中的 `web`。

### Headless 的限制

DSH `0.4.0-rc.2` 的默认 Headless 配置禁用了本地模式所需的 `credentials` 服务。此时即使 `doctor` 能连接 KG，会话也不会注册 KG 工具。若允许该配置使用 DSH 凭据服务，可在 `$DSH_HOME/profiles/headless/cordis.patch.yml` 中启用已有条目。插件不会自行更改此设置。

```yaml
- id: credentials
  disabled: false
```

Headless 命令行只接收文本任务，也没有图形预览。以图检索需要宿主把图片作为本条用户消息的附件提交。可在桌面版或 Web 中直接上传。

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

用户要求以图查出处时，本地模式会在 KG 声明 `knowledge.search.image` 后，将本条用户消息中选中的一张图片和原文一起发送到当前 KG。纯图也能检索。支持 PNG、JPEG、WebP 和 GIF 静态图，大小不超过 10 MiB，像素数不超过 8,388,608，同时遵守 DSH 附件限制。多张图逐张检索。不能传路径、URL、历史附件或工具结果作为输入。

图片命中可以单独引用。DSH 可能缩放或转码图片，匹配基于它保存的附件。`matchKind` 中的 `exact` 表示像素一致，`near_duplicate` 表示高度匹配，`partial_match` 只对应局部，`similar` 表示相似候选，`unverified` 表示尚未核实。唯一定位到分块时，图片和同一分块的文字共用引用。否则引用可用的文档级出处。出现 `imageError` 时说明检索不完整，不能断言库中没有此图。

需要显示图片时，将图片命中的原始 `imageUrl` 原样传给 `kg_read_image`；如果正文中有图注明确的 KG 资产图片链接，也可以使用该完整链接。插件只接受当前 KG 源下的图片资产地址，按 DSH 附件大小限制下载，并通过附件服务保存图片。浏览器视图使用会话级授权加载附件，不会暴露 Connector Token，也不要求公开图片 URL。

### 核对公式原图

在本地模式中打开一条引用，在原文顶部选择公式并点击「查看公式原图」。选项按该片段内独立公式的顺序排列。切换选项只加载选中的一张，收起后停止加载。打开引用、检索和读取正文时不会下载这些公式截图。

需要模型复核时，可以直接说「请对照原图检查式（2-3）的上下标，说明与识别文本有什么差异」。支持 `knowledge.read.formula` 的服务允许 `kg_read_image` 使用 `{"evidence_ref":"<检索命中的引用>","formula_index":2}` 获取原图。序号 2 指完整分块中的第二个独立公式。核验需要能接收图片的对话模型。行内公式、缺少 MinerU 截图或无法唯一匹配的公式，请查阅原始文件。

## 问答 skill

配套的 [kg-knowledge-qa](../../../skills/kg-knowledge-qa/SKILL.md) 根据问题和证据决定检索深度。用户指定的范围、次数和深度优先。没有指定时，skill 不设固定轮数或调用次数。证据充分时可以直接作答，关键依据仍有缺口时继续沿线索核实。

| 提问方式 | 何时继续，何时回答 |
| --- | --- |
| 列出分类、步骤或表格条目 | 核对同一出处的总述、编号、末项和下文。若列表在分块末尾中断，用原文短语、已知条目或章节标题检索续文。 |
| 比较、计算或检查冲突 | 可并行查询独立依据。核对适用条件，区分原文和推导。无法裁决的冲突保留双方出处。 |
| 扩大检索 | 围绕未解决的问题，寻找续文、独立佐证或反例。除非用户更改来源范围，继续遵守原有库和文档限制。 |

例如，教材写着“可分为下列几类”，第 2 项以分号结束。`kg_read` 已读到分块末尾时，继续增加偏移量也读不到下一块。此时可在命中所在的知识库中用分类原句和已知条目调用 `kg_search`，核对同一节的其他命中。仍找不到结尾时，列出已确认的项目并注明总数未核实。

### 选择检索参数

网页 Agent 可以按角色或全局 JEV 设置选择策略。需要 dsh 沿用服务端设置时，在问题中写明“使用知识库默认检索策略”。此时省略 `strategy`。显式选择只影响本次检索。

| `kg_search` 参数 | 选择依据 |
| --- | --- |
| `query` | 文字检索必填，不能全为空白。本地和嵌入模式均允许最多 4,000 个 Unicode 码点。保留对象、适用条件、专有名词和编号。可用原文中的特有措辞改写查询。 |
| `image_index`（本地） | 当前用户消息中的图片序号，从 1 开始。传入后自动使用用户原文，忽略 `query`。改写的检索词可单独做文字检索。 |
| `source_ids`（本地） | 传入非空的知识库 ID 数组。仅知道库名时先用 `kg_list_sources` 解析 ID。书名放进 `query`。省略时由服务端选择可见信源，仍受下方上限约束。 |
| `strategy`（本地） | 日常语义检索优先 `vector`。需要词法实体匹配和多跳事项时可选 `multi_es_fast`，它跳过 LLM 精排。需要关系扩展和 LLM 精排时可选 `multi`。已配置 JEV 评分服务时可选 `multi_jev`。后端须支持词法检索才能用 `multi_es_fast` 或 `multi_jev`。 |
| `namespaces`（嵌入） | 只传已配置的命名空间 ID 数组，每次最多 100 个。省略时检索全部已配置空间。配置超过 100 个时需明确选择范围，分批查询。 |
| `mode`（嵌入） | 省略时使用 `defaultMode`，默认 `fast` 做向量检索。LanceDB 等支持 BM25 的后端在 `precise` 模式下执行完整扩展。纯 pgvector 在两种模式下均执行向量检索。请沿用原库存储模式。`normal` 使用片段向量，`lite` 返回匹配事件关联的原文片段。 |
| `limit` | 每次返回的证据条数上限。本地可传 1 至 50 的整数，省略时使用知识库的 `top_k`。嵌入模式使用正整数，省略或超过 `maxResults` 时取该上限，默认为 20。 |

本地模式的文字和图片检索默认每次最多选择 16 个不同信源。部署方可将 `SAG_SEARCH_SOURCE_CANDIDATE_LIMIT` 设为 1 至 256。超限时服务端返回 `too_many_search_sources`，请按提示缩小范围。`limit` 只控制返回的证据条数。

清单、比较或跨分块的问题可从一开始就调大 `limit`。如果命中重复、偏题或遗漏关键内容，可调整查询、结果条数或检索策略。下方示例中的数字仅用于演示。

### 从引用查看原文

在 dsh 的图形界面中点击回答里的 `[1]`，右侧会打开整篇只读 Markdown，标出命中的段落和行号。点击行号回到引用处，点击「源码」在原生文本视图定位到引用的第一行。若只能确定唯一章节，则定位到该标题。无法可靠定位时打开全文。原件可用时，点击「原始 PDF」在原生阅读器中查看上传的文件，或点击「原始 Markdown」查看上传的文本。PDF 没有可靠的页码映射，默认从文档开头展示。

本地模式连接支持 `knowledge.citation_preview` 的 KG 后，`kg_search` 和 `kg_read` 会为可定位的来源返回 `citation_href`。正文和文末引用都使用工具给出的完整路径，同一位置复用编号。`evidence_ref` 只供工具回读。没有链接时，给出编号、文档名和已知位置。嵌入模式和旧服务仍支持文字出处。

引用只在原会话和原连接中有效。点击时会再次检查权限和版本，文档已删除或替换时请重新检索。未点开引用时，插件只在 `$DSH_HOME/state/dsh-kg/citations/` 保存定位信息。打开后，原生文档栏显示 `$DSH_HOME/cache/dsh-kg/previews/` 下只读副本的路径。默认的 `DSH_HOME` 是 `~/.dsh`。副本不会写回知识库。

单个预览响应上限为 32 MiB。插件在打开预览时每小时最多清理一次缓存，移除超过 24 小时未使用的副本，并优先保留最近使用的 512 MiB。清理预览缓存后，点击仍然有效的引用可以重新取回文档。

请求看图时，skill 会引导模型把 DSH 返回的图片路径嵌入回答正文。原图有助于解释结构、流程或差异时，也可以随文展示。Windows 路径从盘符开始，例如 `![展厅平面图](<C:/My Files/plan.png>)`。如果宿主没有提供可用路径，可以展开 `kg_read_image` 的工具结果查看已返回的附件。

### 知识库、文档与命中

| 工具 | 必填参数 | 可选参数与取值来源 |
| --- | --- | --- |
| `kg_list_sources`、`kg_status` | 无，传 `{}` | 无。前者解析库名或列库，后者用于连接诊断。 |
| `kg_list_documents` | 无 | `source_id` 为一个 `sources[].id` 字符串。只在目标是默认库或唯一库时省略。 |
| `kg_get_document` | `document_id` 为该库的 `documents[].id` 字符串 | `source_id` 同上。清单已给出所需状态时无需再查。 |
| `kg_read` | `evidence_ref` 为单条命中的原始引用字符串 | `offset` 为从 0 开始的 Unicode 字符偏移量。正整数 `max_chars` 省略时取配置上限 `maxReadChars`，默认 40,000。仅嵌入模式可用布尔值 `include_events` 附带相关事件摘要，默认 `false`。 |
| `kg_read_image` | 插图传完整的 `image_url`，保留查询参数。公式传 `evidence_ref` 和从 1 起算的 `formula_index`。 | `caption` 为图注字符串，默认使用文件名。 |

`kg_search` 的 `source_ids` 按知识库限定范围。书名和文件名是 `query` 中的检索词，搜索仍可能返回同库其他文档。只允许使用指定文件时，逐条核对标题和出处，只引用该文件，忽略其他命中。无法确认归属时说明缺项。

例如，“只根据《研讨室 A 区公告》回答工作日几点关门。不要引用或提及其他文件。”如果该库还有值班表，就算时间不同，也只报告公告中的时间和出处。

### 常用工具参数示例

各行可以独立使用。示例中的 `src-demo` 代表 `kg_list_sources({})` 返回的 `sources[].id`，`doc-7` 代表该库的 `documents[].id`。调用时换成实际值。只知道书名时直接查书名和主题。用户指定了知识库名称时，先解析库 ID，无法确定时请用户澄清。

| 需求 | 工具 | JSON 参数 |
| --- | --- | --- |
| 按书名和主题查原文 | `kg_search` | `{"query":"《工程制图》剖面线方向","strategy":"vector"}` |
| 在指定库查本条消息第 2 张图的出处 | `kg_search` | `{"image_index":2,"source_ids":["src-demo"]}` |
| 已选库内并行查拉杆伸长 | `kg_search` | `{"query":"等截面直杆 轴向伸长","source_ids":["src-demo"],"strategy":"vector","limit":8}` |
| 同轮查另一项独立依据 | `kg_search` | `{"query":"圆轴 扭转角","source_ids":["src-demo"],"strategy":"vector","limit":8}` |
| 读取指定命中的前 500 个字符 | `kg_read` | `{"evidence_ref":"<evidence_ref>","offset":0,"max_chars":500}` |
| 展示图片并自定图注 | `kg_read_image` | `{"image_url":"<imageUrl>","caption":"轴向变形示意图"}` |
| 核对片段中的第二个独立公式 | `kg_read_image` | `{"evidence_ref":"<evidence_ref>","formula_index":2}` |
| 查看库中文档 | `kg_list_documents` | `{"source_id":"src-demo"}` |
| 查询某份文档的处理状态 | `kg_get_document` | `{"source_id":"src-demo","document_id":"doc-7"}` |
| 仅嵌入模式，查已配置的命名空间 | `kg_search` | `{"query":"图纸比例","namespaces":["manual"],"mode":"fast","limit":8}` |

将 `<evidence_ref>` 和 `<imageUrl>` 替换为相应命中的原值，把 `manual` 换成配置中的命名空间 ID。不要把尖括号或示例 ID 作为参数发送。

### 安装问答 skill

使用[按甲方构建的品牌包](../../dsh-brand/README.md#按甲方加载问答技能)时，DSH 自动加载对应的 `kg-knowledge-qa`。A 版提供火箭结构设计问答，B 版提供钻铆工艺和标准检索。切换品牌后请新建会话，并另行确认知识库连接。项目中的同名技能优先级更高。

以下手动安装步骤适用于单独使用通用技能的项目。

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

高级部署可以让 dsh 管理 Python 侧车，运行精确版本 `aimlab-sag==0.1.5`。该模式只为已配置的 namespace 注册 `kg_search` 和 `kg_read`。

参阅 [embedded 指南](../packages/dsh-kg/docs/embedded.md)，准备 Python 3.11+、uv、引擎环境和 namespace 配置。已有侧车升级时，重新运行 `setup-runtime.mjs`，将 `pythonCommand` 指向输出的解释器，沿用原来的 `DATA_DIR`、向量模型和维度。

如果建库时使用 `qwen3-vl-embedding`，请保留 `EMBEDDING_MODEL=qwen3-vl-embedding` 和原有向量服务端点。引擎会自动选择随侧车安装的 DashScope 客户端。embedded 模式仍只接受文本查询。

要读取已有的 [PostgreSQL + pgvector 引擎库](../packages/dsh-kg/docs/embedded.md#postgresql--pgvector)，请在安装命令中加上 `--postgres`，使用输出的独立解释器。

## 开发与源码安装

开发或调试插件修改时，在本地源码目录（包含 pnpm-workspace.yaml）构建本地包。

```sh
pnpm install --frozen-lockfile
pnpm run pack
dsh plugin --profile web add ./artifacts/aimlab-dsh-kg-0.0.10.tgz
```

随后运行 `dsh plugin --profile web exec dsh-kg doctor`，再启动或重启对应 profile。

升级与恢复详见[包用户指南](../packages/dsh-kg/README.zh.md)，本地构建与验证详见[打包说明](releasing.md)。
