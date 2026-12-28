"""sag 领域异常 —— 与框架无关，路由层统一映射为 HTTP 响应。

领域服务只抛这些异常；`sag/` 适配层负责把 `aimlab-sag` 的 `SagError` 家族翻译到这里。

每个异常带三个维度：
- ``code``：HTTP 语义错误码（历史字段，向后兼容，前端逻辑沿用）。
- ``layer``：责任归属（谁该排查），见 :class:`ErrorLayer`。
- ``stage``：链路环节（哪一步崩），见 :class:`ErrorStage`。
另有 ``retryable`` 标识是否可安全重试。layer/stage/retryable 可在构造时按
实际发生点覆盖 —— 同一个 ``ValidationError`` 在 extract 阶段和 upload 阶段
应打上不同的 stage。
"""

from __future__ import annotations

from sag_api.core.error_taxonomy import ErrorCode, ErrorLayer, ErrorStage


class ApiError(Exception):
    """所有 sag 领域异常的基类。"""

    status_code: int = 500
    code: str = ErrorCode.INTERNAL_ERROR
    layer: ErrorLayer = ErrorLayer.API
    stage: ErrorStage = ErrorStage.UNKNOWN
    retryable: bool = False

    def __init__(
        self,
        message: str | None = None,
        *,
        code: str | None = None,
        layer: ErrorLayer | None = None,
        stage: ErrorStage | None = None,
        retryable: bool | None = None,
    ):
        self.message = message or self.__class__.__doc__ or "Internal error"
        if code:
            self.code = code
        if layer is not None:
            self.layer = layer
        if stage is not None:
            self.stage = stage
        if retryable is not None:
            self.retryable = retryable
        super().__init__(self.message)

    def to_envelope(self, *, request_id: str | None = None) -> dict:
        """序列化为响应/日志用的结构化错误信封。"""
        error: dict[str, object] = {
            "code": self.code,
            "message": self.message,
            "layer": self.layer.value,
            "stage": self.stage.value,
            "retryable": self.retryable,
        }
        if request_id:
            error["request_id"] = request_id
        return {"error": error}


class NotFoundError(ApiError):
    """请求的资源不存在。"""

    status_code = 404
    code = ErrorCode.NOT_FOUND


class ConflictError(ApiError):
    """资源冲突（如重复创建）。"""

    status_code = 409
    code = ErrorCode.CONFLICT


class VectorSchemaConflict(ConflictError):
    """The engine schema is incompatible. Only verified column widths are public."""

    def __init__(self, index_dimensions: int | None = None, expected_dimensions: int | None = None):
        self.details = {}
        code = ErrorCode.VECTOR_SCHEMA_INCOMPATIBLE
        message = "索引结构与当前配置不兼容，请检查知识库存储。"
        if (
            type(index_dimensions) is int and index_dimensions > 0
            and type(expected_dimensions) is int and expected_dimensions > 0
            and index_dimensions != expected_dimensions
        ):
            code = ErrorCode.VECTOR_SCHEMA_DIMENSION_MISMATCH
            self.details = {"index_dimensions": index_dimensions, "expected_dimensions": expected_dimensions}
            message = f"索引为 {index_dimensions} 维，当前配置为 {expected_dimensions} 维，请检查向量模型设置。"
        super().__init__(message, code=code, layer=ErrorLayer.STORE, stage=ErrorStage.PERSIST)

    def to_envelope(self, *, request_id: str | None = None) -> dict:
        envelope = super().to_envelope(request_id=request_id)
        if self.details:
            envelope["error"]["details"] = self.details
        return envelope


class DocumentRestartRequiredError(ConflictError):
    """文档需要确认重新处理，原任务保持不变。"""

    code = ErrorCode.DOCUMENT_RESTART_REQUIRED

    def __init__(
        self, reason: str, *, confirmation_token: str | None = None,
        layer: ErrorLayer = ErrorLayer.API, stage: ErrorStage = ErrorStage.EXTRACT,
    ):
        self.reason = reason
        self.confirmation_token = confirmation_token
        message = {
            "document_reprocessing_requested": "请确认从原文件重新解析文档，重新抽取事件与实体并生成向量",
            "image_reprocessing_requested": "请确认从原文件重新解析文档，重新抽取事件与实体并生成向量",
            "resume_input_unavailable": "无法读取原文件或其引用的资源，请恢复文件后再试",
        }.get(reason, "输入或处理配置已变化，或旧断点无法沿用，请确认重新处理文档")
        super().__init__(message, layer=layer, stage=stage)

    def to_envelope(self, *, request_id: str | None = None) -> dict:
        envelope = super().to_envelope(request_id=request_id)
        envelope["error"]["restart_reason"] = self.reason
        if self.confirmation_token is not None:
            envelope["error"]["confirmation_token"] = self.confirmation_token
        return envelope


class IncompleteImageIndexError(ConflictError):
    """已发布文档的图片索引仍未完成。"""

    code = ErrorCode.IMAGE_INDEX_INCOMPLETE

    def __init__(self, filenames: str):
        self.incomplete_image_documents = filenames
        super().__init__(
            f"以下文档的图片索引尚未完成（{filenames}）。请等待处理完成，或继续已暂停的任务、重试失败的任务。"
        )

    def to_envelope(self, *, request_id: str | None = None) -> dict:
        envelope = super().to_envelope(request_id=request_id)
        envelope["error"]["incomplete_image_documents"] = self.incomplete_image_documents
        return envelope


class ValidationError(ApiError):
    """输入校验失败。"""

    status_code = 422
    code = ErrorCode.VALIDATION_ERROR


class BundleImagesIncomplete(ValidationError):
    """An incomplete image scan has counts but no reliable OS-level failure cause."""

    def __init__(self, missing_files: int | None = None, invalid_paths: int | None = None):
        self.details = {}
        if type(missing_files) is int and missing_files >= 0 and type(invalid_paths) is int and invalid_paths >= 0:
            self.details = {"missing_files": missing_files, "invalid_paths": invalid_paths}
        super().__init__(
            "导入的解析图片不完整，无法恢复图片索引。", code=ErrorCode.KNOWLEDGE_BUNDLE_IMAGES_INCOMPLETE,
            layer=ErrorLayer.STORE, stage=ErrorStage.OCTX_INDEX,
        )

    def to_envelope(self, *, request_id: str | None = None) -> dict:
        envelope = super().to_envelope(request_id=request_id)
        if self.details:
            envelope["error"]["details"] = self.details
        return envelope


class PayloadTooLargeError(ApiError):
    """请求体超过服务端接收上限。"""

    status_code = 413
    code = ErrorCode.REQUEST_TOO_LARGE
    layer = ErrorLayer.API
    stage = ErrorStage.UPLOAD


class AuthError(ApiError):
    """未认证或凭证无效。"""

    status_code = 401
    code = ErrorCode.UNAUTHORIZED
    layer = ErrorLayer.API
    stage = ErrorStage.AUTH


class ForbiddenError(ApiError):
    """无权访问该资源。"""

    status_code = 403
    code = ErrorCode.FORBIDDEN
    layer = ErrorLayer.API
    stage = ErrorStage.AUTH


class ConfigurationError(ApiError):
    """缺少必要配置（如未配置 LLM）。"""

    status_code = 400
    code = ErrorCode.CONFIGURATION_ERROR
    layer = ErrorLayer.API
    stage = ErrorStage.CONFIG


class UpstreamError(ApiError):
    """上游（LLM / 引擎）返回错误。"""

    status_code = 502
    code = ErrorCode.UPSTREAM_ERROR
    layer = ErrorLayer.LLM


class ServiceUnavailableError(ApiError):
    """暂时不可用（可重试，如限流 / 超时）。"""

    status_code = 503
    code = ErrorCode.SERVICE_UNAVAILABLE
    retryable = True
