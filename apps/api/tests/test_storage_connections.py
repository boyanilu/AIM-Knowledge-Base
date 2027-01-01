"""Deployment settings must reach both ordinary and generation-specific stores."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from sag_api.core.config import Settings
from sag_api.sag.config_builder import build_engine_config, require_storage_drivers


def test_es_normalizes_only_the_scheme():
    hosts = ["Http://ES1:9200/Case"]
    assert Settings(_env_file=None, sag_es_hosts=hosts).sag_es_hosts == ["http://ES1:9200/Case"]
    assert hosts == ["Http://ES1:9200/Case"]


def test_es_connection_survives_generation_switch(monkeypatch):
    monkeypatch.setenv("SAG_SAG_ES_HOSTS", "HTTPS://es1:9200, hTtPs://ES2:9200/Path")
    settings = Settings(
        _env_file=None,
        sag_vector_provider="es",
        sag_es_username="reader",
        sag_es_password="test-secret",
        sag_es_ca_certs="ca.pem",
        sag_es_client_cert="client.pem",
        sag_es_client_key="client.key",
    )
    base = build_engine_config(settings).vector
    assert base.hosts == ["https://es1:9200", "https://ES2:9200/Path"]
    assert (base.username, base.password) == ("reader", "test-secret")
    assert base.verify_certs and base.ca_certs == "ca.pem"
    assert (base.client_cert, base.client_key) == ("client.pem", "client.key")
    assert "test-secret" not in repr(settings) + repr(base)
    target = build_engine_config(settings.model_copy(update={"active_vector_generation": "f" * 32})).vector
    assert base.namespace is None
    assert target.model_dump() == {**base.model_dump(), "namespace": "aim_vectors_" + "f" * 32}


@pytest.mark.parametrize(
    "options",
    [
        {"sag_es_hosts": ["https://user:test-secret@es:9200"]},
        {"sag_es_hosts": ["https://es:9200?key=test-secret"]},
        {"sag_es_username": "reader"},
        {"sag_es_client_key": "client.key"},
        {
            "sag_es_hosts": ["https://es:9200", "http://es2:9200"],
            "sag_es_username": "u",
            "sag_es_password": "test-secret",
        },
    ],
)
def test_es_rejects_unsafe_or_incomplete_credentials(options):
    with pytest.raises(ValidationError, match="Elasticsearch") as exc:
        Settings(_env_file=None, sag_vector_provider="es", **options)
    assert "test-secret" not in str(exc.value)


def test_mysql_legacy_settings_apply_only_as_a_group(monkeypatch):
    monkeypatch.delenv("SAG_SAG_PG_PORT", raising=False)
    legacy = dict(
        _env_file=None,
        sag_relational_provider="mysql",
        sag_pg_host="legacy",
        sag_pg_user="old",
        sag_pg_password="old-secret",
        sag_pg_database="old-db",
    )
    old = build_engine_config(Settings(**legacy, sag_pg_port=30306)).relational
    assert (old.host, old.port, old.user, old.password, old.database) == (
        "legacy",
        30306,
        "old",
        "old-secret",
        "old-db",
    )
    assert build_engine_config(Settings(**legacy)).relational.port == 3306
    monkeypatch.setenv("SAG_SAG_PG_PORT", "5432")
    forwarded = Settings(**legacy)
    assert build_engine_config(forwarded).relational.port == 5432
    assert Settings.model_validate(forwarded.model_dump()).sag_mysql_port == 5432
    current = Settings(**legacy, sag_mysql_host="mysql")
    new = build_engine_config(current).relational
    assert (new.host, new.port, new.user, new.password, new.database) == ("mysql", 3306, "sag", "", "sag")
    assert new == build_engine_config(Settings.model_validate(current.model_dump())).relational
    assert not build_engine_config(Settings(**legacy, sag_vector_provider="pgvector")).relational.password


def test_oceanbase_uses_shared_or_independent_endpoints_without_pg_credentials():
    settings = Settings(
        _env_file=None,
        sag_relational_provider="oceanbase",
        sag_vector_provider="oceanbase",
        sag_pg_host="unrelated",
        sag_pg_password="pg-secret",
        sag_oceanbase_host="ob",
        sag_oceanbase_user="user@tenant",
        sag_oceanbase_password="ob-secret",
        sag_oceanbase_database="shared",
    )
    base = build_engine_config(settings)
    for db in (base.relational, base.vector.connection):
        assert (db.host, db.port, db.user, db.password, db.database) == (
            "ob",
            2881,
            "user@tenant",
            "ob-secret",
            "shared",
        )
    overrides = {"sag_oceanbase_vector_host": "vector", "sag_oceanbase_vector_port": 3881}
    assert not build_engine_config(settings.model_copy(update=overrides)).vector.connection.password
    separate = settings.model_copy(
        update={
            **overrides,
            "sag_oceanbase_vector_user": "writer",
            "sag_oceanbase_vector_password": "vector-secret",
            "sag_oceanbase_vector_database": "vectors",
        }
    )
    target = build_engine_config(separate)
    db = target.vector.connection
    assert (db.host, db.port, db.user, db.password, db.database) == (
        "vector",
        3881,
        "writer",
        "vector-secret",
        "vectors",
    )
    assert target.relational == base.relational


def test_sql_tls_defaults_and_oceanbase_vector_identity(monkeypatch):
    monkeypatch.setenv("SAG_SAG_MYSQL_TLS", '{"ca_file":"ca.pem"}')
    config = build_engine_config(Settings(_env_file=None, sag_relational_provider="mysql"))
    assert config.relational.tls.mode == "verify-full" and config.relational.tls.ca_file == "ca.pem"
    same = Settings(
        _env_file=None, sag_relational_provider="oceanbase", sag_vector_provider="oceanbase",
        sag_oceanbase_tls={"ca_file": "db.pem", "client_cert_file": "client.pem", "client_key_file": "client.key"},
    )
    config = build_engine_config(same)
    assert config.relational.tls == config.vector.connection.tls
    remote = same.model_copy(update={"sag_oceanbase_vector_host": "separate"})
    with pytest.raises(ValueError, match="SAG_SAG_OCEANBASE_VECTOR_TLS"):
        build_engine_config(remote)
    config = build_engine_config(remote.model_copy(update={"sag_oceanbase_vector_tls": {"ca_file": "vector.pem"}}))
    assert config.vector.connection.tls.ca_file == "vector.pem"
    assert config.vector.connection.tls.client_key_file is None


def test_sqlite_options_follow_source_directory(tmp_path):
    config = build_engine_config(Settings(_env_file=None), overrides={"data_dir": str(tmp_path)})
    assert Path(config.relational.path) == tmp_path / "sag.db"
    assert config.relational.sqlite_busy_timeout_ms == 30_000
    assert config.relational.sqlite_wal


def test_storage_driver_hint_at_startup_preserves_installed_extras(monkeypatch):
    monkeypatch.setattr(
        "sag_api.sag.config_builder.find_spec", lambda module: None if module == "elasticsearch" else True
    )
    require_storage_drivers(Settings(_env_file=None, sag_relational_provider="sqlite", sag_vector_provider="lancedb"))
    settings = Settings(
        _env_file=None,
        database_url="postgresql+asyncpg://db/metadata",
        sag_relational_provider="mysql",
        sag_vector_provider="es",
    )
    hint = "elasticsearch.*--extra es --extra mysql --extra postgres.*SAG_API_EXTRAS=es,mysql,postgres"
    with pytest.raises(RuntimeError, match=hint):
        require_storage_drivers(settings)


@pytest.mark.parametrize(
    ("provider", "scheme", "port", "extra"),
    [
        ("dm", "dm+dmAsync", 5236, "dm"),
        ("opengauss", "opengauss+async_gaussdb", 5432, "opengauss"),
        ("oceanbase", "oceanbase+aiomysql", 2881, "mysql"),
    ],
)
def test_separate_metadata_and_engine_databases(monkeypatch, provider, scheme, port, extra):
    from sag_api.sag.config_builder import build_metadata_config

    monkeypatch.setattr("sag_api.sag.config_builder.find_spec", lambda module: None)
    settings = Settings(
        _env_file=None,
        database_url=f"{scheme}://api:meta%2Bsecret%40@metadata/APP",
        sag_relational_provider=provider,
        sag_vector_provider="oceanbase" if provider == "oceanbase" else "lancedb",
        **{f"sag_{provider}_{key}": value for key, value in {
            "user": "engine", "password": "engine-secret", "host": "knowledge", "database": "KB",
        }.items()},
    )
    metadata = build_metadata_config(settings)
    engine = build_engine_config(settings)
    assert (metadata.provider, metadata.host, metadata.port, metadata.database) == (provider, "metadata", port, "APP")
    assert (metadata.user, metadata.password) == ("api", "meta+secret@")
    assert (engine.relational.host, engine.relational.port, engine.relational.database) == ("knowledge", port, "KB")
    assert engine.relational.password == "engine-secret"
    if provider == "dm":
        assert (engine.relational.pool_size, engine.relational.max_overflow) == (10, 0)
        assert (metadata.pool_size, metadata.max_overflow) == (5, 5)
    if provider == "oceanbase":
        assert engine.vector.connection.database == "KB"
        assert engine.vector.index_type == "hnsw"
        small = settings.model_copy(update={"sag_oceanbase_vector_index_type": "exact"})
        assert build_engine_config(small).vector.index_type == "exact"
    else:
        assert engine.vector.provider == "lancedb"
    with pytest.raises(RuntimeError, match=rf"--extra {extra}") as caught:
        require_storage_drivers(settings)
    diagnostics = repr(settings) + repr(metadata) + repr(engine.relational) + str(caught.value)
    assert not any(secret in diagnostics for secret in ("meta+secret@", "meta%2Bsecret", "engine-secret"))


def test_opengauss_tls_and_dm_schema_defaults():
    from sag_api.sag.config_builder import build_metadata_config

    settings = Settings(
        _env_file=None,
        database_url="opengauss+async_gaussdb://app:secret@host:25432/metadata",
        database_tls={"mode": "verify-full", "ca_file": "platform.pem"},
        sag_relational_provider="opengauss",
        sag_opengauss_tls={"mode": "verify-full", "ca_file": "knowledge.pem"},
    )
    metadata = build_metadata_config(settings)
    assert metadata.port == 25432 and metadata.tls.ca_file == "platform.pem"
    assert build_engine_config(settings).relational.tls.ca_file == "knowledge.pem"
    dm = Settings(_env_file=None, sag_relational_provider="dm", sag_dm_user="APP_KB")
    assert build_engine_config(dm).relational.database == "APP_KB"


@pytest.mark.parametrize("endpoint", ["host", "host:bad/APP", "host:0/APP", "host/APP?other=x", "/APP"])
def test_invalid_metadata_urls_do_not_echo_secrets(endpoint):
    from sag_api.sag.config_builder import build_metadata_config

    settings = Settings(_env_file=None, database_url=f"dm+dmAsync://u:private@{endpoint}")
    with pytest.raises(ValueError, match="SAG_DATABASE_URL") as caught:
        build_metadata_config(settings)
    assert "private" not in str(caught.value)
