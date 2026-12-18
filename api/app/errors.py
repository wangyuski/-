"""Unified error codes, error responses, and FastAPI exception handlers."""

from __future__ import annotations

import logging
from enum import StrEnum
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

logger = logging.getLogger(__name__)


class ErrorCode(StrEnum):
    # 400
    VALIDATION_FAILED = "VALIDATION_FAILED"
    # 401
    AUTH_REQUIRED = "AUTH_REQUIRED"
    SESSION_REPLACED = "SESSION_REPLACED"
    AUTH_FAILED = "AUTH_FAILED"
    # 403
    PIN_CHANGE_REQUIRED = "PIN_CHANGE_REQUIRED"
    PASSWORD_CHANGE_REQUIRED = "PASSWORD_CHANGE_REQUIRED"
    FORBIDDEN = "FORBIDDEN"
    CSRF_REJECTED = "CSRF_REJECTED"
    # 404
    NOT_FOUND = "NOT_FOUND"
    # 405
    METHOD_NOT_ALLOWED = "METHOD_NOT_ALLOWED"
    # 409
    INVALID_STATE = "INVALID_STATE"
    MATERIALS_INCOMPLETE = "MATERIALS_INCOMPLETE"
    EXAM_CLOSED = "EXAM_CLOSED"
    PLAY_SUPERSEDED = "PLAY_SUPERSEDED"
    COURSE_RULE_VIOLATED = "COURSE_RULE_VIOLATED"
    DUPLICATE = "DUPLICATE"
    IN_USE = "IN_USE"
    # 413
    FILE_TOO_LARGE = "FILE_TOO_LARGE"
    # 422
    VIDEO_TOO_LONG = "VIDEO_TOO_LONG"
    VIDEO_INVALID = "VIDEO_INVALID"
    IMPORT_BLOCKED = "IMPORT_BLOCKED"
    DRAW_COUNT_EXCEEDED = "DRAW_COUNT_EXCEEDED"
    REVIEW_ONE_BY_ONE = "REVIEW_ONE_BY_ONE"
    # 423
    ACCOUNT_LOCKED = "ACCOUNT_LOCKED"
    # 429
    RATE_LIMITED = "RATE_LIMITED"
    # 500
    INTERNAL_ERROR = "INTERNAL_ERROR"
    # 507
    STORAGE_LOW = "STORAGE_LOW"


ERROR_STATUS_MAP: dict[ErrorCode, int] = {
    ErrorCode.VALIDATION_FAILED: 400,
    ErrorCode.AUTH_REQUIRED: 401,
    ErrorCode.SESSION_REPLACED: 401,
    ErrorCode.AUTH_FAILED: 401,
    ErrorCode.PIN_CHANGE_REQUIRED: 403,
    ErrorCode.PASSWORD_CHANGE_REQUIRED: 403,
    ErrorCode.FORBIDDEN: 403,
    ErrorCode.CSRF_REJECTED: 403,
    ErrorCode.NOT_FOUND: 404,
    ErrorCode.METHOD_NOT_ALLOWED: 405,
    ErrorCode.INVALID_STATE: 409,
    ErrorCode.MATERIALS_INCOMPLETE: 409,
    ErrorCode.EXAM_CLOSED: 409,
    ErrorCode.PLAY_SUPERSEDED: 409,
    ErrorCode.COURSE_RULE_VIOLATED: 409,
    ErrorCode.DUPLICATE: 409,
    ErrorCode.IN_USE: 409,
    ErrorCode.FILE_TOO_LARGE: 413,
    ErrorCode.VIDEO_TOO_LONG: 422,
    ErrorCode.VIDEO_INVALID: 422,
    ErrorCode.IMPORT_BLOCKED: 422,
    ErrorCode.DRAW_COUNT_EXCEEDED: 422,
    ErrorCode.REVIEW_ONE_BY_ONE: 422,
    ErrorCode.ACCOUNT_LOCKED: 423,
    ErrorCode.RATE_LIMITED: 429,
    ErrorCode.INTERNAL_ERROR: 500,
    ErrorCode.STORAGE_LOW: 507,
}

ERROR_DEFAULT_MESSAGES: dict[ErrorCode, str] = {
    ErrorCode.VALIDATION_FAILED: "请求参数格式不正确",
    ErrorCode.AUTH_REQUIRED: "请先登录",
    ErrorCode.SESSION_REPLACED: "你的账号已在其他设备登录",
    ErrorCode.AUTH_FAILED: "登录信息不正确",
    ErrorCode.PIN_CHANGE_REQUIRED: "请先修改初始 PIN",
    ErrorCode.PASSWORD_CHANGE_REQUIRED: "请先修改初始密码",
    ErrorCode.FORBIDDEN: "无权执行此操作",
    ErrorCode.CSRF_REJECTED: "缺少必要的自定义请求头",
    ErrorCode.NOT_FOUND: "请求的资源不存在",
    ErrorCode.METHOD_NOT_ALLOWED: "不支持的请求方法",
    ErrorCode.INVALID_STATE: "当前状态不允许此操作",
    ErrorCode.MATERIALS_INCOMPLETE: "还有资料未看完",
    ErrorCode.EXAM_CLOSED: "考试已结束",
    ErrorCode.PLAY_SUPERSEDED: "已在别处打开其他资料",
    ErrorCode.COURSE_RULE_VIOLATED: "操作违反课程发布规则",
    ErrorCode.DUPLICATE: "名称或账号已存在",
    ErrorCode.IN_USE: "对象正在被引用，无法删除",
    ErrorCode.FILE_TOO_LARGE: "文件大小超过限制",
    ErrorCode.VIDEO_TOO_LONG: "视频时长超过 30 分钟限制",
    ErrorCode.VIDEO_INVALID: "不是有效的 mp4 视频文件",
    ErrorCode.IMPORT_BLOCKED: "预检存在阻断错误，无法提交",
    ErrorCode.DRAW_COUNT_EXCEEDED: "抽题数超过启用题数",
    ErrorCode.REVIEW_ONE_BY_ONE: "多选题只能逐题审核通过",
    ErrorCode.ACCOUNT_LOCKED: "账号已暂时锁定，请稍后再试",
    ErrorCode.RATE_LIMITED: "请求过于频繁，请稍后再试",
    ErrorCode.INTERNAL_ERROR: "服务器内部错误",
    ErrorCode.STORAGE_LOW: "磁盘剩余空间不足",
}


class AppError(Exception):
    """Domain/application error mapped directly to the standard JSON error format."""

    def __init__(
        self,
        code: ErrorCode | str,
        message: str | None = None,
        *,
        status_code: int | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        if isinstance(code, ErrorCode):
            enum_code: ErrorCode | None = code
            code_str = code.value
        else:
            code_str = str(code)
            try:
                enum_code = ErrorCode(code_str)
            except ValueError:
                enum_code = None

        self.code = code_str
        self.status_code = (
            status_code
            if status_code is not None
            else (ERROR_STATUS_MAP[enum_code] if enum_code is not None else 400)
        )
        self.message = (
            message
            if message is not None
            else (ERROR_DEFAULT_MESSAGES[enum_code] if enum_code is not None else "请求处理失败")
        )
        self.details: dict[str, Any] = dict(details) if details is not None else {}
        super().__init__(self.message)


def error_response(
    status_code: int,
    code: ErrorCode | str,
    message: str,
    details: dict[str, Any] | None = None,
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={
            "error": {
                "code": code.value if isinstance(code, ErrorCode) else str(code),
                "message": message,
                "details": details if details is not None else {},
            }
        },
    )


def _format_validation_fields(exc: RequestValidationError) -> list[dict[str, str]]:
    fields: list[dict[str, str]] = []
    for err in exc.errors():
        loc = err.get("loc", ())
        parts = [str(part) for part in loc if part not in {"body", "query", "path"}]
        if not parts and loc:
            parts = [str(loc[-1])]
        field_name = ".".join(parts) if parts else "request"
        fields.append(
            {
                "field": field_name,
                "reason": str(err.get("msg", "格式不正确")),
            }
        )
    return fields


def register_exception_handlers(app: FastAPI) -> None:
    """Register unified exception handlers on the FastAPI application."""

    @app.exception_handler(AppError)
    async def handle_app_error(_request: Request, exc: AppError) -> JSONResponse:
        return error_response(
            status_code=exc.status_code,
            code=exc.code,
            message=exc.message,
            details=exc.details,
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        _request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        return error_response(
            status_code=400,
            code=ErrorCode.VALIDATION_FAILED,
            message=ERROR_DEFAULT_MESSAGES[ErrorCode.VALIDATION_FAILED],
            details={"fields": _format_validation_fields(exc)},
        )

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_exception(
        _request: Request, exc: StarletteHTTPException
    ) -> JSONResponse:
        status_map: dict[int, tuple[ErrorCode, str]] = {
            400: (ErrorCode.VALIDATION_FAILED, ERROR_DEFAULT_MESSAGES[ErrorCode.VALIDATION_FAILED]),
            401: (ErrorCode.AUTH_REQUIRED, ERROR_DEFAULT_MESSAGES[ErrorCode.AUTH_REQUIRED]),
            403: (ErrorCode.FORBIDDEN, ERROR_DEFAULT_MESSAGES[ErrorCode.FORBIDDEN]),
            404: (ErrorCode.NOT_FOUND, ERROR_DEFAULT_MESSAGES[ErrorCode.NOT_FOUND]),
            405: (ErrorCode.METHOD_NOT_ALLOWED, ERROR_DEFAULT_MESSAGES[ErrorCode.METHOD_NOT_ALLOWED]),
            413: (ErrorCode.FILE_TOO_LARGE, ERROR_DEFAULT_MESSAGES[ErrorCode.FILE_TOO_LARGE]),
            429: (ErrorCode.RATE_LIMITED, ERROR_DEFAULT_MESSAGES[ErrorCode.RATE_LIMITED]),
        }
        if exc.status_code in status_map:
            code, message = status_map[exc.status_code]
            return error_response(status_code=exc.status_code, code=code, message=message)
        if exc.status_code >= 500:
            return error_response(
                status_code=500,
                code=ErrorCode.INTERNAL_ERROR,
                message=ERROR_DEFAULT_MESSAGES[ErrorCode.INTERNAL_ERROR],
            )
        return error_response(
            status_code=exc.status_code,
            code=ErrorCode.VALIDATION_FAILED,
            message=str(exc.detail) if exc.detail else "请求失败",
        )

    @app.exception_handler(Exception)
    async def handle_unexpected_error(_request: Request, exc: Exception) -> JSONResponse:
        logger.exception("Unhandled exception: %s", type(exc).__name__)
        return error_response(
            status_code=500,
            code=ErrorCode.INTERNAL_ERROR,
            message=ERROR_DEFAULT_MESSAGES[ErrorCode.INTERNAL_ERROR],
        )
