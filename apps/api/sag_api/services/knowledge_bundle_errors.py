"""Safe error fields shared by import workers and responses for persisted transfers."""

from __future__ import annotations

import errno
import re

from sag_api.core.error_taxonomy import ErrorCode, ErrorLayer, ErrorStage

# Neither arbitrary exceptions nor ApiError.message are safe here. Engine
# adapters can wrap diagnostics containing paths, queries or request payloads.
_MESSAGES = {
    ErrorCode.OCTX_INVALID_PACKAGE: "知识包中的知识数据无效，请重新导出。",
    ErrorCode.OCTX_RESOURCE_LIMIT: "知识包超出导入资源限制，请拆分后重试。",
    ErrorCode.OCTX_RECOVERY_ATTEMPTS_EXHAUSTED: "导入任务已达到自动恢复上限，请重新上传原文件。",
    ErrorCode.OCTX_RECOVERY_JOB_MISSING: "未找到可恢复的导入任务，请重新上传原文件。",
    ErrorCode.KNOWLEDGE_BUNDLE_INVALID: "知识包内容无效或无法安全解压。",
    ErrorCode.KNOWLEDGE_BUNDLE_UNSUPPORTED: "当前版本不支持此知识包格式。",
    ErrorCode.KNOWLEDGE_BUNDLE_INTEGRITY: "知识包文件缺失或完整性校验失败。",
    ErrorCode.KNOWLEDGE_BUNDLE_IMAGES_INCOMPLETE: "部分解析图片缺失或无法读取，无法恢复图片索引。",
    ErrorCode.KNOWLEDGE_BUNDLE_PATH_TOO_LONG: "还原路径或文件名超出文件系统限制。",
    ErrorCode.KNOWLEDGE_BUNDLE_RESTORE_CONFIG_CHANGED: "向量配置或目标索引已变化，请重新上传知识包。",
    ErrorCode.KNOWLEDGE_BUNDLE_REUPLOAD_REQUIRED: "无法确认原上传账号，请重新上传知识包。",
    ErrorCode.KNOWLEDGE_BUNDLE_TARGET_CHANGED: "目标信源已变化，请重新上传知识包并检查冲突。",
    ErrorCode.VECTOR_SCHEMA_INCOMPATIBLE: "无法确认索引结构，请检查存储及访问权限。",
    ErrorCode.VECTOR_SCHEMA_DIMENSION_MISMATCH: "索引维度与当前向量配置不一致，请检查向量模型设置。",
    ErrorCode.CONFIGURATION_ERROR: "请检查当前模型和存储配置。",
    ErrorCode.SERVICE_UNAVAILABLE: "服务暂时不可用，请稍后重试。",
    ErrorCode.UPSTREAM_ERROR: "知识引擎或上游服务处理失败。",
    ErrorCode.CONFLICT: "导入目标正在使用或已变化，请检查任务状态后重试。",
    ErrorCode.INTERNAL_ERROR: "知识包导入失败，请查看诊断日志。",
}

RESTART_REQUIRED = frozenset({
    ErrorCode.OCTX_INVALID_PACKAGE, ErrorCode.OCTX_RESOURCE_LIMIT,
    ErrorCode.KNOWLEDGE_BUNDLE_INVALID, ErrorCode.KNOWLEDGE_BUNDLE_UNSUPPORTED,
    ErrorCode.KNOWLEDGE_BUNDLE_INTEGRITY, ErrorCode.KNOWLEDGE_BUNDLE_RESTORE_CONFIG_CHANGED,
    ErrorCode.KNOWLEDGE_BUNDLE_TARGET_CHANGED, ErrorCode.KNOWLEDGE_BUNDLE_REUPLOAD_REQUIRED,
    ErrorCode.VECTOR_SCHEMA_DIMENSION_MISMATCH, ErrorCode.VECTOR_SCHEMA_INCOMPATIBLE,
})


def public_import_error(raw: object, *, phase: str | None = None) -> dict:
    """Apply the same allowlist on read for rows saved by older workers."""
    if not isinstance(raw, dict):
        raw = {}
    code = raw.get("code")
    if not isinstance(code, str) or code not in _MESSAGES:
        code = ErrorCode.INTERNAL_ERROR
    # v0.0.6 had no dedicated code for an incomplete image scan. Other
    # validation errors in this phase (e.g. changed inputs) still require a restart.
    if (
        code == ErrorCode.KNOWLEDGE_BUNDLE_INVALID and phase == "restoring_images"
        and raw.get("message") == "导入的解析图片不完整，无法恢复图片索引。"
    ):
        code = ErrorCode.KNOWLEDGE_BUNDLE_IMAGES_INCOMPLETE
    result = {"code": str(code), "message": _MESSAGES[code], "retryable": raw.get("retryable") is True}
    job_id = raw.get("job_id")
    if isinstance(job_id, str) and re.fullmatch(r"[0-9a-f]{32}", job_id):
        result["job_id"] = job_id
    for field, values in (("stage", ErrorStage), ("layer", ErrorLayer)):
        value = raw.get(field)
        if isinstance(value, str) and value in {item.value for item in values}:
            result[field] = str(value)
    details = raw.get("details")
    if isinstance(details, dict):
        if code == ErrorCode.VECTOR_SCHEMA_DIMENSION_MISMATCH:
            keys = ("index_dimensions", "expected_dimensions")
            if (
                all(type(details.get(k)) is int and 0 < details[k] <= 8192 for k in keys)
                and details[keys[0]] != details[keys[1]]
            ):
                result["details"] = {k: details[k] for k in keys}
        elif code == ErrorCode.KNOWLEDGE_BUNDLE_IMAGES_INCOMPLETE:
            keys = ("missing_files", "invalid_paths")
            if all(type(details.get(k)) is int and 0 <= details[k] <= 2**31 - 1 for k in keys):
                result["details"] = {k: details[k] for k in keys}
    return result


def import_failure(error: Exception, *, validating: bool, retryable: bool, job_id: str | None = None) -> dict:
    code = getattr(error, "code", None)
    if isinstance(error, OSError) and (error.errno == errno.ENAMETOOLONG or getattr(error, "winerror", None) == 206):
        code = ErrorCode.KNOWLEDGE_BUNDLE_PATH_TOO_LONG
    stage = getattr(error, "stage", ErrorStage.UNKNOWN)
    if stage == ErrorStage.UNKNOWN:
        stage = ErrorStage.OCTX_VALIDATE if validating else ErrorStage.OCTX_IMPORT
    return public_import_error({
        "code": code, "retryable": retryable, "stage": stage, "layer": getattr(error, "layer", None),
        "details": getattr(error, "details", None), "job_id": job_id,
    })
