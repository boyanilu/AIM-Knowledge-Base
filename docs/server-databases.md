# 服务端数据库配置

AIM 默认使用 SQLite 和 LanceDB。下列组合支持把平台元数据与引擎关系表都放在服务端，原件、解析文件和工作目录仍需持久存储。一个 API 实例选择一行。并行部署时，每个实例使用自己的库、目录和端口。

| 组合 | 平台元数据 | 引擎关系表 | 文本与图片向量 | API 依赖组 |
| --- | --- | --- | --- | --- |
| 达梦 | 独立元数据模式 | 独立引擎模式 | 本地 LanceDB | `dm` |
| openGauss | 独立 PG 兼容库 | 另一 PG 兼容库 | 本地 LanceDB | `opengauss` |
| OceanBase CE | MySQL 租户内的元数据库 | 同租户内的引擎库 | 本地 LanceDB | `mysql` |
| OceanBase CE | MySQL 租户内的元数据库 | 同租户内的引擎库 | 引擎库的原生向量表 | `mysql` |

每套产品版本都需要自己的一对库。先使用空库和空目录试用。改配置不会迁移原有数据。保留原模型、兼容的输入版本以及索引维度，才能复用已有向量。

## 安装

在 `apps/api` 运行 `uv sync --frozen --python 3.12 --extra dm --extra opengauss --extra mysql` 可同时安装三套驱动。只安装一套时保留对应的 `--extra`。开发环境同时加 `--extra dev`。再次同步时带上仍要使用的全部依赖组。使用 API Dockerfile 构建时，构建参数 `SAG_API_EXTRAS` 接受以逗号分隔的组名。

先按[开发环境说明](../CONTRIBUTING.md#environment)准备依赖。API 和 DSH 内嵌运行时通过 `uv.lock` 锁定 [aimlab-sag 0.1.5](https://pypi.org/project/aimlab-sag/0.1.5/) 的版本和安装包校验值。达梦需要适用于当前系统和 Python 的原生驱动，安装第三方组件前按实际用途核对许可。

在精简版 Linux 系统中，达梦驱动可能在导入成功后首次连接时报 `-70089`。请核对动态链接器能否找到 `libcrypto.so` 和 `libssl.so`。本项目的 Debian API 镜像在启用 `dm` 时会安装 `libssl-dev` 以提供这两个链接。单独运行 API 或 DSH 内嵌引擎时也需要满足这一条件。

## API 配置

将下列一组变量放在 API 进程的私有环境或工作目录的 `.env`。值均为示例，请替换主机、账户、端口和口令。URL 中的用户名和口令须按 URL 编码，例如 `@` 写成 `%40`。单独的密码变量使用原值。不要把口令提交到仓库或放进前端变量。

常规 API 还要指定独立的 `SAG_DATA_DIR`、`SAG_UPLOAD_DIR` 和 `SAG_SECRET_KEY`。面向多人使用时配置 `SAG_AUTH_MODE=password`。独立版本由启动器管理目录和实例密钥。容器内的 `127.0.0.1` 指向容器本身，连接同网络的数据库时改用其服务名。

### 达梦 DM8 和 LanceDB

引擎 0.1.4 修正了达梦登录超时的单位。应用默认允许登录等待 10 秒，对应 [dmPython 的 `login_timeout`](https://eco.dameng.com/document/dm/zh-cn/pm/dmpython-interface) 取值 10000 毫秒。若仍遇到 `-70019`，请确认实际安装的引擎版本，结合连接日志检查网络和服务器负载。此参数只控制登录，不会重试业务 SQL。

API 在达梦知识库连接池中按需建立并最多保留 10 个连接。此前最多保留 5 个，另外 5 个在高峰过后关闭。两种设置的峰值都为 10。同一 API 进程内，引擎运行配置匹配的信源共享连接池，元数据库使用独立连接池。为多个 API 进程或独立实例分配会话额度时，请分别计算各连接池的开销。

使用区分大小写、UTF-8 的实例和两个独立普通用户。用户要能连接和管理自己模式内的表、索引、序列等对象。连接时会检查当前模式。未指定引擎模式时使用引擎用户名。通用 TLS 变量不适用于达梦，请使用达梦客户端的 SSL 配置。

```dotenv
SAG_DATABASE_URL=dm+dmAsync://AIM_META:replace_me@127.0.0.1:5236/AIM_META
SAG_SAG_RELATIONAL_PROVIDER=dm
SAG_SAG_DM_HOST=127.0.0.1
SAG_SAG_DM_PORT=5236
SAG_SAG_DM_USER=AIM_KB
SAG_SAG_DM_PASSWORD=replace_me
SAG_SAG_DM_DATABASE=AIM_KB
SAG_SAG_VECTOR_PROVIDER=lancedb
```

### openGauss 和 LanceDB

使用 openGauss 的 PG 兼容模式。创建两个 UTF-8 数据库，均在建库时设置 `DBCOMPATIBILITY = 'PG'`。为应用用户提供独立的可写默认模式。服务端类型或兼容模式不符时连接会失败。以下配置适用于 openGauss，未覆盖华为云 GaussDB 产品。

```dotenv
SAG_DATABASE_URL=opengauss+async_gaussdb://aim:replace_me@127.0.0.1:5432/aim_meta
SAG_SAG_RELATIONAL_PROVIDER=opengauss
SAG_SAG_OPENGAUSS_HOST=127.0.0.1
SAG_SAG_OPENGAUSS_PORT=5432
SAG_SAG_OPENGAUSS_USER=aim
SAG_SAG_OPENGAUSS_PASSWORD=replace_me
SAG_SAG_OPENGAUSS_DATABASE=aim_kb
SAG_SAG_VECTOR_PROVIDER=lancedb
```

### OceanBase CE 和 LanceDB

使用 MySQL 模式租户，为元数据和引擎分别新建一个空库，字符集和排序规则为 `utf8mb4` 与 `utf8mb4_bin`。用与原生向量方案不同的库名和工作目录。

```dotenv
SAG_DATABASE_URL=oceanbase+aiomysql://aim%40tenant:replace_me@127.0.0.1:2881/aim_local_meta
SAG_SAG_RELATIONAL_PROVIDER=oceanbase
SAG_SAG_OCEANBASE_HOST=127.0.0.1
SAG_SAG_OCEANBASE_PORT=2881
SAG_SAG_OCEANBASE_USER=aim@tenant
SAG_SAG_OCEANBASE_PASSWORD=replace_me
SAG_SAG_OCEANBASE_DATABASE=aim_local_kb
SAG_SAG_VECTOR_PROVIDER=lancedb
```

OceanBase 保存元数据和引擎关系表。LanceDB 在 API 的引擎目录内保存文本、图片向量和全文索引。请为 `lancedb` 和 `vector-generations` 目录预留持久存储，备份时保留完整引擎目录和对应数据库。此配置无需设置 OceanBase 原生向量参数，也不依赖下节的 NGRAM(2) 全文索引。JEV 仍需启用该功能并配置精排服务。

若要从原生向量方案迁移，先在原实例导出知识包，再向新的独立实例导入并核对信源和检索结果。修改变量不会把向量转存到本地。两个方案都要保留自己的数据库、工作目录和版本标记。

### OceanBase CE 和原生向量

使用 MySQL 模式租户，两个数据库均使用 `utf8mb4` 和 `utf8mb4_bin`。向量默认沿用引擎关系库连接。为获得完整混合检索能力，请使用支持 NGRAM(2) 全文索引和 `LOB_INROW_THRESHOLD=16384` 的版本。引擎会检查 OceanBase 版本和七个全文索引。详见[能力检查与备份](engine-backends.md#中文)。

```dotenv
SAG_DATABASE_URL=oceanbase+aiomysql://aim%40tenant:replace_me@127.0.0.1:2881/aim_meta
SAG_SAG_RELATIONAL_PROVIDER=oceanbase
SAG_SAG_OCEANBASE_HOST=127.0.0.1
SAG_SAG_OCEANBASE_PORT=2881
SAG_SAG_OCEANBASE_USER=aim@tenant
SAG_SAG_OCEANBASE_PASSWORD=replace_me
SAG_SAG_OCEANBASE_DATABASE=aim_kb
SAG_SAG_VECTOR_PROVIDER=oceanbase
SAG_SAG_OCEANBASE_VECTOR_INDEX_TYPE=exact
```

- 小规格试用可选 `exact`，用原生向量列做精确余弦检索并跳过 HNSW 建索引。默认值 `hnsw` 用于资源足够的租户。带发布范围等过滤条件时仍使用精确计算。切换参数会保留已有索引。
- 新建向量表会为事件、实体编号建立前缀索引，比较时检查完整编号。旧表的物理布局不变。要使用新布局，请在独立目标中重建向量。全量重建还需要创建和清理 `aim_vectors_*` 世代库的权限，并为新旧世代同时保留空间。
- 首次创建表和索引可能需要数分钟。核对 `GET /api/v1/system/capabilities` 中的 `search_strategies` 和 `search_strategies_disabled`。JEV 还需要当前版本启用该功能并配置可用的精排服务。评测时核对实际执行的策略和回退状态。

openGauss 和 OceanBase 的元数据库与引擎连接分别设置 TLS。按目标替换证书路径，并使用与证书匹配的主机名。可选配置示例为 `SAG_DATABASE_TLS={"mode":"verify-full","ca_file":"/etc/aim/meta-ca.pem"}`。引擎使用对应的 `SAG_SAG_OPENGAUSS_TLS` 或 `SAG_SAG_OCEANBASE_TLS`。独立部署 OceanBase 向量库时，另见[分离连接选项](engine-backends.md#settings)。

## 多信源检索

全局搜索使用 `vector` 或 `multi_es_fast` 时，原文与事件可在单次请求内复用同一适配器、模型连接和查询原文生成的有效向量。`multi_es_fast` 还支持在同一请求的多个信源之间复用向量。图片通道单独生成向量。不同信源仍分别应用可见范围和检索条件。请求结束时清空本次复用的向量。

跨多个信源检索时，`SAG_SEARCH_SOURCE_CONCURRENCY` 控制同时查询的信源数量，默认值为 4。经常同时检索 5 个信源时，可以对比 4 和 5，避免多等一轮。先核对连接池、租户负载和可用内存。在相同查询集上比较中位数、P95、超时和结果顺序，无需调低召回数量。

使用 OceanBase 的 `multi_es_fast` 搜索多个信源时，同一请求内已进入检索的信源可以合并实体名称全文查询。各信源仍单独过滤、打分和截取结果。并发名额用满后立即发起查询，未满时最多等待 50 毫秒。单个信源、不同数据库连接或额外过滤条件沿用逐源查询。

批量导入后，两个 OceanBase 方案的图谱查询都可能受关系表的存储状态影响。比较性能前先确认导入已结束，记录租户的[合并与转储](https://www.oceanbase.com/docs/common-oceanbase-database-cn-1000000002017010)状态，在相同负载下复测。存储合并由数据库管理员按维护计划安排，应用不会自动触发。

批量导入 OceanBase 时，请留意测试租户的写入限速和转储进度。如果出现 4012 超时，先核查 MemStore、磁盘余量和慢语句。请管理员确认写入压力缓解后再恢复导入。如果返回 4184，请核对数据盘用量和合并时的临时空间。[OceanBase 数据盘说明](https://www.oceanbase.com/en/knowledge-base/oceanbase-database-20000000059)介绍了容量设置和调整限制。建表中断后先比对表、列和索引，修复不完整的结构或恢复一致备份。引擎不会自动改写已有表的定义。可参考[引擎的检查步骤](https://github.com/boyanilu/AIM-Knowledge-Engine/blob/v0.1.5/docs/oceanbase.md#bulk-imports-on-small-tenants)。

引擎 0.1.5 导出知识包时，先找出当前文档已发布事件关联的实体编号，再按编号去重并读取实体。多个事件引用同一实体时，实体只导出一次，所有可见关联仍分别保留。此改动不需要重建向量索引。批量导入后若在导出阶段遇到 4012，请先核对引擎版本、查询耗时、表统计信息和主机负载。恢复任务后，重新校验知识包内的文档、实体、关联和原件。

首次检索还包含信源引擎的初始化。API 在后台按信源更新时间从近到远预热，默认 `SAG_ENGINE_WARMUP_COUNT=4`。启动后需要立即承接多个查询时，可以在预热完成后再放量。预热数量建议不超过缓存容量 `SAG_ENGINE_CACHE_SIZE`（默认 16）。`SAG_SEARCH_SOURCE_TIMEOUT` 默认 12 秒，按单信源计算，完整请求还要花时间组装图谱和引用。

比较检索结果时固定信源范围、策略和 `top_k`。搜索页默认请求 12 条，首次加载更多时改为 24 条。快速检索会按请求数量调整候选范围并重新排序。有事件时默认展示图谱，切到列表后按相关性展示事件。对照时分别记录目标片段在原文列表中的名次、事件命中、图片结果和首屏耗时。检查 `stats.partial`、`stats.fallback_used` 和各信源状态，单独统计部分结果与回退。

还可以使用[项目评估脚本](../apps/api/scripts/eval_retrieval.py)比较同一策略的原始召回和应用重排。先确认环境指向隔离副本，准备包含 `id`、`query` 和 `expected_chunk_ids` 的 YAML 列表，另存为 `queries.yaml`。导入后如果编号改变，按原件和片段内容重新对应。为避免在 `@10` 指标中只统计默认返回的 8 条，测前十时将 `SAG_SEARCH_TOP_K` 设为 `10`。在 `apps/api` 运行 `uv run --no-sync python scripts/eval_retrieval.py --fixture queries.yaml --strategies multi_es_fast --mode both --judge off --out results.json`。脚本的 `raw` 模式直接查询引擎，可能召回当前文档发布范围之外的片段。核对用户实际可见的结果时查看 `full` 模式。评估会使用配置的嵌入服务，报告含片段编号与运行信息，请按测试数据的权限保存。

## 独立版本

在仓库根目录运行开发启动器，显式传入 `--server-storage`。每个后端使用不同的 `--data-home`，启动器会在其下追加版本 ID。省略该路径时服务端模式默认在 `.data/server-editions`，本地模式在 `.data/editions`。

以版本 `b` 为例，在新的空目录 `D:/aim-trial/dm/b` 下创建两个独立的 UTF-8 文件。第一个是 `.edition`，内容仅为 `b`。第二个是 `.env`，包含上面的达梦配置和本版模型设置。不要使用已有本地库目录。准备好 Web 依赖后运行

```powershell
node scripts/edition.mjs dev b --server-storage --data-home D:/aim-trial/dm --api-port 18201 --web-port 18301
```

可以附加 `--dsh` 或 `--desktop` 使用对应的开发客户端。通过启动器调用 `env`、`aimkb` 或 `dsh-kg` 时传入相同的版本、目录和端口。启动器清除继承的数据库设置，API 从本版 `.env` 读取凭据。开发启动器使用源码环境中的可选驱动。默认分发的桌面安装包仍使用本地配置。

首次启动会在目录写入 `.server-storage`，并在两套空库中记录目录标识、版本和用途。独立版本拒绝接管已有业务表但缺少标记的数据库，也会拒绝跨版本、跨用途或混用本地库。使用 OceanBase 原生向量时，基础向量和引擎关系表须使用同一连接目标。使用 LanceDB 时，向量存储在本版引擎目录。独立版本会拒绝在同一目录中切换这两种配置。后续启动保留目录标记，勿复制同一目录并同时运行多个写入实例。

## 验证与切换

1. 在隔离的新实例中创建信源，导入带中文、图片和引用的样本。检查任务完成状态、权限、向量维度、图谱、命中片段、原文定位、重启后读取和删除。对启用 PCD 的版本再验证精确条件、排序、分页和引用。
2. 使用受支持的导出、导入流程复制信源。先看导入预检列出的可复用和需要重建的向量数。旧知识包即使模型名称和维度相同，也可能因为嵌入输入或格式版本不同而需要重建。保留所需的原件和图片，按预检结果准备服务容量。复用向量时也要保证嵌入服务可用，导入后会发起一次测试检索。对需要保留的用户、历史对话、任务和系统配置逐项核对。知识包只覆盖其声明的内容。存储切换不会自动复制这些平台记录。
3. 切换前暂停写入，同步备份平台元数据、引擎关系表、向量和图片索引的全部世代、原件、工作目录、标记和私有配置。先在副本中演练恢复。回滚时停止新服务，恢复同一时间点的整套数据、配置、依赖和代码。
4. 集成测试仅指向可丢弃的回环地址。平台测试读取 `SAG_E2E_METADATA_URL`。引擎测试读取 `SAG_E2E_ENGINE_BACKENDS`（单选 `dm`、`opengauss` 或 `oceanbase`）、`SAG_E2E_ENGINE_DATABASE`、`SAG_E2E_ENGINE_USER`、`SAG_E2E_ENGINE_PASSWORD` 和对应的 `SAG_E2E_DM_PORT`、`SAG_E2E_OPENGAUSS_PORT` 或 `SAG_E2E_OCEANBASE_PORT`。OceanBase 默认测试原生向量。另选一个空的测试库并设 `SAG_E2E_OCEANBASE_VECTOR_PROVIDER=lancedb` 可测试本地索引。在 `apps/api` 运行 `uv run --no-sync python -m pytest -q tests/integration/test_metadata_backends.py tests/integration/test_engine_backends.py`。测试会创建对象并写入、删除测试记录。
