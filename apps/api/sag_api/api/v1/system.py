from __future__ import annotations

from datetime import UTC, datetime
from functools import lru_cache
from ipaddress import ip_address
from pathlib import Path

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from sag_api.api.v1.chatbot import SecretSafeRoute, probe_result
from sag_api.core.config import settings
from sag_api.core.db import SessionLocal, get_session
from sag_api.core.deps import get_current_user, get_current_user_or_connector
from sag_api.core.edition import INSTANCE_ID
from sag_api.core.error_log import recent_errors
from sag_api.core.errors import ApiError, ConflictError, ForbiddenError, ValidationError
from sag_api.core.logging import get_logger
from sag_api.core.model_providers import model_provider_catalog
from sag_api.db.models import Source, User
from sag_api.generation import LLMClient
from sag_api.generation.responses.diagnostics import stream_diagnostics_for_run
from sag_api.mcp.server import MCP_TOOL_DETAILS, MCP_TOOL_NAMES
from sag_api.sag.engine_manager import EngineManager
from sag_api.sag.image_vectors import is_image_embedding_enabled
from sag_api.sag.jev_probe import probe_jev_connection
from sag_api.schemas.agent import MessageOut
from sag_api.schemas.dsh_integration import (
    DshCapabilityDescriptor,
    DshConnectionDescriptor,
    DshIntegrationUpdate,
    DshUploadCapability,
)
from sag_api.schemas.system import (
    BrowserError,
    DeepSeekQuickModelSetupRequest,
    ModelConfigUpdate,
    QuickModelSetupRequest,
    SystemPreferencesUpdate,
    VectorSchemaStatus,
)
from sag_api.services import agent_domain, dsh_integration_service, settings_service
from sag_api.services.knowledge_bundle_export import sanitize_config

router = APIRouter(prefix="/system", tags=["system"])
_model_config_router = APIRouter(route_class=SecretSafeRoute)
log = get_logger("system")

DSH_CAPABILITIES = (
    "sources.list",
    "sources.create",
    "knowledge.search",
    "knowledge.read",
    "knowledge.read.formula",
    "knowledge.citation_preview",
    "documents.list",
    "documents.get",
    "documents.upload",
    "documents.ingest",
    "documents.reprocess",
    "documents.delete",
)


def _request_is_loopback(request: Request) -> bool:
    """Return whether the ASGI peer is a loopback address."""
    if request.client is None:
        return False
    try:
        return ip_address(request.client.host).is_loopback
    except ValueError:
        return False


def _request_targets_loopback(request: Request) -> bool:
    """Return whether the request targets a loopback HTTP origin."""
    hostname = request.url.hostname
    if hostname is None:
        return False
    if hostname.lower() == "localhost":
        return True
    try:
        return ip_address(hostname).is_loopback
    except ValueError:
        return False


@lru_cache(maxsize=1)
def _docker_gateway_address() -> str | None:
    """Return the Linux default-route gateway used for host-to-container traffic."""
    try:
        routes = Path("/proc/net/route").read_text(encoding="ascii").splitlines()
    except OSError:
        return None
    for route in routes[1:]:
        fields = route.split()
        if len(fields) < 3 or fields[1] != "00000000":
            continue
        try:
            gateway = int.from_bytes(bytes.fromhex(fields[2]), byteorder="little")
            return str(ip_address(gateway))
        except ValueError:
            continue
    return None


def _discovery_binding_is_loopback() -> bool:
    """Return whether Docker publishes the API only on the host loopback."""
    try:
        return ip_address(settings.dsh_local_discovery_bind_address).is_loopback
    except ValueError:
        return False


def _request_can_discover_dsh(request: Request) -> bool:
    """Allow direct loopback peers or explicit local-container discovery."""
    if _request_is_loopback(request):
        return True
    if request.client is None:
        return False
    return (
        settings.dsh_local_discovery
        and _discovery_binding_is_loopback()
        and request.client.host == _docker_gateway_address()
        and _request_targets_loopback(request)
    )


def _dsh_urls(request: Request) -> tuple[str, str]:
    """Build HTTP connection URLs from the address the caller actually used."""
    base_url = str(request.base_url).rstrip("/")
    return f"{base_url}/api/v1", f"{base_url}/mcp/"


def _dsh_capability_descriptor(state: dsh_integration_service.DshIntegrationState) -> DshCapabilityDescriptor:
    """Project persisted source selection without exposing the connector credential."""
    capabilities = list(DSH_CAPABILITIES)
    if settings.has_feature("pcd"):
        capabilities.extend(("knowledge.search.pcd", "knowledge.citation_preview.pcd"))
    if is_image_embedding_enabled(settings):
        capabilities.append("knowledge.search.image")
    return DshCapabilityDescriptor(
        capabilities=capabilities,
        upload=DshUploadCapability(
            maxMb=settings.max_upload_mb,
            extensions=sorted(extension.lstrip(".") for extension in settings.allowed_upload_exts),
        ),
        defaultSourceId=state.default_source_id,
    )


def _dsh_connection_descriptor(
    request: Request,
    state: dsh_integration_service.DshIntegrationState,
) -> DshConnectionDescriptor:
    """Build a directly usable descriptor for the current HTTP origin."""
    api_url, mcp_url = _dsh_urls(request)
    return DshConnectionDescriptor(
        name=settings.edition.web if settings.edition else "SAG 知识库",
        apiUrl=api_url,
        mcpUrl=mcp_url,
        accessToken=state.token,
        defaultSourceId=state.default_source_id,
    )


async def _capabilities(*, current: bool = False) -> dict:
    from sag_api.core.chatbot_runtime import manager, operation

    snapshot = None if current else operation.get()
    active = (snapshot or manager.snapshot()).settings
    strategy_report = await EngineManager.inspect_strategies(settings)
    return {
        "llm_configured": active.llm_configured,
        "llm_provider": active.llm_provider,
        "llm_model": active.llm_model,
        "extraction_model": settings.llm_model,
        "context_window": active.llm_context_window,
        "embedding_model": settings.embedding_model,
        "image_embedding_enabled": is_image_embedding_enabled(settings),
        "document_parser": settings.document_parser,
        "effective_document_parser": settings.effective_document_parser,
        "mineru_configured": settings.mineru_configured,
        "vector_provider": settings.sag_vector_provider,
        "language": settings.sag_language,
        "search_strategy": settings.search_strategy,
        "search_source_candidate_limit": settings.search_source_candidate_limit,
        "search_strategies": strategy_report["enabled"],
        "search_strategies_disabled": strategy_report["disabled"],
        "timezone": settings.timezone,
        "max_upload_mb": settings.max_upload_mb,
        "allowed_upload_exts": sorted(settings.allowed_upload_exts),
    }


@router.get("/health")
async def health() -> dict:
    """存活探针：进程在跑即 200（不触碰依赖）。"""
    if settings.edition is not None:
        return {
            "status": "ok", "edition": settings.edition.id, "features": list(settings.edition.features),
            "instanceId": INSTANCE_ID,
        }
    return {"status": "ok"}


def _diagnostics_user(request: Request, user: User = Depends(get_current_user)) -> User:
    if request.state.auth_kind != "jwt":
        raise ForbiddenError()
    return user


@router.get("/errors")
def error_history(response: Response, user: User = Depends(_diagnostics_user)) -> list[dict]:
    response.headers["Cache-Control"] = "no-store"
    return recent_errors(user.id)


@router.get("/diagnostics/runs/{run_id}")
async def run_diagnostics(
    run_id: str,
    response: Response,
    user: User = Depends(_diagnostics_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    agent_id, question, answer = await agent_domain.get_run_messages(session, run_id, user.id)
    response.headers["Cache-Control"] = "no-store"
    return {
        "version": 1,
        "exported_at": datetime.now(UTC),
        "agent_id": agent_id,
        "thread_id": question.thread_id,
        "run_id": run_id,
        "request_id": question.request_id,
        "run_config": answer.run_config,
        "question": {
            "id": question.id,
            "created_at": question.created_at,
            "content": question.content,
            "source_scope": question.source_scope,
            "attachments": MessageOut.public_attachments(question.attachments),
        },
        "answer": {
            "id": answer.id,
            "reply_to_id": answer.reply_to_id,
            "created_at": answer.created_at,
            "content": answer.content,
            "status": answer.status,
            "error": sanitize_config(answer.error),
            "prompt_preview": answer.prompt_preview,
            "steps": sanitize_config(answer.steps),
            "citations": sanitize_config(answer.citations),
        },
        "error_history": await run_in_threadpool(recent_errors, user.id, run_id=run_id),
        "stream_diagnostics": stream_diagnostics_for_run(user.id, run_id),
    }


@router.post("/errors", status_code=204)
def report_browser_error(request: Request, body: BrowserError, _user: User = Depends(_diagnostics_user)) -> Response:
    log.error(
        "Browser %s %s", body.operation, body.code,
        extra={"browser_error": body, "http_request": request, "run_id": body.run_id},
    )
    return Response(status_code=204 if getattr(request.state, "error_saved", False) else 503)


@router.get("/ready")
async def ready(request: Request) -> JSONResponse:
    """就绪探针：数据库与知识运行时均就绪才返回 200。"""
    try:
        async with SessionLocal() as session:
            await session.execute(text("SELECT 1"))
    except Exception as e:  # noqa: BLE001
        log.warning("就绪检查失败：%s", e)
        return JSONResponse(status_code=503, content={"status": "unavailable", "db": False})

    runtime = getattr(request.app.state, "knowledge_runtime", None)
    coordinator = getattr(request.app.state, "storage_bootstrap", None)  # [storage-bootstrap]
    if runtime is None or not runtime.ready:
        content: dict[str, object] = {"status": "unavailable", "db": True}
        if coordinator is not None:
            content["phase"] = coordinator.public_status()["phase"]
        return JSONResponse(status_code=503, content=content)
    if not getattr(coordinator, "vector_indexes_ready", True):
        return JSONResponse(status_code=503, content={"status": "unavailable", "db": True, "phase": "vector_schema"})
    return JSONResponse(content={"status": "ready", "db": True})


@router.get("/capabilities")
async def capabilities() -> dict:
    """能力探测：供前端判断是否已配置 LLM、当前引擎后端等。"""
    return await _capabilities()


@router.get("/dsh", response_model=DshCapabilityDescriptor)
async def dsh_capabilities(
    _user: User = Depends(get_current_user_or_connector),
    session: AsyncSession = Depends(get_session),
) -> DshCapabilityDescriptor:
    """Return connector capabilities without exposing its credential."""
    state = await dsh_integration_service.get_or_create_state(session)
    return _dsh_capability_descriptor(state)


@router.get("/dsh-connection", response_model=DshConnectionDescriptor)
async def discover_dsh_connection(
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> DshConnectionDescriptor:
    """Return the local connector credential only to a loopback peer."""
    if not _request_can_discover_dsh(request):
        raise ForbiddenError("仅允许本机访问 DSH 连接配置")
    state = await dsh_integration_service.get_or_create_state(session)
    return _dsh_connection_descriptor(request, state)


@router.get("/dsh/export")
async def export_dsh_connection(
    request: Request,
    _user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> Response:
    """Download the connector descriptor after normal SAG authentication."""
    state = await dsh_integration_service.get_or_create_state(session)
    descriptor = _dsh_connection_descriptor(request, state)
    return Response(
        content=descriptor.model_dump_json(),
        media_type="application/json",
        headers={"Content-Disposition": 'attachment; filename="agent-connection.json"'},
    )


@router.put("/dsh/settings", response_model=DshCapabilityDescriptor)
async def update_dsh_settings(
    body: DshIntegrationUpdate,
    _user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> DshCapabilityDescriptor:
    """Select the source used by DSH when a request omits one."""
    state = await dsh_integration_service.update_default_source_and_publish(
        session,
        body.default_source_id,
    )
    return _dsh_capability_descriptor(state)


@router.post("/dsh/regenerate", response_model=DshCapabilityDescriptor)
async def regenerate_dsh_connection_token(
    _user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> DshCapabilityDescriptor:
    """Rotate the connector credential without returning the new secret."""
    state = await dsh_integration_service.regenerate_token_and_publish(session)
    return _dsh_capability_descriptor(state)


@router.get("/model-config")
async def get_model_config(
    _user: User = Depends(get_current_user),
) -> dict:
    """当前生效的模型与检索配置（密钥脱敏为 *_set 布尔）。"""
    return settings_service.effective_model_config()


@router.get("/model-config/vector-schema")
async def get_vector_schema(
    _user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session),
) -> VectorSchemaStatus:
    from sag_api.services.vector_schema import inspect

    status, _ = await inspect(session, settings)
    return status


@router.post("/model-config/vector-schema/reinitialize")
async def reinitialize_vector_schema(
    request: Request, _user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session),
    body: dict | None = None,
) -> VectorSchemaStatus:
    if body or request.query_params:
        raise ValidationError("重新初始化空索引仅使用已保存的配置，不接受自定义参数。")
    await settings_service.save_model_config(
        session, {}, runtime=request.app.state.knowledge_runtime, repair_only=True,
    )
    return await get_vector_schema(_user, session)


@router.get("/model-providers")
async def get_model_providers(
    _user: User = Depends(get_current_user),
) -> list[dict[str, object]]:
    """前后端共享的模型接入能力与技术默认值。"""
    return model_provider_catalog()


@router.get("/preferences")
async def get_system_preferences(
    _user: User = Depends(get_current_user),
) -> dict[str, str]:
    """Presentation preferences shared by this local-first installation."""
    return settings_service.effective_system_preferences()


@router.put("/preferences")
async def update_system_preferences(
    body: SystemPreferencesUpdate,
    _user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, str]:
    return await settings_service.save_system_preferences(
        session,
        body.model_dump(exclude_unset=True),
    )


@router.get("/model-setup")
async def get_model_setup_status(
    _user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """首次进入时判断是否需要展示快捷模型配置。"""
    return await settings_service.model_setup_status(session)


@router.get("/mcp")
async def knowledge_mcp_descriptor(
    request: Request,
    _user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """返回将整个知识库挂入外部 MCP 宿主的连接信息。"""
    source_count = await session.scalar(select(func.count(Source.id))) or 0
    base = str(request.base_url).rstrip("/")
    return {
        "name": settings.edition.web if settings.edition else "SAG 知识库",
        "scope": "knowledge_base",
        "source_count": source_count,
        "tools": list(MCP_TOOL_NAMES),
        "tool_details": list(MCP_TOOL_DETAILS),
        "http": {
            "transport": "streamable-http",
            "url": f"{base}/mcp/",
            "headers": {"Authorization": "Bearer <SAG_TOKEN>"},
            "note": (
                "默认开放全部信源；Dify 等宿主请使用 streamable_http/Streamable HTTP 传输，"
                "可在 URL 添加 ?source_id=<id> 临时限定单个信源。"
            ),
        },
        "stdio": {
            "command": "python",
            "args": ["-m", "sag_api.mcp.server"],
            "env": {},
            "note": "默认开放全部信源；可通过连接配置限定单个信源。",
        },
    }


@router.post("/model-setup/302")
async def quick_setup_302(
    body: QuickModelSetupRequest,
    request: Request,
    _user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """首次配置 302 生成、MinerU、检索预设和所选的向量连接。"""
    status = await settings_service.model_setup_status(session)
    if not status["required"]:
        raise ConflictError("模型配置已存在，请在设置中修改")

    config = await settings_service.save_302_quick_setup(
        session, body.api_key, body.embedding_api_key or body.api_key, body.embedding_provider,
        runtime=request.app.state.knowledge_runtime,
    )
    return {"config": config, "capabilities": await _capabilities(current=True)}


@router.post("/model-setup/deepseek")
async def quick_setup_deepseek(
    body: DeepSeekQuickModelSetupRequest,
    request: Request,
    _user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """首次配置官方 DeepSeek 与独立的向量连接；保留解析设置。"""
    status = await settings_service.model_setup_status(session)
    if not status["required"]:
        raise ConflictError("模型配置已存在，请在设置中修改")
    if settings.lock_llm_config:
        raise ConflictError("生成模型配置已锁定，请通过部署环境配置")

    config = await settings_service.save_deepseek_quick_setup(
        session, body.api_key, body.embedding_api_key, body.embedding_provider,
        runtime=request.app.state.knowledge_runtime,
    )
    return {"config": config, "capabilities": await _capabilities(current=True)}


@_model_config_router.put("/model-config")
async def update_model_config(
    body: ModelConfigUpdate,
    request: Request,
    _user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """保存运行期配置；仅在模型/向量配置实际变化时安全重建引擎。"""
    patch = body.model_dump(exclude_unset=True)
    config = await settings_service.save_model_config(session, patch, runtime=request.app.state.knowledge_runtime)
    return {"config": config, "capabilities": await _capabilities(current=True)}


@router.post("/model-config/mineru/302")
async def configure_302_mineru(
    request: Request,
    _user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """已有 302 LLM/Embedding 用户一键复用服务端保存的 Key 启用 MinerU。"""
    config = await settings_service.save_302_mineru_setup(session)
    await request.app.state.knowledge_runtime.apply_settings(settings, reset_engines=False)
    return {"config": config, "capabilities": await _capabilities(current=True)}


@_model_config_router.post("/model-config/test")
async def test_model_config(
    request: Request,
    body: ModelConfigUpdate | None = None,
    _user: User = Depends(get_current_user),
) -> dict:
    """连接测试：优先验证表单草稿，不持久化也不修改运行期单例。"""
    llm: LLMClient
    active = settings
    if body is None:
        llm = LLMClient(settings)
    else:
        patch = body.model_dump(exclude_unset=True)
        updates = {
            key: (None if key in {"llm_base_url"} and value == "" else value)
            for key, value in patch.items()
            if not (key == "llm_api_key" and not value)
        }
        active = settings.model_copy(update=updates)
        if (active.llm_provider == "responses" or settings.llm_provider == "responses") and not patch.get(
            "llm_api_key"
        ):
            if (active.llm_provider, active.llm_responses_provider, active.llm_responses_endpoint) != (
                settings.llm_provider,
                settings.llm_responses_provider,
                settings.llm_responses_endpoint,
            ):
                active.llm_api_key = None
        if active.llm_provider == "responses":
            try:
                active = type(settings).model_validate(active.model_dump())
            except ValueError:
                return probe_result("llm", {
                    "ok": False,
                    "message": "Invalid Responses configuration; check endpoint, API version and reasoning options",
                })
        llm = LLMClient(active)
    if not llm.configured:
        return probe_result("llm", {"ok": False, "message": "尚未配置 API Key"})
    completion = {"ok": False}
    structured = {"ok": False, "mode": active.llm_structured_output_mode}
    try:
        await llm.complete([{"role": "user", "content": "ping"}])
        completion["ok"] = True
        await llm.probe_structured()
        structured["ok"] = True
        return {
            "ok": True,
            "message": f"连接成功 · {active.llm_provider} / {active.llm_model}",
            "completion": completion, "structured": structured,
        }
    except ApiError as error:
        code = error.code
    except Exception:  # noqa: BLE001 -- provider exceptions may contain credentials.
        code = "llm_unavailable"
    messages = {
        "llm_auth_error": "Generation authentication failed; check API key and model permissions",
        "llm_bad_request": "Generation request rejected; check provider, endpoint, model and structured output mode",
        "llm_unavailable": "Generation service unavailable; check endpoint, rate limits and server availability",
    }
    return probe_result("llm", {
        "ok": False, "problem_code": code,
        "message": messages.get(code, "Generation response failed local validation or connection testing"),
        "completion": completion, "structured": structured,
    })


async def test_jev_model_config(
    body: ModelConfigUpdate,
    _user: User = Depends(get_current_user),
) -> dict:
    """Check a JEV draft with synthetic evidence, without changing saved/runtime settings."""
    patch = body.model_dump(exclude_unset=True)
    updates = {key: value for key, value in patch.items() if key.startswith("jev_")}
    if not updates.get("jev_api_key"):
        updates.pop("jev_api_key", None)
        if updates.get("jev_endpoint", settings.jev_endpoint) != settings.jev_endpoint:
            updates["jev_api_key"] = None
    active = type(settings).model_validate({**settings.model_dump(), **updates})
    return probe_result("jev", (await probe_jev_connection(active)).model_dump())


if settings.has_feature("jev"):
    _model_config_router.post("/model-config/jev/test")(test_jev_model_config)

router.include_router(_model_config_router)
