"""sag-api 应用入口。"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from sag_api import __version__
from sag_api.api.v1 import api_router
from sag_api.api.v1.knowledge_bundle import KNOWLEDGE_BUNDLE_IMPORT_PATH
from sag_api.branding import PRODUCT_NAME
from sag_api.core.body_limit import RequestBodyLimitMiddleware
from sag_api.core.chatbot_runtime import CaptureMiddleware
from sag_api.core.config import settings
from sag_api.core.db import SessionLocal, dispose_db, init_db
from sag_api.core.edition import check_document_paths, check_job_paths, edition_session
from sag_api.core.error_taxonomy import ErrorCode, ErrorLayer, ErrorStage
from sag_api.core.errors import ApiError, ConflictError
from sag_api.core.logging import RequestContextMiddleware, configure_logging, get_logger
from sag_api.core.paths import long_path
from sag_api.sag.config_builder import require_storage_drivers

# [storage-bootstrap] 知识库重建与活动数据目录的统一入口
from sag_api.upgrades.integration import bind_storage_bootstrap, install_storage_bootstrap_middleware

log = get_logger("app")


# 已知不安全的默认密钥（生产环境拒绝启动）
_INSECURE_SECRETS = {
    "dev-insecure-secret-change-me-in-production-0123456789",
    "please-change-this-in-production-0123456789",
    "dev-secret-change-me",
}


@asynccontextmanager
async def lifespan(app: FastAPI):
    with edition_session(settings):
        async with _runtime(app):
            yield


async def _prepare_storage(app: FastAPI):
    configure_logging("DEBUG" if settings.debug else "INFO")
    if settings.environment == "prod" and settings.secret_key in _INSECURE_SECRETS:
        raise RuntimeError(
            "生产环境禁止使用默认 SAG_SECRET_KEY。请设置强随机值（≥32 字节），例如：openssl rand -hex 32"
        )
    require_storage_drivers(settings)
    os.makedirs(settings.data_dir, exist_ok=True)
    long_path(settings.upload_dir).mkdir(parents=True, exist_ok=True)

    if (
        not settings.database_url.startswith("sqlite")
        or settings.sag_relational_provider in {"dm", "opengauss", "oceanbase", "mysql"}
        or settings.sag_vector_provider == "oceanbase"
    ):
        from sag_api.core.db import engine
        from sag_api.sag.edition_storage import check_server_storage

        await check_server_storage(settings, engine)
    await init_db()
    if settings.edition is not None:
        from sqlalchemy import select

        from sag_api.db.models import Document, Job
        from sag_api.enums import JobType

        async with SessionLocal() as session:
            paths = await session.execute(select(Document.source_id, Document.storage_path))
            check_document_paths(settings.upload_dir, paths)
            jobs = await session.stream(select(Job.source_id, Job.payload, Job.type == JobType.DELETE_SOURCE))
            async for batch in jobs.partitions(256):
                check_job_paths(settings.upload_dir, batch)

    # 把 DB 里保存的模型配置覆盖到 settings 单例（在构建 LLM/引擎之前）
    from sag_api.services.settings_service import apply_startup_overrides

    await apply_startup_overrides(SessionLocal)

    try:
        from sag_api.services.dsh_integration_service import write_connection_file

        async with SessionLocal() as session:
            await write_connection_file(session)
    except OSError as error:
        if settings.edition_id is not None:
            raise
        log.warning("DSH 本机连接文件刷新失败：%s", error)

    # [storage-bootstrap] 旧数据确认重建与现有数据目录启动；保留活动目录解析
    return bind_storage_bootstrap(app, settings, SessionLocal)


@asynccontextmanager
async def _runtime(app: FastAPI):
    # The ownership check opens the metadata pool before migrations. Close it
    # on failed startup too, while the asyncio loop is still running.
    cleanups = [dispose_db]
    try:
        storage_bootstrap = await _prepare_storage(app)
        cleanups[:0] = [storage_bootstrap.wait, storage_bootstrap.stop_runtime]
        storage_status = await storage_bootstrap.inspect()
        if storage_status.runtime_ready:
            await storage_bootstrap.install_runtime()
        else:
            log.info("存储引导等待用户选择 phase=%s", storage_status.phase.value)
        yield
    finally:
        failures: list[BaseException] = []
        for cleanup in cleanups:
            try:
                await cleanup()
            except BaseException as error:
                failures.append(error)
        if failures:
            raise BaseExceptionGroup("application shutdown failed", failures)


async def _check_requested_edition(request: Request) -> None:
    """A browser tab may outlive the server it opened, including on a reused port."""
    expected = request.headers.getlist("x-aim-edition")
    if expected and expected != [settings.edition_id]:
        raise ConflictError("当前知识库与页面版本不一致，请重新打开对应版本。")


def create_app() -> FastAPI:
    app = FastAPI(
        dependencies=[Depends(_check_requested_edition)],
        title=f"{PRODUCT_NAME} API",
        version=__version__,
        summary="开源知识库平台 · 从信息源到知识问答",
        lifespan=lifespan,
    )

    cors_kwargs: dict = {
        "allow_origins": settings.cors_origins,
        "allow_credentials": True,
        "allow_methods": ["*"],
        "allow_headers": ["*"],
        "expose_headers": ["X-Request-Id"],
    }
    # 开发环境放行局域网前端（如 http://192.168.x.x:3000），避免本机 IP 访问时 CORS 拦截
    if settings.environment == "dev" and settings.edition_id is None:
        cors_kwargs["allow_origin_regex"] = (
            r"https?://("
            r"localhost|"
            r"127\.0\.0\.1|"
            r"192\.168\.\d{1,3}\.\d{1,3}|"
            r"10\.\d{1,3}\.\d{1,3}\.\d{1,3}|"
            r"172\.(1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}"
            r")(:\d+)?"
        )
    # 上传体大小在 ASGI 层预判，先于 multipart 解析落盘；放最内层，413 响应仍经 CORS 装饰
    app.add_middleware(RequestBodyLimitMiddleware, path=KNOWLEDGE_BUNDLE_IMPORT_PATH)
    app.add_middleware(CORSMiddleware, **cors_kwargs)
    # [storage-bootstrap] 存储重建期间拦截未就绪请求
    install_storage_bootstrap_middleware(app)
    app.add_middleware(CaptureMiddleware)

    @app.exception_handler(ApiError)
    async def _handle_api_error(request: Request, exc: ApiError) -> JSONResponse:
        request.state.error_code = exc.code
        request.state.error_layer = exc.layer
        request.state.error_stage = exc.stage
        request_id = getattr(request.state, "request_id", None)
        return JSONResponse(
            status_code=exc.status_code,
            content=exc.to_envelope(request_id=request_id),
        )

    @app.exception_handler(Exception)
    async def _handle_unexpected(request: Request, exc: Exception) -> JSONResponse:
        log.exception("未处理异常：%s", exc, extra={"http_request": request, "http_status": 500})
        request_id = getattr(request.state, "request_id", None)
        error: dict[str, object] = {
            "code": ErrorCode.INTERNAL_ERROR,
            "message": "服务器内部错误",
            "layer": ErrorLayer.API.value,
            "stage": ErrorStage.UNKNOWN.value,
            "retryable": False,
        }
        if request_id:
            error["request_id"] = request_id
        return JSONResponse(
            status_code=500,
            content={"error": error},
            headers={"X-Request-Id": request_id} if request_id else None,
        )

    app.include_router(api_router)
    from sag_api.client_access.standard import install as install_client_access

    install_client_access(app)
    # Add last so early responses from client access and storage checks are tracked too.
    app.add_middleware(RequestContextMiddleware)

    # 信源即 MCP：挂载 Streamable-HTTP 端点（失败不阻断应用启动）
    try:
        from sag_api.mcp.mount import attach_source_mcp

        app.state.source_mcp = attach_source_mcp(app)
    except Exception as e:  # noqa: BLE001
        app.state.source_mcp = None
        log.warning("MCP 端点挂载失败：%s", e)

    @app.get("/", tags=["system"])
    async def root() -> dict:
        # Personal clients use this protocol identifier when selecting the login flow.
        return {"name": "SAG", "version": __version__, "docs": "/docs"}

    return app


app = create_app()
