# Elasticsearch and OceanBase trials

[中文](#中文) · [Compose commands / Compose 命令](#compose) · [API settings / API 配置](#settings) · [TLS](#tls) · [Upgrades / 升级](#upgrades)

For a separate server database for AIM metadata with DM8, openGauss or OceanBase, see [server database configuration](server-databases.md).

Use a new Compose project and disposable inputs. These backends are **experimental**. An index or storage layout change can require a clean rebuild. Changing providers does not migrate an existing library. The overlays are local examples with password sign-in. Only Web and API bind to the host, on loopback by default.

| Example | AIM metadata | Engine relations | Engine vectors | API extras |
| --- | --- | --- | --- | --- |
| PG + ES | PostgreSQL | PostgreSQL 16 | Elasticsearch 8.11.3 | `postgres,es` |
| MySQL + ES | SQLite | MySQL 8.0.39 | Elasticsearch 8.11.3 | `mysql,es` |
| OB | SQLite | OceanBase CE 4.3.5 BP6 | Same tenant | `mysql` |

The vector backend holds text and image indexes together, including each new generation built during a full reset. Original files and parsed images remain in `sagdata`. DSH local mode can connect to this API. These examples add no drivers to desktop or DSH embedded mode.

ES supports `vector`, `multi`, `multi_es_fast` and `multi_jev`. OceanBase in MySQL mode supports the same four modes **after** the API verifies version 4.3.5.1 (BP1) or later and all seven NGRAM(2) full-text indexes. JEV also needs a ranking endpoint. The OB example starts with `vector`. Earlier versions and unverified installations offer only `vector`.

On OceanBase CE 4.3.3.1 and 4.3.4.1 the engine uses exact cosine distance when it cannot create a cosine index. CE 4.3.5.0 can create cosine indexes but still needs the compatibility path for reading raw vectors. Exports and rebuilds can take longer on these versions. See the [engine's OceanBase checks](https://github.com/boyanilu/AIM-Knowledge-Engine/blob/7a3e7f0d93d5558e653419cea5fc0e7c6a682612/docs/oceanbase.md).

The first source in an empty OceanBase database can take several minutes to create while the engine builds tables and indexes. Web and DSH local mode allow five minutes for this request by default. An explicit DSH `requestTimeoutMs` overrides this limit. Allow enough time at any reverse proxy, too. If the request times out, refresh the source list before retrying. Web checks available search modes again after the first successful write in the same session. A saved strategy or an explicit choice of vector search is preserved.

## 中文

需要将平台元数据也放到服务端时，见[达梦、openGauss 和 OceanBase 配置](server-databases.md)。

请另建 Compose 项目，使用可重新导入的测试资料。Elasticsearch 和 OceanBase 仍在**试用**，索引或存储位置改变后可能需要从空库重建。切换后端不会迁移已有知识库。示例使用密码登录，仅 Web 和 API 映射宿主机端口，默认只监听本机。

上表中 PG + ES 将应用元数据和引擎关系表放在 PostgreSQL，MySQL + ES 与 OB 则将应用元数据保存在 SQLite。OB 指引擎的关系表与向量表共用一个 OceanBase 租户。文本与图片索引都保存在所选向量后端，重建全部向量时也会一同切换世代。原件和解析图片仍保存在 `sagdata`。DSH local 模式通过 API 访问，桌面端和 DSH embedded 模式不增加驱动。

ES 支持 `vector`、`multi`、`multi_es_fast` 和 `multi_jev`。OceanBase 的 MySQL 模式需确认版本达到 4.3.5.1（BP1）且全部 7 个 NGRAM(2) 全文索引通过校验，才支持这四种模式。JEV 还需配置精排服务。OB 示例默认使用 `vector`，尚未确认或版本过低时仅提供 `vector`。

实测 OceanBase CE 4.3.3.1 和 4.3.4.1 无法建立余弦索引时，引擎会精确计算余弦距离。4.3.5.0 可以建立余弦索引，读取原始向量仍需使用兼容路径。这些版本导出和重建向量可能较慢。详见[引擎的 OceanBase 检查说明](https://github.com/boyanilu/AIM-Knowledge-Engine/blob/7a3e7f0d93d5558e653419cea5fc0e7c6a682612/docs/oceanbase.md)。

OceanBase 空库首次创建信源时，引擎需要建表和索引，可能要等几分钟。Web 和 DSH 本地模式默认给这次请求 5 分钟，DSH 显式配置的 `requestTimeoutMs` 优先。使用反向代理时也请留足时间。若超时，先刷新信源列表，确认未创建再重试。首次写入成功后，Web 会在同一会话内重新检查可用的检索模式，并保留已保存的策略或用户主动选择的向量检索。

## Compose

From the repository root, create a private `.env.trial.local`. Use a separate random value for each required variable, for example the output of `openssl rand -hex 32`. Keep the file out of Git. Existing shell variables take precedence over the file.

在仓库根目录新建本机专用的 `.env.trial.local`，只填所选组合需要的变量。每项单独执行一次 `openssl rand -hex 32` 生成随机值，文件不要提交。当前终端中的同名环境变量优先。

| Example / 组合 | Required variables / 必填变量 |
| --- | --- |
| All / 全部 | `SAG_SECRET_KEY` |
| PG + ES | `POSTGRES_PASSWORD`, `ELASTIC_PASSWORD`, `AIM_ES_PASSWORD` |
| MySQL + ES | `MYSQL_ROOT_PASSWORD`, `MYSQL_PASSWORD`, `ELASTIC_PASSWORD`, `AIM_ES_PASSWORD` |
| OB | `OB_SYS_PASSWORD`, `OB_TENANT_PASSWORD` |

Choose **one** command. Check the merged configuration with `config -q` to keep secrets out of the terminal, then replace `config -q` with `up -d --build`. Reuse the same options for `ps`, `restart api` and `down`. Change the project name for each new trial and keep the original name when reopening it.

以下命令**任选一条**。先用 `config -q` 校验组合，避免打印凭据。通过后将末尾的 `config -q` 替换为 `up -d --build`。查看状态、重启 API 和停止服务时，保留相同参数，末尾分别换成 `ps`、`restart api`、`down`。新试验用新项目名，重新打开已有试验时沿用原名。

```sh
docker compose --env-file .env.trial.local -p aim-pg-es -f compose.yaml -f compose.postgres.yaml -f compose.elasticsearch.yaml config -q
docker compose --env-file .env.trial.local -p aim-mysql-es -f compose.yaml -f compose.elasticsearch.yaml -f compose.mysql.yaml config -q
docker compose --env-file .env.trial.local -p aim-ob -f compose.yaml -f compose.oceanbase.yaml config -q
```

- **ES** · [Elasticsearch](../compose.elasticsearch.yaml) creates a local TLS certificate and an `aim` user scoped to AIM indices. `es-certs` and `es-user` should exit with code 0. Only the public CA and the `aim` credentials go to the API. [PG](../compose.postgres.yaml) and [MySQL](../compose.mysql.yaml) use different overlays. Preserve their order above.
- **OB** · The [mini example](../compose.oceanbase.yaml) uses `root@aim` in a dedicated tenant and its `test` database. Reserve at least two cores and 8 GB for the [OceanBase container host](https://hub.docker.com/r/oceanbase/oceanbase-ce), plus capacity for the API and Web. First boot can take several minutes. Use a dedicated application account for any shared installation.
- **Check** · Open <http://localhost:3000>, create the first account and configure the models. Import a short Markdown file containing a unique phrase. When processing finishes, search for the phrase, restart the API and repeat. Remove this test source and check that the same query no longer finds it. A healthy API alone does not test engine storage.

ES 的两个初始化容器正常结束时退出码为 0。API 只挂载公开 CA 并使用限定索引范围的 `aim` 账号。请保留上述文件顺序。OB 示例使用专用租户的 `root@aim` 和 `test` 库，共享环境应改用独立应用账号。为 OB 预留至少两核和 8 GB 内存，另加 API 与 Web 所需资源。首次启动可能需要几分钟。

打开 <http://localhost:3000>，注册首个账号并配置模型。导入带有唯一短语的 Markdown，等待处理完成后检索。重启 API 再检索一次，删除测试信源后确认不再命中。仅检查 API 存活无法验证引擎。

### Search checks / 检索检查

After the first import, check `search_strategies` and `search_strategies_disabled` on `GET /api/v1/system/capabilities`. Reading capabilities does not create tables. A fresh OB database can therefore report only `vector` until the engine initializes its schema. Choose an available mode in Settings. A saved strategy takes precedence over `SAG_SEARCH_STRATEGY` even after you recreate the API container. The ES examples default to `multi_es_fast`. An unavailable `multi_jev` request returns an error.

第一次导入后，查看 `GET /api/v1/system/capabilities` 返回的 `search_strategies` 与 `search_strategies_disabled`。查询能力不会建表，因此新 OB 库在引擎初始化结构前可能只显示 `vector`。请在设置页选择已启用的策略。重新创建 API 容器后，已保存的策略仍优先于 `SAG_SEARCH_STRATEGY`。ES 示例默认使用 `multi_es_fast`。显式请求不可用的 `multi_jev` 会报错。

For OB, check `SELECT OB_VERSION()`, `SHOW INDEX` and `SHOW CREATE TABLE` in the **active vector database**. Each field below needs its own visible, available `FULLTEXT` index with `WITH PARSER NGRAM` and `ngram_token_size=2`. Single Chinese characters may have no lexical hits.

可在 OB **当前向量库**中用 `SELECT OB_VERSION()`、`SHOW INDEX` 和 `SHOW CREATE TABLE` 复核。下列每一列都要有独立、可见、可用的 `FULLTEXT` 索引，分词器为 `NGRAM`，`ngram_token_size=2`。单个汉字可能无法得到词法命中。

| Table / 表 | Indexed fields / 索引列 |
| --- | --- |
| `entity_vectors` | `name`, `normalized_name` |
| `event_vectors_wide` | `title`, `summary`, `content` |
| `source_chunks` | `heading`, `content` |

## Settings

For existing services, set these variables on the **API process**. In Compose, pass them under `api.environment` in your own overlay and mount certificates read-only. Merely editing the interpolation file does not replace values fixed in the examples. For a native API install, run `uv sync --frozen` in `apps/api` with one `--extra` per group in the first table, for example `--extra mysql --extra es`. In Docker, use the comma-separated list as the `SAG_API_EXTRAS` build argument.

连接已有服务时，把变量传给 **API 进程**。使用 Compose 时在自定义覆盖文件的 `api.environment` 中明确传入，只读挂载证书。示例中写死的值不会因修改环境文件而变化。原生安装在 `apps/api` 下执行 `uv sync --frozen`，按首表每个依赖组各传一个 `--extra`，如 `--extra mysql --extra es`。Docker 用逗号分隔的 `SAG_API_EXTRAS` 构建参数。

Docker exports the selected API dependencies from `apps/api/uv.lock` and verifies their hashes during installation. Keep the lock file in the build context. If the project metadata changes, run `uv lock` in `apps/api` and review the changes before rebuilding. The export fails if the lock is stale or an extra is unknown.

Docker 从 `apps/api/uv.lock` 导出所选 API 依赖，安装时校验哈希。构建上下文需包含锁文件。项目依赖变更后，在 `apps/api` 下执行 `uv lock` 并检查变更。锁文件与依赖声明不一致或依赖组名称有误时，构建会在导出阶段失败。

| API variable / 变量 | Value / 取值 |
| --- | --- |
| `SAG_DATABASE_URL` | AIM metadata only / 仅用于平台元数据 |
| `SAG_SAG_RELATIONAL_PROVIDER` | `postgres`, `mysql`, `oceanbase` |
| `SAG_SAG_VECTOR_PROVIDER` | `es`, `oceanbase` |
| `SAG_SAG_PG_*`, `SAG_SAG_MYSQL_*`, `SAG_SAG_OCEANBASE_*` | `HOST`, `PORT`, `USER`, `PASSWORD`, `DATABASE` · default ports / 默认端口 5432, 3306, 2881 |
| `SAG_SAG_OCEANBASE_VECTOR_*` | Same five fields for a separate vector store / 向量库分开部署时填写同样五项 |
| `SAG_SAG_MYSQL_TLS` | MySQL relational TLS JSON / MySQL 关系库 TLS 配置 |
| `SAG_SAG_OCEANBASE_TLS` | OceanBase relational TLS JSON / OceanBase 关系库 TLS 配置 |
| `SAG_SAG_OCEANBASE_VECTOR_TLS` | OceanBase vector TLS JSON / OceanBase 向量库 TLS 配置 |
| `SAG_SAG_ES_HOSTS` | Comma-separated HTTPS URLs / 用英文逗号分隔的 HTTPS 地址 |
| `SAG_SAG_ES_USERNAME`, `SAG_SAG_ES_PASSWORD` | Supply together / 成对配置 |
| `SAG_SAG_ES_VERIFY_CERTS`, `SAG_SAG_ES_CA_CERTS` | `true`, CA file inside the API container / API 容器内的 CA 文件路径 |
| `SAG_SAG_ES_CLIENT_CERT`, `SAG_SAG_ES_CLIENT_KEY` | Pair for mutual TLS / 双向 TLS 证书和私钥 |

Use dedicated SQL storage and a dedicated ES cluster. A full vector rebuild needs permission to create and retire `aim_vectors_*` databases on OB or generation indexes on ES. The ES role includes `document_images` and the `document_image_generations` alias.

请使用独立的 ES 集群和数据库。全量向量重建需要在 OB 创建和清理 `aim_vectors_*` 世代库或在 ES 创建和清理世代索引的权限。ES 角色还需覆盖 `document_images` 和 `document_image_generations` 别名。

Set all five MySQL connection fields together. Setting any one disables fallback to the legacy `SAG_SAG_PG_*` fields. Legacy MySQL configurations retain an explicit port, including 5432, and default to 3306 if omitted. The fallback is disabled when pgvector uses the PostgreSQL settings. OceanBase always uses its own settings.

MySQL 的五项连接参数请一起填写。只要设置了其中一项，就不再沿用旧的 `SAG_SAG_PG_*` 连接参数。旧 MySQL 配置会保留显式填写的端口，包括 5432，未填写时使用 3306。向量后端选用 pgvector 时，MySQL 不会借用 PostgreSQL 配置。OceanBase 始终使用独立配置。

Before OceanBase 4.3.5 BP3, check the tenant’s [vector index memory settings](https://docs.oceanbase.com/oceanbase-database/V4.3.5-vector-search-store-vector-embeddings) before using HNSW. 早于 4.3.5 BP3 的 OceanBase 租户需手动配置 `ob_vector_memory_limit_percentage` 才能建立 HNSW 索引。

## TLS

ES credentials, custom CAs and client certificates require verified HTTPS on every node. The ES overlay already configures server authentication. The local SQL examples assume a trusted private network and leave SQL TLS unset. To require TLS on MySQL or OB, configure the server first and mount the CA and any client files read-only in the API container. The overlays pass through the corresponding JSON variables from `.env.trial.local`. Use only the lines for your deployment.

ES 使用凭据、自定义 CA 或客户端证书时，所有节点均需启用 HTTPS 及证书验证。ES 示例已启用服务端认证。SQL 示例仅用于可信私网，默认不要求 TLS。为 MySQL 或 OB 启用 TLS 时，请先配置服务端，在 API 容器中只读挂载 CA 及所需客户端文件。覆盖文件会传入 `.env.trial.local` 中对应的 JSON 变量，按需选用下列配置。

```dotenv
SAG_SAG_MYSQL_TLS='{"mode":"verify-full","ca_file":"/etc/aim/mysql-ca.pem"}'
SAG_SAG_OCEANBASE_TLS='{"ca_file":"/etc/aim/ob-ca.pem"}'
SAG_SAG_OCEANBASE_VECTOR_TLS='{"ca_file":"/etc/aim/ob-vector-ca.pem","client_cert_file":"/etc/aim/client.pem","client_key_file":"/etc/aim/client.key"}'
```

An object defaults to `verify-full`, which checks the server certificate and hostname. `verify-ca` checks only the certificate chain. `require` provides encryption alone. Supply `client_cert_file` and `client_key_file` together. OB vectors inherit the relational password and TLS when host, port and user match. If any differ, supply `SAG_SAG_OCEANBASE_VECTOR_PASSWORD` and, when relational TLS is enabled, `SAG_SAG_OCEANBASE_VECTOR_TLS`.

提供 JSON 对象时，默认 `verify-full` 校验证书和主机名。`verify-ca` 仅校验证书链，`require` 仅加密。双向认证需成对提供 `client_cert_file` 和 `client_key_file`。OB 向量库的主机、端口和用户名都相同时，默认复用关系库密码和 TLS。任一项不同时请单独填写 `SAG_SAG_OCEANBASE_VECTOR_PASSWORD`，若关系库已启用 TLS，还需单独填写 `SAG_SAG_OCEANBASE_VECTOR_TLS`。

## Upgrades

Stop all processes sharing the old indexes and [back up the installation](#backups--备份与恢复) first. Chinese lexical hits and ranking may change. Keep the previous version and its data together for rollback.

升级前停止共享旧索引的进程，按下节说明备份，保留旧版本和配套数据以便回退。中文词法命中和排序可能改变。

- **MySQL 8** · Old timeline expression indexes can cause error 3751 when an event has no start time. The engine retains existing indexes. Follow the [read-only checks and migration steps](https://github.com/boyanilu/AIM-Knowledge-Engine/blob/7a3e7f0d93d5558e653419cea5fc0e7c6a682612/docs/aim-compatibility.md#legacy-mysql-graph-indexes) on a copy before upgrading. 旧时间线表达式索引可能导致开始时间为空的事件写入时报错 3751。引擎会保留已有索引，升级前请在副本上核对索引定义并验证写入。
- **LanceDB** · On first lexical use of each text column, LanceDB 0.34.0+ replaces the old full-text index with ICU. The first query may take longer. Embeddings are reused. 本地库按列首次检索时自动换用 ICU 分词，首次查询可能较慢，无需重新计算向量。
- **ES** · Consecutive Chinese characters use `cjk`. Single characters, English and model identifiers use a `standard` subfield. Budget space for both. Old mappings missing either field fail validation. ES 对连续汉字使用 `cjk`，单字、英文及型号使用 `standard` 子字段，需为双份倒排索引预留空间。旧映射缺少其中之一会导致校验失败。
- **OB** · On supported releases, old tables with missing or incompatible full-text indexes can fail schema initialization even if `vector` is selected. 支持全文检索的版本遇到缺失或不兼容的旧索引时，表结构校验可能失败，选择 `vector` 也无法绕过。

For incompatible ES or OB trials, create an empty project with a new Compose name and reimport the originals. Keep the old project stopped. There is no automatic mapping upgrade or import of legacy local image vectors into ES or OB. Rebuilding can incur model charges. Verify text, image retrieval and source counts before switching.

ES 或 OB 旧试用库不兼容时，请保留已停止的旧项目，用新的 Compose 项目名从空库重新导入原件。系统不会自动改写旧映射，也不会把本地旧图片向量自动复制到 ES 或 OB。重建可能产生模型费用，切换前请核对正文、图片检索和信源数量。

## Backups / 备份与恢复

1. Let jobs finish. Stop the API and other writers, keeping databases available. Save the release, Compose options, environment file and encryption keys securely. Copy the whole `sagdata` volume, including SQLite where used.
2. During the same pause, pair a [PostgreSQL dump](https://www.postgresql.org/docs/16/app-pgdump.html) or [MySQL dump](https://dev.mysql.com/doc/refman/8.0/en/mysqldump.html) with an ES snapshot. Configure an off-cluster [snapshot repository](https://www.elastic.co/guide/en/elasticsearch/reference/8.11/snapshot-restore.html) separately. Include base text and image indexes, aliases and every `aim_vectors_*` generation. Copying `esdata` cannot replace a snapshot. Save TLS files separately.
3. For OB, [back up the tenant](https://docs.oceanbase.com/oceanbase-database/V4.3.5-physical-backup-restore-overview) in the same window. Include the base database and all generation databases, including any separate vector tenant. Keep both `obdata` and `obcluster` for restarts.
4. The overlays do not schedule backups. The API metadata points to the active generation, so restoring only `sagdata` or the newest vector index can leave the library inconsistent. Restore matching backups and credentials in an isolated project. Check files, text and image retrieval and source counts before reopening writes. Avoid `down -v` on the old project.

等待任务结束，停止 API 和其他写入进程，保持数据库运行。安全保存版本、启动参数、配置及加密密钥。完整备份 `sagdata`，其中可能含有 SQLite。停写期间同时备份 PostgreSQL 或 MySQL，并为 ES 单独配置集群外快照仓库，快照需覆盖初始文本与图片索引、别名和全部 `aim_vectors_*` 世代。复制 `esdata` 不能代替快照，TLS 文件需另存。OB 需同时备份整个租户、初始库、各世代库及单独部署的向量租户，重启时保留 `obdata` 和 `obcluster`。

示例未配置定时备份。平台元数据记录当前向量世代，单独恢复 `sagdata` 或最新索引可能导致数据不一致。先在隔离项目中恢复同一批备份和凭据，核对原件、文本及图片检索结果和信源数量后再开放写入。不要在旧项目上执行 `down -v`。
