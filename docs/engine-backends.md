# Elasticsearch and OceanBase trials

[中文](#中文) · [Compose commands / Compose 命令](#compose) · [API settings / API 配置](#settings)

Use a new Compose project and disposable inputs. These backends are **experimental**. An index or storage layout change can require a clean rebuild. Changing providers does not migrate an existing library. The overlays are local examples with password sign-in. Only Web and API bind to the host, on loopback by default.

| Example | AIM metadata | Engine relations | Engine vectors | API extras |
| --- | --- | --- | --- | --- |
| PG + ES | PostgreSQL | PostgreSQL 16 | Elasticsearch 8.11.3 | `postgres,es` |
| MySQL + ES | SQLite | MySQL 8.0.39 | Elasticsearch 8.11.3 | `mysql,es` |
| OB | SQLite | OceanBase CE 4.3.5 BP6 | Same tenant | `mysql` |

**OceanBase requires the engine schema fix.** The currently pinned 0.0.2 engine can reject valid OceanBase tables during initialization. The example and manual workflow are for integration testing until the platform upgrades its pin. See [Engine PR #6](https://github.com/boyanilu/AIM-Knowledge-Engine/pull/6).

Elasticsearch supports `vector`, `multi`, `multi_es_fast` and `multi_jev`. JEV also needs its ranking endpoint. Use `vector` with the OceanBase example. Check `search_strategies` and `search_strategies_disabled` on `GET /api/v1/system/capabilities` before changing modes. The API stores original files and the local image index in `sagdata`. DSH local mode can connect to this API. These examples add no drivers to desktop or DSH embedded mode.

## 中文

**OceanBase 需要先升级引擎。** 当前锁定的 0.0.2 可能在初始化时误判 OceanBase 表结构。平台更新依赖前，OceanBase 示例和手动工作流仅用于联调。详见[引擎 PR #6](https://github.com/boyanilu/AIM-Knowledge-Engine/pull/6)。

请另建 Compose 项目，使用可重新导入的测试资料。Elasticsearch 和 OceanBase 仍在**试用**，索引或存储位置改变后可能需要从空库重建。切换后端不会迁移已有知识库。示例使用密码登录，仅 Web 和 API 映射宿主机端口，默认只监听本机。

上表中 PG + ES 将应用元数据和引擎关系表放在 PostgreSQL，MySQL + ES 与 OB 则将应用元数据保存在 SQLite。OB 仅指引擎的关系表与向量表共用一个 OceanBase 租户。三个示例都要保留 `sagdata` 中的原始文件和本地图片索引。DSH local 模式通过 API 访问，桌面端和 DSH embedded 模式不增加驱动。

ES 支持 `vector`、`multi`、`multi_es_fast` 和 `multi_jev`，JEV 还需配置精排服务。OceanBase 示例使用 `vector`。切换策略前先查看 `GET /api/v1/system/capabilities` 返回的 `search_strategies` 和 `search_strategies_disabled`。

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

## Settings

For existing services, set these variables on the **API process**. In Compose, pass them under `api.environment` in your own overlay and mount certificates read-only. Merely editing the interpolation file does not replace values fixed in the examples. For a native API install, run `uv sync --frozen` in `apps/api` with one `--extra` per group in the first table, for example `--extra mysql --extra es`. In Docker, use the comma-separated list as the `SAG_API_EXTRAS` build argument.

连接已有服务时，把变量传给 **API 进程**。使用 Compose 时在自定义覆盖文件的 `api.environment` 中明确传入，只读挂载证书。示例中写死的值不会因修改环境文件而变化。原生安装在 `apps/api` 下执行 `uv sync --frozen`，按首表每个依赖组各传一个 `--extra`，如 `--extra mysql --extra es`。Docker 用逗号分隔的 `SAG_API_EXTRAS` 构建参数。

| API variable / 变量 | Value / 取值 |
| --- | --- |
| `SAG_DATABASE_URL` | AIM metadata only / 仅用于平台元数据 |
| `SAG_SAG_RELATIONAL_PROVIDER` | `postgres`, `mysql`, `oceanbase` |
| `SAG_SAG_VECTOR_PROVIDER` | `es`, `oceanbase` |
| `SAG_SAG_PG_*`, `SAG_SAG_MYSQL_*`, `SAG_SAG_OCEANBASE_*` | `HOST`, `PORT`, `USER`, `PASSWORD`, `DATABASE` · default ports / 默认端口 5432, 3306, 2881 |
| `SAG_SAG_OCEANBASE_VECTOR_*` | Same five fields for a separate vector store / 向量库分开部署时填写同样五项 |
| `SAG_SAG_ES_HOSTS` | Comma-separated HTTPS URLs / 用英文逗号分隔的 HTTPS 地址 |
| `SAG_SAG_ES_USERNAME`, `SAG_SAG_ES_PASSWORD` | Supply together / 成对配置 |
| `SAG_SAG_ES_VERIFY_CERTS`, `SAG_SAG_ES_CA_CERTS` | `true`, CA file inside the API container / API 容器内的 CA 文件路径 |
| `SAG_SAG_ES_CLIENT_CERT`, `SAG_SAG_ES_CLIENT_KEY` | Pair for mutual TLS / 双向 TLS 证书和私钥 |

Use a dedicated ES cluster and dedicated SQL storage for these trials. Keep database connections on a trusted private network. ES credentials and custom certificates require HTTPS with verification enabled. For OceanBase, the vector store inherits the relational connection by default. A different host, port or user requires its own password. OceanBase ignores the legacy PostgreSQL variables. Configure the MySQL group explicitly to avoid the old PostgreSQL fallback.

请使用独立的 ES 集群和数据库，数据库连接仅限可信私网。使用 ES 凭据或自定义证书时，必须启用 HTTPS 及证书验证。OceanBase 向量库默认沿用关系库连接，主机、端口或用户名变化时需单独提供密码。OceanBase 不再读取旧的 PostgreSQL 配置。MySQL 应明确填写自己的整组变量，避免沿用旧配置。

Before OceanBase 4.3.5 BP3, check the tenant’s [vector index memory settings](https://docs.oceanbase.com/oceanbase-database/V4.3.5-vector-search-store-vector-embeddings) before using HNSW. 早于 4.3.5 BP3 的 OceanBase 租户需手动配置 `ob_vector_memory_limit_percentage` 才能建立 HNSW 索引。

## Backups / 备份与恢复

1. Let jobs finish. Stop the API and other writers, keeping databases available. Save the release, Compose options, environment file and encryption keys securely. Copy the whole `sagdata` volume, including SQLite where used.
2. Back up all stores in the same write-free window. For ES use an off-cluster [snapshot repository](https://www.elastic.co/guide/en/elasticsearch/reference/8.11/snapshot-restore.html), including any `aim_vectors_*` generations. A copy of `esdata` cannot substitute for a snapshot. Save TLS configuration separately. Pair it with a [PostgreSQL dump](https://www.postgresql.org/docs/16/app-pgdump.html) or [MySQL dump](https://dev.mysql.com/doc/refman/8.0/en/mysqldump.html). For OB, [back up the tenant](https://docs.oceanbase.com/oceanbase-database/V4.3.5-physical-backup-restore-overview) including every vector generation. Keep both `obdata` and `obcluster` for restarts.
3. Restore matching backups and credentials in an isolated project. Verify files, searches and source counts before reopening writes. If a trial upgrade needs a rebuild, keep the old project stopped, create an empty project and reimport the originals. Do not use `down -v` on the old project.

等待任务结束，停止 API 和其他写入进程，保持数据库运行。安全保存版本、启动参数、配置及加密密钥。完整备份 `sagdata`，其中可能含有 SQLite。停写期间同时备份 PostgreSQL 或 MySQL，并为 ES 创建集群外快照，覆盖全部向量世代。复制 `esdata` 不能代替快照，TLS 文件需另存。OB 备份整个租户和各世代库，重启时保留 `obdata` 和 `obcluster`。

先在隔离项目中恢复同一批备份和凭据，核对原件、检索结果和信源数量后再开放写入。若试用版升级需要重建，保留已停止的旧项目，在新项目的空库中重新导入原件。不要在旧项目上执行 `down -v`。
