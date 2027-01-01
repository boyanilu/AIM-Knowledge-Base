# dsh-kg embedded 模式

embedded 模式面向需要由 [DeepSeek Harness](../README.zh.md#兼容版本) 直接启动 [AIM Knowledge Engine](https://github.com/boyanilu/AIM-Knowledge-Engine)（`aimlab-sag==0.1.5`）的高级部署。普通本机 KG 用户不需要此模式。插件会检查 Python 侧车使用的引擎发行名和版本。

## 准备运行时

需要 Python 3.11+ 和 `uv`。先按插件 README 将当前源码构建的包安装到目标 profile；新版本公开发布前，请使用本地打包结果。

在 AIM Knowledge Base 仓库的插件目录中可以直接准备运行时：

```sh
cd integrations/dsh-kg
node scripts/setup-runtime.mjs --python python3 --target "$HOME/.local/share/dsh-kg"
```

`dsh plugin ... exec` 会在该 profile 的安装目录中运行命令，因此不依赖当前目录存在 `node_modules`：

```sh
dsh plugin --profile web exec node node_modules/@aimlab/dsh-kg/scripts/setup-runtime.mjs --python python3 --target "$HOME/.local/share/dsh-kg"
```

命令会在目标目录的 `dsh-kg-runtime-aimlab-0.1.5` 中安装锁定的 Python 环境，并输出解释器路径。Windows 可以把命令中的 `python3` 换成 `python`，使用输出的 `Scripts\python.exe` 路径。

**升级已有侧车时**，请运行上面的命令。AIM Knowledge Engine 与插件独立编号。停止旧侧车，将 `pythonCommand` 或下文的 `DSH_KG_PYTHON` 指向新解释器，沿用旧的 `DATA_DIR`、向量模型和维度，再重启对应的 profile。旧环境目录保留，便于配合旧插件回退。

## 配置

准备 KG Engine 环境文件，例如 `/etc/dsh-kg/kg.env`。SQLite 和 LanceDB 默认存储在侧车工作目录的 `./.zleap/`。建议显式设置 `DATA_DIR`，重启与升级均使用相同路径。

请沿用建库时的 `STORAGE_MODE` 和向量维度。`normal` 库的快速检索使用片段向量。`lite` 库写入时需要至少 128 维，快速检索使用事件向量找回原文片段。没有关联事件的片段不会被事件检索命中。

```dotenv
STORAGE_MODE=normal
DATA_DIR=/var/lib/dsh-kg
OPENAI_API_KEY=your-api-key
OPENAI_BASE_URL=https://your-provider/v1
LLM_MODEL=your-llm-model
EMBEDDING_MODEL=your-embedding-model
EMBEDDING_SCHEMA_DIMENSIONS=1024
EMBEDDING_REQUEST_DIMENSIONS=none
```

上例适用于返回固定 1024 维向量、请求不接受 `dimensions` 参数的模型。请按实际模型调整维度与端点。Embedding 没有单独设置 `EMBEDDING_API_KEY` / `EMBEDDING_BASE_URL` 时沿用 `OPENAI_*`。

如果建库时使用 `qwen3-vl-embedding`，请保留 `EMBEDDING_MODEL=qwen3-vl-embedding`、原有向量端点和维度。默认安装与 `--postgres` 安装都包含 DashScope 客户端，引擎会自动用它生成查询向量。embedded 模式仍只接受文本查询。

从上游 0.10.0 升级时，请从环境文件及侧车进程环境中删除旧的 `EMBEDDING_DIMENSIONS`。即使其值为空，引擎也会拒绝启动并提示新配置名称。`EMBEDDING_SCHEMA_DIMENSIONS` 决定向量库 schema 与返回向量校验；`EMBEDDING_REQUEST_DIMENSIONS` 只控制请求中的 `dimensions` 参数，两项独立。需要保留旧版显式 `EMBEDDING_DIMENSIONS=N` 的组合行为时，将两项都设为 `N`；固定维度模型通常只设置 schema，并将 request 设为 `none` 或省略。旧版未配置维度的部署可继续省略两项，两项默认均为未设置。不要在已有存储上更改模型或向量维度。

### PostgreSQL + pgvector

默认安装使用 SQLite 和 LanceDB。要读取已有的 PostgreSQL + pgvector 引擎库，请为上面的安装命令加上 `--postgres`。例如在已安装插件的 profile 中运行以下命令。

```sh
dsh plugin --profile web exec node node_modules/@aimlab/dsh-kg/scripts/setup-runtime.mjs --python python3 --target "$HOME/.local/share/dsh-kg" --postgres
```

命令会在独立的 `dsh-kg-runtime-aimlab-0.1.5-postgres` 目录中安装 PostgreSQL 驱动。使用输出的解释器路径，把以下配置补充到前面的环境文件。请将示例值替换为实际引擎库的连接信息。即使关系表与向量表在同一数据库中，两组连接也要分别配置。

```dotenv
RELATIONAL_PROVIDER=postgres
DB_HOST=localhost
DB_PORT=5432
DB_USER=your-user
DB_PASSWORD=your-password
DB_NAME=your-engine-database
VECTOR_PROVIDER=pgvector
PGVECTOR_HOST=localhost
PGVECTOR_PORT=5432
PGVECTOR_USER=your-user
PGVECTOR_PASSWORD=your-password
PGVECTOR_DATABASE=your-engine-database
```

目标数据库须已启用 `vector` 扩展，并由 AIM 或引擎的 `init_schema()` 初始化。侧车不负责建库或迁移现有数据。纯 pgvector 不支持 BM25 词法检索，`precise` 和 `fast` 均按原库存储模式执行向量检索，只调用嵌入模型。LanceDB 等支持 BM25 的后端仍为 `precise` 执行图谱扩展。

### DM8、openGauss 和 OceanBase

在安装命令末尾选择一个开关。各驱动使用独立目录，使用命令实际输出的解释器路径。安装依赖时需能获取 [PyPI 上的 aimlab-sag 0.1.5](https://pypi.org/project/aimlab-sag/0.1.5/) 及锁文件指定的其他包。侧车读取已初始化的引擎数据。常规本地模式直接访问 AIM API，无需配置这些连接。

| 安装开关 | `SAG_RELATIONAL_PROVIDER` | `SAG_VECTOR_PROVIDER` | 向量位置 |
| --- | --- | --- | --- |
| `--dm` | `dm` | `lancedb` | `SAG_VECTOR_LANCEDB_PATH` |
| `--opengauss` | `opengauss` | `lancedb` | `SAG_VECTOR_LANCEDB_PATH` |
| `--oceanbase` | `oceanbase` | `lancedb` | `SAG_VECTOR_LANCEDB_PATH` |
| `--oceanbase` | `oceanbase` | `oceanbase` | 单独设置 `SAG_VECTOR_OB_*` |

侧车直接使用引擎配置。在之前的模型环境文件里填写 `SAG_RELATIONAL_HOST`、`SAG_RELATIONAL_PORT`、`SAG_RELATIONAL_USER`、`SAG_RELATIONAL_PASSWORD` 和 `SAG_RELATIONAL_DATABASE`。达梦填写模式名，openGauss 使用 PG 兼容模式。LanceDB 目录应指向同一引擎库的向量表。只有使用 OceanBase 原生向量时才需要填写 `SAG_VECTOR_OB_HOST`、`SAG_VECTOR_OB_PORT`、`SAG_VECTOR_OB_USER`、`SAG_VECTOR_OB_PASSWORD` 和 `SAG_VECTOR_OB_DATABASE`。精确检索设置为 `SAG_VECTOR_OB_INDEX_TYPE=exact`。切勿把平台元数据库用作引擎库。为避免绕过平台的信源访问范围，访问 AIM 托管的知识库请使用本地模式。

### 连接侧车

下例使用默认解释器。使用 PostgreSQL 时，请把 `DSH_KG_PYTHON` 换成带 `-postgres` 的解释器路径。

```sh
export DSH_KG_PYTHON="$HOME/.local/share/dsh-kg/dsh-kg-runtime-aimlab-0.1.5/bin/python"
export DSH_KG_ENV_FILE=/etc/dsh-kg/kg.env
export DSH_KG_NAMESPACES='[{"id":"product-docs","label":"产品文档"}]'
```

Harness home 优先使用 `$DSH_HOME`，未设置时是 `~/.dsh`。将下列 patch 写入 `$DSH_HOME/profiles/web/cordis.patch.yml`；如果未设置 `$DSH_HOME`，对应路径是 `~/.dsh/profiles/web/cordis.patch.yml`：

```yaml
- id: dsh-kg
  name: '@aimlab/dsh-kg'
  config:
    mode: embedded
    pythonCommand: !!js process.env.DSH_KG_PYTHON
    envFile: !!js process.env.DSH_KG_ENV_FILE
    namespaces: !!js JSON.parse(process.env.DSH_KG_NAMESPACES)
    defaultMode: fast
    maxResults: 20
    maxReadEngines: 4
    requestTimeoutMs: 30000
    shutdownGraceMs: 5000
```

每个 namespace 的 `id` 必须与 KG 数据源一致，不能为空、不能重复，最长 36 个 URL-safe 字符。`label` 只用于向用户和模型说明其内容。

## 启动与诊断

插件加载时会检查 Python 可执行文件、环境文件、协议版本、`KG engine` 版本、引擎健康状态、证据读取能力和 namespace 列表。任一检查失败都会停止加载，并在 dsh 日志中给出具体原因。

先在不启动服务的情况下检查最终配置，再启动 `web` profile 并观察启动日志：

```sh
dsh --profile web --dump-config
dsh web
```

卸载插件或停止 dsh 时，插件先向 sidecar 发送 `shutdown` 并等待引擎释放资源；超过 `shutdownGraceMs` 后会终止受管进程树。运行中检索超时由 `requestTimeoutMs` 控制。
