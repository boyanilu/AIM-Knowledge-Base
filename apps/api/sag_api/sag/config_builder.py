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
)
from aimlab.sag.core.ai.structured import StructuredOutputMode

from sag_api.core.config import Settings

# LLM 未配置时的占位符：允许 EngineConfig 构造 / start() 建 schema（离线路径），
# 真正的 ingest / extract / search 会在运行时因缺少凭证而报错（服务层已前置守卫）。
_PLACEHOLDER = "not-configured"


def require_storage_drivers(settings: Settings) -> None:
    """Check enabled backends at startup without importing optional drivers on offline paths."""
    relational, vector = settings.sag_relational_provider, settings.sag_vector_provider
    metadata_postgres = settings.database_url.startswith("postgresql+asyncpg:")
    drivers = {
        "es": ("elasticsearch", vector == "es"),
        "mysql": ("aiomysql", relational in {"mysql", "oceanbase"} or vector == "oceanbase"),
        "postgres": ("asyncpg", metadata_postgres or relational == "postgres" or vector == "pgvector"),
    }
    extras = [extra for extra, (_, enabled) in drivers.items() if enabled]
    missing = [module for module, enabled in drivers.values() if enabled and find_spec(module) is None]
    if missing:
        # uv sync removes previously installed extras unless they are requested again.
        flags = " ".join(f"--extra {extra}" for extra in extras)
        raise RuntimeError(
            f"缺少引擎存储驱动 {', '.join(missing)}，请在 apps/api 执行 uv sync --frozen {flags}，"
            f"或使用 SAG_API_EXTRAS={','.join(extras)} 重新构建 API 镜像"
        )


def _build_vector(settings: Settings, data_dir: str) -> Any:
    from sag_api.sag.vector_generation import (
        GenerationElasticsearchConfig,
        generation_name,
        install_es_generation_store,
    )

    generation = getattr(settings, "active_vector_generation", None)
    namespace = generation_name(generation) if generation else None
    provider = settings.sag_vector_provider
    if provider == "lancedb":
        from sag_api.sag.lancedb_delete import install_lancedb_batch_delete

        install_lancedb_batch_delete()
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
        if namespace:
            install_es_generation_store()
            return GenerationElasticsearchConfig(**connection, namespace=namespace)
        return ElasticsearchVectorConfig(**connection)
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
        if password is None and (host, port, user) == (
            settings.sag_oceanbase_host, settings.sag_oceanbase_port, settings.sag_oceanbase_user,
        ):
            password = settings.sag_oceanbase_password
        return OceanBaseVectorConfig(
            connection=OceanBaseConnectionConfig(
                host=host,
                port=port,
                user=user,
                password=password or "",
                database=namespace or settings.sag_oceanbase_vector_database or settings.sag_oceanbase_database,
            )
        )
    raise ValueError(f"不支持的向量后端: {provider}")


def _build_relational(settings: Settings) -> RelationalConfig | None:
    provider = settings.sag_relational_provider
    if not provider or provider == "sqlite":
        return None  # EngineConfig 从 data_dir 派生 SQLite
    if provider == "oceanbase":
        return RelationalConfig(
            provider=provider,
            host=settings.sag_oceanbase_host,
            port=settings.sag_oceanbase_port,
            user=settings.sag_oceanbase_user,
            password=settings.sag_oceanbase_password,
            database=settings.sag_oceanbase_database,
        )
    if provider == "mysql":
        return RelationalConfig(
            provider=provider,
            host=settings.sag_mysql_host,
            port=settings.sag_mysql_port,
            user=settings.sag_mysql_user,
            password=settings.sag_mysql_password,
            database=settings.sag_mysql_database,
        )
    return RelationalConfig(
        provider=provider,
        host=settings.sag_pg_host,
        port=settings.sag_pg_port,
        user=settings.sag_pg_user,
        password=settings.sag_pg_password,
        database=settings.sag_pg_database,
    )


def _structured_output_mode(settings: Settings) -> StructuredOutputMode:
    """映射显式模式；auto 由 SAG LiteLLM seam 首选 schema 并按能力降级。"""
    mode = settings.llm_structured_output_mode
    if mode == "auto":
        return StructuredOutputMode.JSON_SCHEMA
    return StructuredOutputMode(mode)


def build_engine_config(settings: Settings, *, overrides: dict[str, Any] | None = None) -> EngineConfig:
    overrides = overrides or {}
    data_dir = str(overrides.get("data_dir") or settings.data_dir)

    llm = LLMConfig(
        api_key=settings.llm_api_key or _PLACEHOLDER,
        model=settings.routed_llm_model,
        provider="litellm",
        base_url=settings.llm_base_url,
        temperature=settings.effective_llm_temperature,
        max_tokens=settings.llm_max_tokens,
        timeout=max(1, (settings.llm_timeout_ms + 999) // 1000),
        max_retries=settings.llm_max_retries,
        structured_output_mode=_structured_output_mode(settings),
    )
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
        llm=llm,
        embedding=embedding,
        jev=(
            JevConfig(endpoint=settings.jev_endpoint, model=settings.jev_model, api_key=settings.jev_api_key)
            if settings.jev_endpoint
            else None
        ),
        relational=_build_relational(settings),
        vector=_build_vector(settings, data_dir),
        data_dir=data_dir,
        language=overrides.get("language", settings.sag_language),
        runtime_limits=RuntimeLimits(
            embedding_concurrency=settings.embedding_concurrency,
            acquire_timeout_seconds=float(max(30, settings.embedding_timeout)),
        ),
    )
