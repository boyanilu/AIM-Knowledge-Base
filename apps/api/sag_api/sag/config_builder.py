"""由 sag 配置装配 aimlab-sag 的 `EngineConfig`。

支持信源级覆盖（`overrides`）——目前支持 `language`，未来可扩展 `entity_types` 等。
0.8.2 变更:`storage_mode` 必填;向量库改为显式 VectorConfig 家族
(LanceDB / Elasticsearch / PgVector / OceanBase),不再使用 vector_provider 字符串。
"""

from __future__ import annotations

from importlib.util import find_spec
from pathlib import Path
from typing import Any

from aimlab.sag import EngineConfig
from aimlab.sag.config import (
    ElasticsearchVectorConfig,
    EmbeddingConfig,
    JevConfig,
    LanceDBVectorConfig,
    LLMConfig,
    OceanBaseConnectionConfig,
    OceanBaseVectorConfig,
    PgVectorConfig,
    PostgresConnectionConfig,
    RelationalConfig,
    RuntimeLimits,
    SQLTLSConfig,
)
from aimlab.sag.core.adapters import build_response_format
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.ext.asyncio import AsyncEngine

from sag_api.core.config import Settings
from sag_api.core.edition import check_engine_override

# LLM 未配置时的占位符：允许 EngineConfig 构造 / start() 建 schema（离线路径），
# 真正的 ingest / extract / search 会在运行时因缺少凭证而报错（服务层已前置守卫）。
_PLACEHOLDER = "not-configured"


def build_metadata_config(settings: Settings) -> RelationalConfig:
    """Parse the metadata URL without copying credentials into SAG or exception messages."""
    provider = settings.metadata_provider
    try:
        url = make_url(settings.database_url)
        port = url.port
    except (ArgumentError, ValueError, TypeError):
        raise ValueError("请检查 SAG_DATABASE_URL 的格式和端口") from None
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("SAG_DATABASE_URL 端口无效")
    if not provider or not url.host or not url.username or not url.database or url.query:
        raise ValueError("SAG_DATABASE_URL 需指定账号、主机和数据库或模式名，不能包含额外参数")
    return RelationalConfig(
        provider=provider,
        host=url.host,
        user=url.username,
        password=url.password or "",
        database=url.database,
        port=port if port is not None else {"dm": 5236, "opengauss": 5432, "oceanbase": 2881}[provider],
        tls=_sql_tls(settings.database_tls),
    )


def create_metadata_engine(settings: Settings) -> AsyncEngine:
    """Give AIM its own pool without creating knowledge tables in the metadata schema."""
    from aimlab.sag.storage import create_relational_engine

    config = build_metadata_config(settings)
    require_storage_drivers(settings)
    return create_relational_engine(config)


def require_storage_drivers(settings: Settings) -> None:
    """Check enabled backends at startup without importing optional drivers on offline paths."""
    relational, vector = settings.sag_relational_provider, settings.sag_vector_provider
    metadata_postgres = settings.database_url.startswith("postgresql+asyncpg:")
    providers = {relational, settings.metadata_provider}
    drivers = {
        "es": ("elasticsearch", vector == "es"),
        "mysql": ("aiomysql", bool(providers & {"mysql", "oceanbase"}) or vector == "oceanbase"),
        "dm": ("dmSQLAlchemy", "dm" in providers),
        "opengauss": ("async_gaussdb", "opengauss" in providers),
        "postgres": ("asyncpg", metadata_postgres or relational == "postgres" or vector == "pgvector"),
    }
    extras = [extra for extra, (_, enabled) in drivers.items() if enabled]
    missing = [module for module, enabled in drivers.values() if enabled and find_spec(module) is None]
    if "dm" in providers:
        missing.extend(name for name in ("dmPython", "dmAsync", "async_timeout") if find_spec(name) is None)
    if missing:
        # uv sync removes previously installed extras unless they are requested again.
        flags = " ".join(f"--extra {extra}" for extra in extras)
        raise RuntimeError(
            f"缺少引擎存储驱动 {', '.join(missing)}，请在 apps/api 执行 uv sync --frozen {flags}，"
            f"或使用 SAG_API_EXTRAS={','.join(extras)} 重新构建 API 镜像"
        )


def _build_vector(settings: Settings, data_dir: str) -> Any:
    from sag_api.sag.vector_generation import generation_name

    generation = getattr(settings, "active_vector_generation", None)
    namespace = generation_name(generation) if generation else None
    provider = settings.sag_vector_provider
    if provider == "lancedb":
        if namespace:
            return LanceDBVectorConfig(path=str(Path(data_dir) / "vector-generations" / namespace))
        return None  # EngineConfig 派生 data_dir/lancedb
    if provider == "es":
        connection = {
            "hosts": settings.sag_es_hosts,
            "username": settings.sag_es_username,
            "password": settings.sag_es_password,
            "verify_certs": settings.sag_es_verify_certs,
            "ca_certs": settings.sag_es_ca_certs,
            "client_cert": settings.sag_es_client_cert,
            "client_key": settings.sag_es_client_key,
        }
        return ElasticsearchVectorConfig(**connection, namespace=namespace)
    if provider == "pgvector":
        return PgVectorConfig(
            connection=PostgresConnectionConfig(
                host=settings.sag_pg_host,
                port=settings.sag_pg_port,
                user=settings.sag_pg_user,
                password=settings.sag_pg_password,
                database=namespace or settings.sag_pg_database,
            )
        )
    if provider == "oceanbase":
        host = settings.sag_oceanbase_vector_host or settings.sag_oceanbase_host
        port = settings.sag_oceanbase_vector_port or (
            settings.sag_oceanbase_port if host == settings.sag_oceanbase_host else 2881
        )
        user = settings.sag_oceanbase_vector_user or settings.sag_oceanbase_user
        password = settings.sag_oceanbase_vector_password
        # Only the same login at the same endpoint may inherit the relational secret.
        tls = settings.sag_oceanbase_vector_tls
        if (host, port, user) == (
            settings.sag_oceanbase_host, settings.sag_oceanbase_port, settings.sag_oceanbase_user,
        ):
            if password is None:
                password = settings.sag_oceanbase_password
            if tls is None:
                tls = settings.sag_oceanbase_tls
        elif settings.sag_oceanbase_tls is not None and tls is None:
            raise ValueError("分开部署 OceanBase 时，请单独设置 SAG_SAG_OCEANBASE_VECTOR_TLS")
        return OceanBaseVectorConfig(
            index_type=settings.sag_oceanbase_vector_index_type,
            connection=OceanBaseConnectionConfig(
                host=host,
                port=port,
                user=user,
                password=password or "",
                tls=_sql_tls(tls),
                database=namespace or settings.sag_oceanbase_vector_database or settings.sag_oceanbase_database,
            )
        )
    raise ValueError(f"不支持的向量后端: {provider}")


def _sql_tls(options: dict[str, str] | None) -> SQLTLSConfig | None:
    return SQLTLSConfig.model_validate(options) if options is not None else None


def _build_relational(settings: Settings, data_dir: str) -> RelationalConfig:
    provider = settings.sag_relational_provider
    if not provider or provider == "sqlite":
        return RelationalConfig(
            provider="sqlite", path=str(Path(data_dir) / "sag.db"), sqlite_busy_timeout_ms=30_000, sqlite_wal=True,
        )
    if provider == "dm":
        return RelationalConfig(
            provider=provider,
            host=settings.sag_dm_host,
            port=settings.sag_dm_port,
            user=settings.sag_dm_user,
            password=settings.sag_dm_password,
            database=settings.sag_dm_database or settings.sag_dm_user,
            # Reuse the ten concurrent sessions across sources to avoid repeated DM8 logins.
            pool_size=10,
            max_overflow=0,
        )
    if provider == "opengauss":
        return RelationalConfig(
            provider=provider,
            host=settings.sag_opengauss_host,
            port=settings.sag_opengauss_port,
            user=settings.sag_opengauss_user,
            password=settings.sag_opengauss_password,
            database=settings.sag_opengauss_database,
            tls=_sql_tls(settings.sag_opengauss_tls),
        )
    if provider == "oceanbase":
        return RelationalConfig(
            provider=provider,
            host=settings.sag_oceanbase_host,
            port=settings.sag_oceanbase_port,
            user=settings.sag_oceanbase_user,
            password=settings.sag_oceanbase_password,
            database=settings.sag_oceanbase_database,
            tls=_sql_tls(settings.sag_oceanbase_tls),
        )
    if provider == "mysql":
        return RelationalConfig(
            provider=provider,
            host=settings.sag_mysql_host,
            port=settings.sag_mysql_port,
            user=settings.sag_mysql_user,
            password=settings.sag_mysql_password,
            database=settings.sag_mysql_database,
            tls=_sql_tls(settings.sag_mysql_tls),
        )
    return RelationalConfig(
        provider=provider,
        host=settings.sag_pg_host,
        port=settings.sag_pg_port,
        user=settings.sag_pg_user,
        password=settings.sag_pg_password,
        database=settings.sag_pg_database,
    )


def _structured_output_mode(settings: Settings) -> str:
    """映射显式模式；auto 由 SAG LiteLLM seam 首选 schema 并按能力降级。"""
    mode = settings.llm_structured_output_mode
    return "json_schema" if mode == "auto" else mode


def structured_response_format(settings: Settings, schema: dict[str, Any]) -> dict[str, Any] | None:
    """Use the extraction model's format selection for the settings probe."""
    return build_response_format(_structured_output_mode(settings), schema)


def build_llm_config(settings: Settings, *, fallback_key: str = _PLACEHOLDER) -> LLMConfig:
    return LLMConfig(
        api_key=settings.llm_api_key or fallback_key,
        model=settings.routed_llm_model,
        provider="litellm",
        base_url=settings.llm_base_url,
        temperature=settings.effective_llm_temperature,
        max_tokens=settings.llm_max_tokens,
        timeout=max(1, (settings.llm_timeout_ms + 999) // 1000),
        max_retries=settings.llm_max_retries,
        structured_output_mode=_structured_output_mode(settings),
    )


def build_engine_config(settings: Settings, *, overrides: dict[str, Any] | None = None) -> EngineConfig:
    overrides = overrides or {}
    if overrides.get("data_dir"):
        check_engine_override(settings, overrides["data_dir"])
    data_dir = str(overrides.get("data_dir") or settings.data_dir)

    embedding = EmbeddingConfig(
        model=settings.embedding_model,
        base_url=settings.effective_embedding_base_url,
        api_key=settings.effective_embedding_api_key or _PLACEHOLDER,
        # 上游 SAG 0.13.0 起维度拆成两项：schema 维度决定向量空间与返回向量校验，
        # 请求维度是发往 OpenAI-compatible 接口的可选参数（None = 不发送）。
        # 旧 SAG_EMBEDDING_DIMENSIONS 同时喂给两者，见 Settings 的 effective_* 属性。
        schema_dimensions=settings.effective_embedding_schema_dimensions,
        request_dimensions=settings.effective_embedding_request_dimensions,
        max_tokens=settings.embedding_max_tokens,
        timeout=settings.embedding_timeout,
    )

    return EngineConfig(
        storage_mode="normal",
        llm=build_llm_config(settings),
        embedding=embedding,
        jev=(
            JevConfig(endpoint=settings.jev_endpoint, model=settings.jev_model, api_key=settings.jev_api_key)
            if settings.has_feature("jev") and settings.jev_endpoint
            else None
        ),
        relational=_build_relational(settings, data_dir),
        vector=_build_vector(settings, data_dir),
        data_dir=data_dir,
        language=overrides.get("language", settings.sag_language),
        runtime_limits=RuntimeLimits(
            embedding_concurrency=settings.embedding_concurrency,
            acquire_timeout_seconds=float(max(30, settings.embedding_timeout)),
        ),
    )
