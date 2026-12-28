"""Immutable operation snapshots, encrypted persistence and scoped client ownership."""

from __future__ import annotations

import asyncio
import copy
from contextlib import asynccontextmanager
from contextvars import ContextVar
from functools import wraps

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import select

from sag_api.core.chatbot_config import (
    EmbeddingConnection,
    Environment,
    LLMConnection,
    error,
)
from sag_api.core.config import settings
from sag_api.core.errors import ConfigurationError, ForbiddenError, UpstreamError
from sag_api.db.models import Setting

operation = ContextVar("sag_chatbot_operation", default=None)
query_scope = ContextVar("sag_chatbot_query_scope", default=False)


def safe_failure(target, exc):
    status = getattr(exc, "status_code", None)
    if status in {401, 403} or isinstance(exc, ConfigurationError):
        return ConfigurationError(
            f"Chatbot {target} authentication failed; check the separate connection's credentials"
        )
    return UpstreamError(
        f"Chatbot {target} connection failed; check endpoint, model, provider and server availability",
        retryable=status in {408, 429, 500, 502, 503, 504},
    )


class Snapshot:
    def __init__(self, environment, stock, connections):
        self.connections = connections
        self.stock = stock.model_copy(deep=True)
        self.settings = environment.resolve(self.stock, connections)
        self.adapters = {}
        self.references = 0
        self.closed = False

    def adapter(self, kind):
        if kind not in self.adapters:
            from sag_api.sag.query_adapters import build_query_adapter

            self.adapters[kind] = build_query_adapter(self, kind)
        return self.adapters[kind]

    async def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            await asyncio.gather(*(adapter.close() for adapter in self.adapters.values()))
        finally:
            self.adapters.clear()


class Manager:
    def __init__(self, environment: Environment, stock):
        self.environment = environment
        self.stock = stock
        self.persisted = {}
        self.lock = asyncio.Lock()
        self.loaded = False

    def cipher(self):
        key = self.environment.encryption_key
        if not key:
            raise error("Set SAG_CHATBOT_CONFIG_ENCRYPTION_KEY through deployment secrets before saving UI API keys")
        try:
            return Fernet(key.encode())
        except (ValueError, TypeError):
            raise error("SAG_CHATBOT_CONFIG_ENCRYPTION_KEY must be a valid Fernet key") from None

    def decrypt(self, encrypted):
        try:
            return self.cipher().decrypt(encrypted.encode()).decode()
        except (InvalidToken, UnicodeError, AttributeError):
            raise error(
                "Cannot decrypt saved chatbot credentials; restore the original encryption key "
                "or clear the chatbot_config row and re-enter keys"
            ) from None

    def connections(self, persisted=None):
        persisted = self.persisted if persisted is None else persisted
        if not self.environment.locked:
            if not isinstance(persisted, dict) or set(persisted) - {"llm", "embedding"}:
                raise error("Invalid saved chatbot_config row; back up and repair or remove only this settings row")
            for target, cls in (("llm", LLMConnection), ("embedding", EmbeddingConnection)):
                entry = persisted.get(target, {})
                if not isinstance(entry, dict) or set(entry) - (
                    (set(cls.model_fields) - {"api_key"}) | {"api_key_encrypted"}
                ):
                    raise error("Invalid saved chatbot_config row; only encrypted UI credentials are supported")
        result = {}
        for target, cls in (("llm", LLMConnection), ("embedding", EmbeddingConnection)):
            values = dict(self.environment.connections[target])
            saved = {} if self.environment.locked else dict(persisted.get(target, {}))
            encrypted = saved.pop("api_key_encrypted", None)
            values.update(saved)
            if encrypted:
                values["api_key"] = self.decrypt(encrypted)
            elif saved:
                # An environment key must never follow a UI draft to a different host/provider.
                provisional = cls.model_construct(**values)
                env_connection = cls.model_construct(**self.environment.connections[target])
                if provisional.identity() != env_connection.identity():
                    values["api_key"] = ""
            try:
                result[target] = cls(**values)
            except ValueError:
                raise error(f"Invalid {target} connection; check endpoint/model fields") from None
        return result

    def snapshot(self, persisted=None):
        return Snapshot(self.environment, self.stock, self.connections(persisted))

    async def load(self, session_factory):
        async with self.lock:
            async with session_factory() as session:
                row = await self.row(session)
                saved = copy.deepcopy(row.value if row else {})
            self.snapshot(saved)  # Fail startup before queues start on unreadable credentials or invalid settings.
            self.persisted = saved
            self.loaded = True

    @staticmethod
    async def row(session):
        return await session.scalar(select(Setting).where(Setting.scope == "global", Setting.key == "chatbot_config"))

    def draft(self, patch, *, persist):
        if self.environment.locked:
            raise ForbiddenError("Chatbot connections are controlled by SAG_LOCK_CHATBOT_CONFIG")
        saved = copy.deepcopy(self.persisted)
        current = self.connections()
        ephemeral = {}
        for target, changes in patch.items():
            if changes is None:
                continue
            if any(value is None for value in changes.values()):
                raise error("Connection fields cannot be null; use blank API keys to retain credentials")
            changes = dict(changes)
            key = changes.pop("api_key", "")
            entry = saved.setdefault(target, {})
            entry.update(changes)
            cls = type(current[target])
            try:
                candidate = cls(
                    **{
                        **current[target].model_dump(),
                        **changes,
                        "api_key": key or current[target].api_key,
                    }
                )
            except ValueError:
                raise error(f"Invalid {target} draft") from None
            changed_identity = candidate.identity() != current[target].identity()
            for field in changes:
                entry[field] = getattr(candidate, field)
            if key:
                if persist:
                    entry["api_key_encrypted"] = self.cipher().encrypt(key.encode()).decode()
                else:
                    ephemeral[target] = key
            elif changed_identity:
                # Blank keys permit a keyless endpoint without forwarding the previous UI key.
                # connections() only reuses an environment key for its matching identity.
                entry.pop("api_key_encrypted", None)
        if persist:
            return saved, self.snapshot(saved)
        # Test keys live only in the in-memory draft, never in persistence.
        connections = self.connections_for_test(saved, ephemeral)
        return saved, Snapshot(self.environment, self.stock, connections)

    def connections_for_test(self, saved, keys):
        # Use the same merge/credential checks as persistence without requiring Fernet for unsaved keys.
        result = {}
        for target, cls in (("llm", LLMConnection), ("embedding", EmbeddingConnection)):
            values = dict(self.environment.connections[target])
            entry = dict(saved.get(target, {}))
            encrypted = entry.pop("api_key_encrypted", None)
            values.update(entry)
            if target in keys:
                values["api_key"] = keys[target]
            elif encrypted:
                values["api_key"] = self.decrypt(encrypted)
            elif (
                cls.model_construct(**values).identity()
                != cls.model_construct(**self.environment.connections[target]).identity()
            ):
                values["api_key"] = ""
            try:
                result[target] = cls(**values)
            except ValueError:
                raise error(f"Invalid {target} test connection") from None
        return result

    async def save(self, session, patch):
        async with self.lock:
            saved, snapshot = self.draft(patch, persist=True)
            row = await self.row(session)
            if row is None:
                row = Setting(scope="global", key="chatbot_config", value=saved)
                session.add(row)
            else:
                row.value = saved
            await session.commit()
            self.persisted = saved  # No await between commit and publication.
            return self.public(snapshot)

    def public(self, snapshot=None):
        snapshot = snapshot or self.snapshot()
        result = {"locked": self.environment.locked, "encryption_configured": bool(self.environment.encryption_key)}
        for target, connection in snapshot.connections.items():
            values = connection.model_dump(exclude={"api_key"})
            values["api_key_set"] = bool(connection.api_key)
            saved = {} if self.environment.locked else self.persisted.get(target, {})
            values["sources"] = {
                field: "ui"
                if field in saved
                else "environment"
                if f"SAG_CHATBOT_{target.upper()}_{field.upper()}" in self.environment.env
                else "default"
                for field in values
                if field not in {"sources", "api_key_set"}
            }
            values["credential_source"] = (
                "ui" if saved.get("api_key_encrypted") else "environment" if connection.api_key else "unset"
            )
            result[target] = values
        active = snapshot.settings
        from sag_api.core.chatbot_config import TUNING

        result["llm"]["effective"] = {field: getattr(active, "llm_" + field) for field in TUNING}
        # Request options may contain administrative secrets: expose presence and source, never raw values.
        result["llm"]["effective"]["extra_body"] = bool(active.llm_extra_body)
        result["llm"]["effective"]["temperature"] = active.effective_llm_temperature
        result["llm"]["tuning_sources"] = {
            field: "environment"
            if "llm_" + field in self.environment.tuning and snapshot.connections["llm"].enabled
            else "inherited"
            for field in TUNING
        }
        if snapshot.connections["llm"].enabled:
            from sag_api.core.chatbot_config import PROVIDERS
            from sag_api.core.model_providers import get_model_provider

            spec = PROVIDERS[active.llm_provider]
            protocol = spec.protocol
            if (
                "llm_extra_body" not in self.environment.tuning
                and protocol != get_model_provider(snapshot.stock.llm_provider).protocol
            ):
                result["llm"]["tuning_sources"]["extra_body"] = "protocol_default"
            if not spec.temperature_configurable:
                result["llm"]["tuning_sources"]["temperature"] = "provider"
        result["embedding"].update(
            model=snapshot.stock.embedding_model,
            schema_dimensions=snapshot.stock.effective_embedding_schema_dimensions,
            request_dimensions=snapshot.stock.effective_embedding_request_dimensions,
        )
        return result

    @asynccontextmanager
    async def scope(self, *, query=False, snapshot=None):
        active = snapshot or operation.get() or self.snapshot()
        if active.closed:
            active = self.snapshot()
        active.references += 1
        token = operation.set(active)
        query_token = query_scope.set(query or query_scope.get())
        try:
            yield active
        finally:
            query_scope.reset(query_token)
            operation.reset(token)
            active.references -= 1
            if active.references == 0:
                await active.close()


class SettingsView:
    """Read-only policy view; it never changes the stock settings singleton."""

    def __init__(self, stock):
        self.stock = stock

    def __getattr__(self, name):
        active = operation.get()
        if active is not None and query_scope.get():
            return getattr(active.settings, name)
        from sag_api.generation.responses.routing import request_settings

        request = request_settings.get()
        if request is not None:
            return getattr(request, name)
        return getattr(self.stock, name)


class CaptureMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not manager.loaded:
            return await self.app(scope, receive, send)
        async with manager.scope():
            await self.app(scope, receive, send)


manager = Manager(Environment(), settings)


def query_operation(function):
    """Capture one connection snapshot for standalone and nested retrieval calls."""

    @wraps(function)
    async def scoped(*args, **kwargs):
        async with manager.scope(query=True):
            return await function(*args, **kwargs)

    return scoped
