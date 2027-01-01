<h1 align="center">AIM Knowledge Base</h1>

**从 0.0.7 升级到 0.0.8** 时，默认的 SQLite 和 LanceDB 本地库会保留文档、对话记录和已有向量。保持向量模型配置不变即可复用原有向量。首次在某列执行关键词检索时，LanceDB 会更新该列的全文索引，查询可能较慢。使用外部数据库的服务器请先阅读[后端升级说明](docs/engine-backends.md#upgrades)。

<p align="center">
  <a href="README.md">English</a> · <strong>简体中文</strong>
</p>

<p align="center">
  <a href="https://github.com/boyanilu/AIM-Knowledge-Base/releases"><img alt="AIM Knowledge Base" src="https://img.shields.io/badge/AIM-v0.0.15-18181b" /></a>
  <img alt="Python" src="https://img.shields.io/badge/Python-3.11%2B-3776ab" />
  <img alt="Node" src="https://img.shields.io/badge/Node-20%2B-339933" />
  <a href="LICENSE"><img alt="许可" src="https://img.shields.io/badge/license-MIT-18181b" /></a>
</p>

<p align="center"><strong>面向企业/个人与 Agent 的开源知识库应用。</strong></p>

<p align="center">
  把分散的文档与数据变成可搜索、可关联、可追溯的知识。
</p>

## 目录

<p align="center">
  <a href="#项目介绍">项目介绍</a> ·
  <a href="#技术原理">技术原理</a> ·
  <a href="#用户指南">用户指南</a> ·
  <a href="#开发者指南">开发者指南</a>
</p>

---

<a id="项目介绍"></a>

## 项目介绍

### 更新日志

AIM Knowledge Base 的版本变更记录请查看 [CHANGELOG.md](CHANGELOG.md)。

### 一分钟了解 AIM Knowledge Base

AIM Knowledge Base 是基于 [SAG](https://github.com/Zleap-AI/SAG) 二次开发的知识库应用，沿用其 event-entity 索引与查询时动态超边架构。

SAG 架构在一个系统中同时实现语义检索与关系推理，无需分别维护传统 RAG 和 GraphRAG 两套系统，也无需拼接两路召回结果。

AIM Knowledge Base 在此基础上提供面向企业、个人与 Agent 的完整知识库应用：

**信源与文档 → 结构化知识 → 检索与原文溯源 → 带引用的 Agent 回答 → 通过 API 或 MCP 复用**

文档只需上传一次。AIM Knowledge Base 会自动解析、分块、向量化，抽取事件与实体，并让每一条检索结果都能回到原文。你可以跨信源搜索、查看 event-entity 图谱、进行带引用的问答，也可以把同一份知识开放给其他应用。

| 能力 | 解决的问题 |
| --- | --- |
| 知识导入 | 文件与网页信源、文档解析、分块、向量化、事件/实体抽取、后台处理 |
| 检索 | 跨信源或指定信源检索，支持快速（`vector` / `multi_es_fast`）、精确（`multi`）与可选 JEV 精排（`multi_jev`）模式 |
| 原文溯源 | 每条检索结果和引用都能打开对应的原文块 |
| 知识图谱 | 查看事件、实体及其可查询的关联关系 |
| Agent 对话 | 基于指定信源进行多轮问答，并提供可点击引用 |
| 对外集成 | 自托管 REST/OpenAPI、OpenAI 兼容接口、MCP 与 `aimlab-sag` Python 包 |

产品默认面向本地单用户场景。它使用 SQLite 与 LanceDB 即可启动，不依赖外部数据库，同时保留迁移至 PostgreSQL/pgvector 等生产后端的路径。

---

<a id="技术原理"></a>

## 技术原理

### SAG 架构

传统稠密 RAG 主要依靠语义相似度召回文本块。GraphRAG 在此基础上引入离线图谱构建，却要承担三元组抽取、实体合并、关系归一、全局维护和增量更新困难等成本。

SAG 不是对这两套系统的封装或组合，而是引入了自己的数据模型和执行路径：

```text
chunk → 一个语义完整的 event
chunk → 多个用于索引的 entities
event ↔ entities → 一条潜在超边
```

- **事件（event）**承载一个 chunk 的完整语义，不再被拆成彼此独立的三元组。
- **实体（entity）**只负责索引和扩展，不替代事件所承载的完整含义。
- **查询时动态超边**只在检索发生时，通过 SQL 将共享实体的事件连接成当前查询需要的局部结构。SAG 不预先构建、也不全局维护这些超边。
- **原文证据**始终是输出边界。被选中的事件最终映射回原始 chunk，用于生成回答和引用。

SAG 内部的语义路径和结构路径都是 SAG 自己检索管线的组成部分，并不是一套传统 RAG 服务和一套 GraphRAG 服务同时运行。

### 检索流程

**离线索引**

1. 将文档解析为语义连贯的 chunks。
2. 从每个 chunk 并行抽取一个事件和多个实体。
3. 将 chunks、事件、实体和 event-entity 关联写入关系型存储。
4. 将 chunk、事件和实体表示写入向量与全文索引。

**在线检索**

1. 通过语义与词法信号找到种子实体和事件。
2. 使用 SQL 沿共享实体扩展种子事件，形成局部候选空间。
3. 只实例化当前查询需要的超边，不进行全局图遍历或重建。
4. 从事件候选与直接 chunk 候选中选出最强证据，去重后返回原文块。

因此，增量写入不需要重算全局图谱。每个新 chunk 只需加入自己的事件、实体和关联即可。

---

<a id="用户指南"></a>

## 用户指南

### 快速开始（Docker，自托管）

准备 Docker Desktop，或 Docker Engine 与 Compose v2。

```bash
git clone https://github.com/boyanilu/AIM-Knowledge-Base.git
cd AIM-Knowledge-Base
docker compose up -d --build
```

启动应用不需要提前准备 API Key、Python、Node 或外部数据库。两个服务健康后打开：

- Web 应用：[http://localhost:3000](http://localhost:3000)
- API 文档：[http://localhost:8000/docs](http://localhost:8000/docs)

首次使用：

1. 填写名字，创建或恢复本地身份。
2. 选择 302.AI 或 DeepSeek 快速配置，也可进入 **设置 → 模型**自行配置模型连接。
3. 创建信源并上传文档，等待状态变为**就绪**。
4. 开始检索、打开原文，或直接进行带引用的对话。

DeepSeek 使用 Flash 非思考模式。两种快速配置均可选择 302.AI、智谱或阿里云百炼的向量服务，使用不同厂商时需分别填写 Key。

没有模型密钥时，界面和服务仍可启动。Embedding 用于索引与向量检索；LLM 用于事件抽取、查询理解和生成回答。

#### 模型配置优先级

Docker Compose 或 `.env` 中的 `SAG_LLM_*` 用于提供首次启动时的模型默认值。管理员在 Web 设置页保存模型配置后，后续抽取和生成任务会直接使用已持久化的设置，无需重启服务。

快速配置建议使用生成模型 `qwen3.8-flash`。未显式设置生成模型的部署仍沿用 `qwen3.6-flash`。Docker Compose 默认使用百炼的 `qwen3-vl-embedding`（2560 维）进行文本和图片向量化。请在根目录 `.env` 填写百炼密钥 `SAG_EMBEDDING_API_KEY`，或在设置页配置[向量连接](docs/chatbot-connections.md#configuration)。快速配置会采用所选服务商的向量预设。

升级时保留现有向量模型、服务地址、密钥、维度和 `SAG_EMBEDDING_MAX_TOKENS` 设置。仅当旧索引实际使用早期默认配置时，才在根目录 `.env` 保留 `SAG_EMBEDDING_MODEL=Qwen/Qwen3-Embedding-4B`、`SAG_EMBEDDING_BASE_URL=https://api.302ai.cn/v1` 和 `SAG_EMBEDDING_DIMENSIONS=1024`。

在 **设置 → 模型 → 向量模型** 查看 **向量输入 Token 上限**。若提示维度不匹配且显示 **重新初始化空索引**，可点击该按钮[修复空索引](docs/chatbot-connections.md#rebuilding-vectors)，无需调用模型。已有入库文档时，如需切换模型或维度，请先测试新连接，选择 **全部向量**，再点 **重建知识库向量**。

已配置 `qwen3-vl-embedding` 时，选择 **仅补建图片向量**，再点 **重建知识库向量**。系统会利用已保存的解析结果[修复图片索引](docs/chatbot-connections.md#rebuilding-vectors)，预览时不会调用模型。

Compose 默认核对图片像素，使用单路检索。在根目录 `.env` 设置 `SAG_CHAT_IMAGE_VERIFICATION=graded` 可试用局部匹配和近似图片分级。设置 `SAG_CHAT_IMAGE_DUAL_RECALL=true` 后，单张图片加文字的问题会额外检索一次纯图，可能增加向量服务费用。修改任一选项后，需重新创建 API 容器。

如需由部署环境强制统一配置，请设置 `SAG_LOCK_LLM_CONFIG=true`。SAG 会在设置页明确显示生成模型字段已锁定，并持续使用 `SAG_LLM_*` 的值。此时请修改 Docker Compose 或 `.env`，再重新创建 API 容器使改动生效。API Key 始终由部署环境管理，Settings API 不会返回密钥明文。

如需分别配置聊天和查询端点，可以在同一模型设置页启用 **Chatbot LLM** 或 **Query embedding**。两者均为可选配置，文档抽取和索引仍使用原始连接。查询向量沿用原始模型与向量维度。部署设置、凭据存储和恢复方法详见[可选 Chatbot 连接](docs/chatbot-connections.md)。

选择 **OpenAI 兼容**，再为原始生成模型或可选 Chatbot LLM 选择 **Responses API** 格式，即可使用 OpenAI 兼容、Azure 或 Bedrock Responses 端点。端点配置、推理控制、认证和验证方法详见[Responses API 设置](docs/responses-api.md)。

保存前，可以点击**测试**检查尚未保存的原始或可选模型连接。成功时显示绿色勾和模型名称或向量维度，失败时显示红色错误；测试不会保存草稿。可选连接保存成功后用于后续操作，已经开始的操作继续使用各自保存的配置快照。后台处理文档时，查询可以复用已初始化的兼容引擎，减少等待。运行细节详见[可选 Chatbot 连接](docs/chatbot-connections.md)。

### 导入知识

创建信源后，可以添加 Markdown、文本、PDF、Office 等支持的文档。SAG 会先将文档规范化为 Markdown，再在后台完成分块、向量化、事件抽取和实体抽取。

文档列表和详情分别显示上传、抽取和图片向量化进度。正文发布后即可检索，图片索引可能仍在构建。任务失败时，**重新处理** 会从断点继续。如果只有图片索引失败，就只重试图片。需要重新解析原件时，选择 **从头处理整份文档** 并确认。新版本就绪前仍可检索原有正文。

在信源详情页点击 **快照**，可以保存已就绪的文档、图谱和索引，查看各版本与当前内容的差异，再切换到选定版本。切换前请先保存需要保留的改动。详见[信源版本快照](docs/source-versions.md)。

跨实例迁移时，请在原电脑保留生成索引时的向量配置。在 **导出知识包** 中同时勾选 **包含原始文件** 和 **包含向量索引数据**。**导出向量索引** 单独显示进度。ZIP 会保留 Markdown 正文引用且已存入该文档目录的本地图片。单独上传 Markdown 文件不会同时上传电脑上的图片。

即使两端的向量服务地址不同，导入预检也会按信源显示可复用的图片向量数和需要补建的原因。若无法确认两端模型权重一致，请选择 **重置向量**。重建可能产生费用，缺少解析图片的包无法恢复图片检索。详见[用知识包迁移图片索引](docs/multimodal-qa.md#用知识包迁移图片索引)。

通过**导入数据包**恢复信源 ZIP 时，弹窗会分别显示总进度和当前阶段已保存的段数。每个信源的导入计划、知识图谱和向量索引各按记录数分为 1 至 10 段。全部信源检查通过后才会发布，覆盖更新期间仍可使用原信源。

后端重启后会自动恢复还有重试次数的导入任务。如果任务失败，请先查看失败阶段和处理建议。要使用已保存的进度，请用同一账号重新上传原 ZIP，选择上次的导入方式和向量设置。进度仍可复用时，选择 **继续导入** 或 **继续覆盖更新**。取消勾选可从头导入。目标信源或向量配置变化后，可能需要重新导入。

服务器默认在上传 24 小时后清理已结束任务的暂存文件，停机时间也计入。重新上传可重建临时计划，继续使用仍然有效的图谱和向量进度。

如果待确认的旧任务未记录上传账号，系统会提示重新上传 ZIP。新任务会从头导入，旧任务的进度不会转移到当前账号。

PDF 在 MinerU 配置完整时优先使用 MinerU；未配置或解析失败时自动回退本地 MarkItDown。其他 Office 和文本格式默认使用 MarkItDown。

也可以在设置页把解析方式切换为 **AnyDoc**（或设置 `SAG_DOCUMENT_PARSER=anydoc`）：docx/pptx/epub/pdf/csv 在本机由 [AnyDoc](https://github.com/firecrawl/anydoc) 转换，文件不上传、不调用托管 OCR；xls/xlsx 沿用本机 MarkItDown 转换，以保留引擎的 Excel 记录组和检索切片，并记录实际解析器。仅 AnyDoc 明确不支持的文件回退 MarkItDown，其他转换错误直接报告失败。CSV 先按 SAG 的编码识别规范成 UTF-8 再交给 AnyDoc，避免非 UTF-8 中文出现乱码。扫描版或图文混排 PDF 会被整体提示需要 OCR（保留页码），此时请用已配置的 MinerU 重新处理；该路径不缓存部分文本。`auto` 默认规则保持不变。

#### 使用本地 MinerU 服务解析 PDF

SAG 自动识别自托管 MinerU 的 V1 Tasks API（4.2.3、4.4.6、4.5.6）和 3.4.5 旧版接口。安装、升级到 4.5 所需的新模型、宿主机与 Docker 配置及验证步骤见 [MinerU 部署指南](docs/mineru-setup.md)。

### 检索并核对原文

可以跨信源检索，也可以只搜索指定信源。未显式选择信源时，全局检索和默认 Agent 的知识检索默认最多使用 16 个候选信源；可通过 `@` 指定需要检索的信源。每一条结果都能在右侧打开对应原文块，让 Agent 使用前的召回质量可以被直接核验。

### 进行带引用的问答

Agent 会在本轮知识范围内检索、流式生成回答，并附上可点击引用。同一套对话能力也通过 OpenAI 兼容接口开放。

配置图片向量服务后，可以在搜索页以图搜图，或在一条消息中上传最多 4 张图片。只发图片时默认解读图意。要追问已上传的图片，点击 **继续问这张图**。点击图源可核对图片所在的原文或查看解析件。相似图片可能来自不同文档。详见[多模态检索与图源核对](docs/multimodal-qa.md)。

在[飞机制造工艺版](setup.md)的搜索页选择 [PCD 精确检索](docs/pcd-search.md)，可按文号、紧固件、设备和有序材料层查找钻铆工况，并打开 PDF 原页核对。

通过 `@` 选择信源，可以缩小某个问题的知识检索范围。每个问题选择的信源标签会保留在对话历史中，点击“重试”时会复用该问题保存的范围。标签表示选定的检索范围，回答中的引用表示实际使用的证据。详见[对话历史中的信源范围](docs/chat-source-scope.md)。

在任意页面点击侧栏的“新建对话”，都可以打开空白草稿。即使旧对话仍在生成回答，返回聊天页时也会保留新草稿的选中状态。原有对话仍保留在历史中，新草稿会在发送第一个问题后保存为对话。SAG 一次生成一个回答，因此需要等待当前回答结束或先停止它，再在新草稿中发送问题。

### 探索模式

探索模式会将整个知识库展开为可交互的知识宇宙。你可以在同一视图中搜索事件与实体、沿关联关系漫游，并随时打开事件详情与原文。

### 查看 event-entity 图谱

在信源中从列表切换到图谱，可以查看 SAG 索引生成的事件、实体和关联关系。

### 用 Codex 或 Claude Code 查询个人知识库

从 [GitHub Releases](https://github.com/boyanilu/AIM-Knowledge-Base/releases) 下载并[安装个人版 CLI](integrations/aimkb-cli/README.md)，或按[源码指南](docs/aimkb-cli.md)构建并授权。让 Agent 读取 [aimkb-cli Skill](skills/aimkb-cli/SKILL.md)，即可运行本地命令检索指定的库并核对原文。

### MCP 指南

如需直接连接后端的知识库 MCP，在 SAG 的 **设置 → 集成 → 知识库 MCP** 中选择 HTTP 或本地命令，按页面说明配置宿主。HTTP 配置含当前 JWT，请妥善保管。使用 `source_id` 可限定单个信源。

### 在 DeepSeek Harness 中使用 KG

通过 `@aimlab/dsh-kg` 将知识库接入 [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness)。插件独立编号，**0.0.10** 已在 **DeepSeek Harness 0.4.0-rc.2** 上验证。安装本版后，从 `0.3.0-rc.1` 升级到后续 0.x 版本（含预发布版）时，无需同步升级插件。

启动知识库，从 [GitHub Releases](https://github.com/boyanilu/AIM-Knowledge-Base/releases) 下载对应安装包，或按[打包说明](integrations/dsh-kg/docs/releasing.md)自行构建。若 Web 已安装 `@aim-lab/dsh-kg`，请先执行 `dsh plugin --profile web remove @aim-lab/dsh-kg`。在[使用中的各个 profile](integrations/dsh-kg/docs/usage.zh.md#安装并启动) 安装新包，然后重启 DSH。安装历史版本时请使用对应发行说明中的文件名。

```sh
dsh plugin --profile web add ./aimlab-dsh-kg-0.0.10.tgz
dsh plugin --profile web exec dsh-kg doctor
dsh --profile web
```

可以在 dsh 中提问“在 KG 中查找上传限制，并给出原文依据。”连接方式和插件能力详见[插件使用指南](integrations/dsh-kg/docs/usage.zh.md)。

DSH 0.4 可同时安装[不同甲方的品牌插件](integrations/dsh-brand/README.md#同时安装多个甲方的界面)，在「插件 → 已安装」中只启用所需的一个。切换品牌会保留当前知识库连接和会话。可选的[无联网搜索预设](integrations/dsh-no-web-search-preset/README.md)禁用内置的 `web_search` 和 `web_fetch`，保留原有的默认预设。

### 作为模型被调用（OpenAI 兼容）

SAG 暴露一个 OpenAI Chat Completions 端点，检索与引用行为和站内对话一致：

```bash
curl -s http://localhost:8000/api/v1/openai/<AGENT_ID>/chat/completions \
  -H "Authorization: Bearer <SAG_JWT>" \
  -H "Content-Type: application/json" \
  -d '{"messages":[{"role":"user","content":"这份资料讲了什么？"}]}'
```

返回标准 `chat.completion` 和额外的 `sag.citations` 引用字段。默认关闭联网。设置 `"web_enabled": true` 后，本轮可用已配置的联网和外部工具。与旧版 `knowledge_only` 同时传入时，以 `web_enabled` 为准。

设置 `"stream": true` 后，SSE 先返回助手角色，待回答定稿后再发送正文，省去中间调用工具时的前言。达到输出上限时保留已生成的文字，并返回 `finish_reason: "length"`。取消或异常中断时返回错误，保留可用的片段。

### 作为 Dify 外部知识库

SAG 可以通过专用兼容端点接入 Dify 的“连接外部知识库”，无需修改 Dify
源码。密钥、Docker 网络、Source ID 与控制台配置步骤见
[`docs/dify-integration.md`](docs/dify-integration.md)。

### 运行与更新

**从 0.0.6 升级到 0.0.7** 无需移动文件或重建索引。请保留原有文档和快照的目录名，系统可同时读取旧 UUID 目录和新的 [Base32 短目录](docs/document-storage.md#原地升级)。

升级前暂停写入，一起备份数据库、上传文件和引擎数据。保留原来的 `.env`、Compose 项目名和数据卷。默认部署可用以下命令更新。其他部署请继续带上原来的 Compose 参数。[试用后端](docs/engine-backends.md#中文)还需单独备份引擎数据，升级后可能要重建索引。

```bash
docker compose ps                  # api 和 web 应显示 healthy
docker compose logs -f api web     # 持续查看日志
docker compose restart             # 重启服务
docker compose down                # 停止并保留全部数据

git pull --ff-only                 # 更新本地代码
docker compose up -d --build       # 重建服务，不删除数据卷
curl -fsS http://localhost:8000/api/v1/system/ready
curl -fsS http://localhost:8000/
```

如果修改过 API 端口，请相应调整地址。等就绪接口返回 `ready`，核对根路径的版本号，再打开已有文档并试查一次。可在 **设置 → 诊断 → 最近错误** 查看失败记录。提问账号可以在回答下方选择 **导出本轮问答诊断**。文件包含问答原文和提示词预览，分享前请[检查敏感信息](docs/quickstart.md#查看错误日志)。

默认持久化方式：

| 运行方式 | 应用元数据 | 知识引擎 | 保存位置 |
| --- | --- | --- | --- |
| Docker 默认 | SQLite | SQLite + LanceDB | Docker 数据卷 `sagdata` |
| 本地开发 | SQLite | SQLite + LanceDB | `apps/api/.data/` |
| PostgreSQL 覆盖 | PostgreSQL | PostgreSQL + pgvector | `pgdata` 与 `sagdata` 数据卷 |

文本和图片向量使用同一向量后端。请保留存放原件和解析文件的 `sagdata`，使用 PostgreSQL 时还要保留 `pgdata`，并保持容器内的挂载路径不变。采用 pgvector 的部署会在启动时自动[复制原有 LanceDB 图片向量](docs/multimodal-qa.md#升级图片向量存储)，无需调用图片模型。本地模式继续使用原有 LanceDB 图片表。跨系统或更换上传目录时，请使用[知识包迁移](docs/multimodal-qa.md#用知识包迁移图片索引)。

**中文分词升级** · 升级前先备份。LanceDB 在各列首次参与词法检索时自动换用 ICU 全文索引，首次查询可能较慢，排序可能改变，无需重新计算向量。旧 Elasticsearch 映射缺少 `cjk` 和 `standard` 分词字段时，需[在新的试用库中重新导入](docs/engine-backends.md#upgrades)。ES 和 OceanBase 原生向量后端不会自动迁移旧的本地图片向量。

`docker compose down` 会保留数据。**`docker compose down -v` 会永久删除数据库、知识索引和已上传文件。**

### 网络与生产安全

默认 Compose 只将 3000 和 8000 端口绑定到 `127.0.0.1`，并使用 `SAG_AUTH_MODE=local`：名字只是本地身份，不是密码认证。不要把这种默认模式直接暴露到不可信网络。

需要自定义端口或在受信局域网访问时：

```bash
cp .env.example .env
# 修改 BIND_ADDRESS、WEB_PORT、API_PORT、SAG_CORS_ORIGINS 和 NEXT_PUBLIC_API_BASE。
# 对外访问时同时设置 SAG_AUTH_MODE=password，并保持 SAG_ALLOW_REGISTRATION=false。
docker compose up -d --build
```

`password` 模式首次打开 Web 页面时会引导创建邮箱和密码；此后登录必须同时提供正确邮箱和密码，不再按名字或首个用户兜底。`SAG_ALLOW_REGISTRATION=false` 仍允许建立首个正式凭据，建立后会关闭后续注册。

`NEXT_PUBLIC_API_BASE` 会在构建时写入 Web 镜像，因此修改后必须带 `--build`。服务器部署还应配置强 `SAG_SECRET_KEY`、HTTPS，以及 VPN、IP 白名单或反向代理限流等防护。个人版 CLI 在 `local` 模式下使用已有名称登录，在 `password` 模式下通过浏览器批准设备。

---

<a id="开发者指南"></a>

## 开发者指南

[产品需求](docs/product-requirements.md)列出了信源、文档、检索、问答和外部集成等功能的验收依据。

### 系统边界

AIM Knowledge Base 使用 Next.js 前端和 FastAPI 后端。开发者可以为现有 API 制作自己的前端，也可以在 Python 服务中直接嵌入 [AIM Knowledge Engine](https://github.com/boyanilu/AIM-Knowledge-Engine)。

### 代码库结构

```text
apps/
├── web/                    Next.js 15 + React 19 产品前端
├── desktop/                Electron 桌面壳、打包与本地运行时生命周期
└── api/
    ├── sag_api/
    │   ├── api/v1/         FastAPI HTTP 路由与序列化
    │   ├── connectors/     文件/网页信源连接器与注册表
    │   ├── parsing/        MarkItDown 与 MinerU 文档规范化
    │   ├── jobs/           后台 ingest → extract 状态机
    │   ├── sag/            aimlab-sag 适配层，管理引擎生命周期和查询
    │   ├── generation/     检索证据 → 流式带引用回答
    │   ├── mcp/            知识库 MCP Server 与 HTTP 挂载
    │   ├── services/       应用与领域编排
    │   └── tools/          内置工具与远端 MCP Agent 工具
    └── sag_agent/          与框架无关的 Agent Runtime Core
deploy/                     部署初始化资源
integrations/               个人版 AIM-KB CLI、DeepSeek Harness 知识库插件、嵌入式运行时、品牌插件和预设
docs/assets/readme/         README 配图与示意图
```

核心依赖规则很简单：应用只能通过 `apps/api/sag_api/sag/` 访问知识引擎；引擎不知道 FastAPI、Web UI、用户、对话和引用的存在。

### 本地开发

Windows 用户可按 [PowerShell 快速启动指南](docs/quickstart.md)用 Node 统一启动，也可在两个终端分别运行旧版 API 和 Web。指南还包含本机 MinerU、端口配置和日志排查。

火箭版、飞机制造工艺版和通用版可从同一份代码并行启动，各自使用独立的数据库、原件、索引和登录状态。[本机启动指南](setup.md)介绍版本选择、启动参数和桌面端、DSH、CLI 的配置。

使用 Bash 时，从仓库根目录分别启动后端和前端。

```bash
# 终端 1：API，地址 http://localhost:8000
cd apps/api
python -m venv .venv
. .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env
uvicorn sag_api.main:app --reload
```

```bash
# 终端 2：Web，地址 http://localhost:3000
cd apps/web
npm install
npm run dev
```

常用检查：

```bash
cd apps/api && pytest
cd apps/api && ruff check .
cd apps/web && npm run typecheck
cd apps/web && npm run build
```

### 桌面客户端

在[最新发布页](https://github.com/boyanilu/AIM-Knowledge-Base/releases/latest)下载 Windows x64 安装包 `AIM-Knowledge-Base-Setup-*-win-x64.exe`。如果最新版本是修订版，请使用说明中的 Windows 链接。自 v0.0.9 之后，仅维护者指定的 `X.Y.0` 版本提供新安装包，内含 Next.js 工作台和本地 FastAPI 后端。[桌面版指南](apps/desktop/README.md)介绍安装、更新和数据目录。

### 直接使用 AIM Knowledge Engine

[AIM Knowledge Engine](https://github.com/boyanilu/AIM-Knowledge-Engine) 沿用 SAG 算法，发行名为 `aimlab-sag`，Python 导入路径为 `aimlab.sag`。引擎从 `0.0.1` 开始独立编号，使用 MIT 许可，支持 Python 3.11 及以上版本。API、Windows 桌面后端和 DSH 内嵌运行时统一使用 [PyPI 上的 aimlab-sag 0.1.5](https://pypi.org/project/aimlab-sag/0.1.5/)。锁文件记录了 wheel 和源码包的 SHA-256 校验值。

在平台根目录使用以下命令安装锁定版本。切换现有环境时保留原有的 `--extra` 选项，例如 PostgreSQL 部署使用 `--extra postgres`。包名变更保留 `SAG_` 配置和存储格式，沿用相同模型和向量维度时无需重建索引。

```bash
cd apps/api
uv sync --frozen --python 3.12
uv run --no-sync python -c "import aimlab.sag as sag; print(sag.__version__)"
```

准备已有的 `knowledge.md` 和可用的模型凭据后，运行完整的导入 → 抽取 → 检索流程：

```python
import asyncio
from pathlib import Path

from aimlab.sag import DataEngine, EngineConfig
from aimlab.sag.config import EmbeddingConfig, LLMConfig
from aimlab.sag.pipeline import SearchOptions, SearchRequest, SearchScope


async def main() -> None:
    config = EngineConfig(
        storage_mode="normal",
        llm=LLMConfig(
            api_key="sk-...",
            base_url="https://your-openai-compatible-host/v1",
            model="qwen3.8-flash",
        ),
        # 不填写 api_key/base_url 时，Embedding 会复用 LLM 接口。
        embedding=EmbeddingConfig(model="Qwen/Qwen3-Embedding-4B"),
        language="zh",
    )

    # 一个 DataEngine 实例对应一个逻辑信源。
    async with DataEngine(config, data_source_id="knowledge-demo") as engine:
        chunks = await engine.ingest(Path("knowledge.md"))
        events = await engine.extract(chunks)
        request = SearchRequest(
            query="SAG 为什么适合多跳检索？",
            scope=SearchScope(data_source_ids=(chunks.data_source_id,)),
            options=SearchOptions(strategy="full_expand", top_k=5, return_type="chunk"),
        )
        result = await engine.search(request)

        print(chunks.chunk_count, events.event_count)
        for hit in result.chunks:
            print(hit.content[:200])


asyncio.run(main())
```

本地数据会自动创建在 `./.zleap/`，请将该目录加入 `.gitignore`。

#### 配置方式

两种配置方式选择其一，不要混用：

| 方式 | 创建方法 | 适用场景 |
| --- | --- | --- |
| 参数注入 | `EngineConfig(storage_mode="normal", llm=..., embedding=...)` | Python 库、Notebook、显式应用装配 |
| 环境变量 | `EngineConfig.from_env()` 或 `from_env(env_file=".env")` | 容器与 12-factor 服务 |

最小环境变量配置：

```bash
export SAG_STORAGE_MODE=normal
export OPENAI_API_KEY=sk-...
export OPENAI_BASE_URL=https://your-openai-compatible-host/v1
export LLM_MODEL=qwen3.8-flash
export EMBEDDING_MODEL=Qwen/Qwen3-Embedding-4B
```

```python
from aimlab.sag import EngineConfig

config = EngineConfig.from_env()
```

`EngineConfig(...)` 不会自动读取环境变量。请使用显式参数，或调用 `from_env()`。独立的 Embedding 接口可以通过 `EmbeddingConfig(api_key=..., base_url=..., model=...)` 配置。

#### `DataEngine` 公共 API

| API | 作用 |
| --- | --- |
| `await engine.start()` | 初始化连接；本地 SQLite/LanceDB 会自动创建结构 |
| `await engine.aclose()` | 关闭引擎资源；使用 `async with` 时自动执行 |
| `await engine.parse(source, options=None)` | 将 `FileSource`、`TextSource` 等 `SourceInput` 解析为 `ParsedSource`，但不写入数据库 |
| `await engine.chunk(parsed, options=None)` | 将 `ParsedSource` 分块为 `ChunkSet`，但不写入数据库 |
| `await engine.ingest(source, ...)` | 解析、分块、向量化并持久化路径、文本或 `SourceInput`，返回 `ChunkSetRef` |
| `await engine.extract(target, options=None)` | 从 `ChunkSetRef` 或 `PersistedChunkSelector` 抽取并保存事件/实体，返回 `EventSetRef` |
| `await engine.search(request)` | 使用包含问题、范围、选项的显式 `SearchRequest` 检索，返回带 `chunks`、`events`、`stats` 的 `SearchResult` |
| `await engine.init_schema()` | 幂等初始化生产数据库结构；默认本地后端不需要调用 |

流水线请求和结果类型位于 `aimlab.sag.pipeline`：`ParsedSource`、`ChunkSet`、`ChunkSetRef`、`EventSetRef`、`SearchRequest`、`SearchResult`。所有引擎异常都继承 `aimlab.sag.exceptions` 中的 `SagError`，应用边界只需捕获一个基础类型。

#### 检索模式

| 界面名称 | 应用/API 策略 | 代码实现 |
| --- | --- | --- |
| 快速（vector） | `vector` | 基于语义相似度直接召回，响应更快 |
| 快速（multi_es-fast） | `multi_es_fast` | BM25 实体召回与事件多跳检索，跳过 LLM 精排 |
| 精确 | `multi` | 结合实体关系与 LLM 精排，结果更完整 |
| JEV 精排 | `multi_jev` | 召回与图扩展后，通过独立 JEV 服务为候选证据评分 |

应用将 `multi` 映射到引擎的 `full_expand`，将 `multi_es_fast` 映射到 `pruned_expand_rff`。两者都依赖词法检索，包括实体抽取结果为空时的召回。LanceDB 和 Elasticsearch 支持四种模式。OceanBase 原生向量后端需要 4.3.5.1 及以上版本，且全部 7 个 NGRAM(2) 全文索引须通过校验。低版本、尚未确认索引可用的 OceanBase 原生向量后端及 pgvector 仅提供 `vector`。这时前两种请求会回退到 `vector`，保留已保存的配置，显式选择 `multi_jev` 则会报错。

JEV 精排仅在[通用版](docs/edition-implementation-plan.md)开放。未指定版本的 Web 和公共桌面版也保留此功能。在“设置 → 知识库 → 检索”配置 302.AI、TypeSafe 官方或自定义 JEV 服务（默认 `jev-latest`，独立 API Key），再选择 **JEV 精排**。仅保存服务不会启用。默认限时 30 秒，失败时报错，也可选择返回粗排结果。

通过 `GET /api/v1/system/capabilities` 的 `search_strategies` 和 `search_strategies_disabled` 查看可用模式与禁用原因。PostgreSQL 作为关系库时可搭配支持 JEV 的向量后端。单独启用 JEV 无需重新入库。效果与成本可参考 [SAG 历史评测](https://github.com/boyanilu/AIM-Knowledge-Base/blob/cc784f54203b6b2e169cf4c3100a4f158712a888/CHANGELOG.md#jev-reranking)。

#### 存储后端

| 部署方式 | 关系型存储 | 向量存储 | 安装 extra |
| --- | --- | --- | --- |
| 本地默认 | SQLite | LanceDB | 无 |
| 服务端（试用） | 达梦 DM8 | LanceDB | `aimlab-sag[dm]` |
| 服务端（试用） | openGauss（PG 兼容模式） | LanceDB | `aimlab-sag[opengauss]` |
| 服务端（试用） | OceanBase CE（MySQL 模式） | LanceDB | `aimlab-sag[mysql]` |
| 单数据库 | PostgreSQL | pgvector | `aimlab-sag[postgres]` |
| 分离部署（试用） | PostgreSQL | Elasticsearch 8.x | `aimlab-sag[postgres,es]` |
| 分离部署（试用） | MySQL 或 OceanBase | Elasticsearch 8.x | `aimlab-sag[mysql,es]` |
| 引擎单库（试用） | OceanBase | OceanBase vector | `aimlab-sag[mysql]` |

平台元数据和知识数据都需要放在服务端时，见[达梦、openGauss 和 OceanBase 配置](docs/server-databases.md)。独立版本启动时加 `--server-storage`，为每个实例另设工作目录、元数据库和引擎库。

Compose 示例、API 依赖、MySQL 与 OceanBase 的 TLS 参数、检索限制和备份方法见 [Elasticsearch 与 OceanBase 试用部署](docs/engine-backends.md#中文)。备份时需同时保存平台元数据、上传文件和所有向量世代。

使用 PostgreSQL 时，向量维度要与模型实际输出一致。pgvector 对不超过 2,000 维的向量保留余弦 HNSW 索引。更高维的向量（包括 Compose 预设的 2,560 维）采用全精度精确检索，大型知识库的查询可能更慢。

只需修改 `EngineConfig` 即可切换后端，导入、抽取和检索代码保持不变。每个 `DataEngine` 实例拥有自己的连接和资源，请通过 `async with` 或 `aclose()` 关闭。

完整配置、可选依赖、示例和更新记录见 [AIM Knowledge Engine 仓库](https://github.com/boyanilu/AIM-Knowledge-Engine)。

### 基于 SAG 后端制作自己的前端

浏览器不能直接导入 Python 包。自定义前端应调用一个持有 `DataEngine` 的 Python HTTP 服务。本仓库的 FastAPI 后端就是参考实现，并且已经与 Next.js 前端分离。

启动 SAG 后即可使用自托管 API：

| 入口 | 地址 |
| --- | --- |
| API Base | `http://localhost:8000/api/v1` |
| 交互式 OpenAPI | [http://localhost:8000/docs](http://localhost:8000/docs) |
| OpenAPI Schema | [http://localhost:8000/openapi.json](http://localhost:8000/openapi.json) |
| MCP Streamable HTTP | `http://localhost:8000/mcp/` |

这是**自托管 API**，不是由项目方托管的公共云 API。默认 `local` 模式下，大部分接口使用名字登录签发的 SAG JWT：

```bash
curl -s http://localhost:8000/api/v1/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"name":"Developer"}'
```

从响应中复制 `access_token`，后续请求携带：

```http
Authorization: Bearer <SAG_TOKEN>
```

启用 `SAG_AUTH_MODE=password` 后，先通过 `POST /auth/register` 建立首个凭据，再使用邮箱密码登录：

```bash
curl -s http://localhost:8000/api/v1/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"email":"owner@example.com","password":"<YOUR_PASSWORD>"}'
```

#### API 地图

| 领域 | 主要路由 | 用途 |
| --- | --- | --- |
| 系统 | `GET /system/health`、`/system/ready`、`/system/capabilities` | 健康状态与当前引擎能力 |
| 身份 | `POST /auth/login`、`GET /auth/me` | 本地身份与 JWT |
| 信源 | `GET/POST /sources`、`GET/PATCH/DELETE /sources/{id}` | 信源生命周期 |
| 文档 | `/sources/{id}/documents` 与 `/documents/ingest` | 文件上传、持续文本/消息写入、重新处理、删除 |
| 检索 | `POST /search`、`POST /sources/{id}/search` | 全局或指定信源的 `vector`/`multi` 检索 |
| 图谱 | `GET /sources/{id}/entities`、`/sources/{id}/graph` | 查看 event-entity 结构 |
| Agent | `/agents`、`/threads`、`/ask` | Agent 配置、会话、SSE 运行与引用 |
| OpenAI 兼容 | `POST /openai/{agent_id}/chat/completions` | 将任意 SAG Agent 作为带引用模型调用，支持流式 |
| MCP | `/mcp/` 或 `/mcp/?source_id={id}` | 将整个知识库或单个信源开放给 MCP 宿主 |

创建信源、持续写入文本并执行检索：

```bash
BASE=http://localhost:8000/api/v1
TOKEN=<SAG_TOKEN>

SOURCE_ID=$(curl -s -X POST "$BASE/sources" \
  -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"name":"Product docs"}' | jq -r .id)

curl -s -X POST "$BASE/sources/$SOURCE_ID/documents/ingest" \
  -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"title":"SAG","text":"SAG 使用 event-entity 索引与查询时动态超边。"}'

curl -s -X POST "$BASE/sources/$SOURCE_ID/search" \
  -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"query":"SAG 如何检索知识？","strategy":"multi","top_k":5}'
```

文档写入由后台任务队列处理。在期待检索结果前，请检查返回的文档状态或对应任务是否完成。

如果自定义前端与 API 不同源，请将前端地址加入 `SAG_CORS_ORIGINS`。API 地址改变时，还要用对应的 `NEXT_PUBLIC_API_BASE` 重新构建 Web 镜像。

### PostgreSQL/pgvector 部署

以下配置使用 PostgreSQL 保存应用元数据和引擎数据，使用 pgvector 存储向量。切换配置不会自动搬迁本地数据。

```bash
cp .env.example .env
openssl rand -hex 32   # 填入 SAG_SECRET_KEY
openssl rand -hex 24   # 填入 POSTGRES_PASSWORD

docker compose -f compose.yaml -f compose.postgres.yaml config -q
docker compose -f compose.yaml -f compose.postgres.yaml up -d --build
```

服务器部署前应设置真实的 `SAG_CORS_ORIGINS` 与 `NEXT_PUBLIC_API_BASE`。升级前同时备份 `pgdata` 和 `sagdata`。
