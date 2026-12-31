"""错误码与统一错误响应（06 §1）。"""

from __future__ import annotations

from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse


class ApiError(Exception):
    def __init__(self, code: str, message: str, detail: dict[str, Any] | None = None) -> None:
        self.code = code
        self.message = message
        self.detail = detail or {}
        super().__init__(message)


HTTP_STATUS = {
    "TL-4001": 400,
    "TL-4002": 409,
    "TL-4041": 404,
    "TL-4091": 409,
    "TL-4092": 409,
    "TL-4093": 409,
    "TL-4221": 422,
    "TL-5001": 500,
    "TL-5002": 500,
    "TL-5031": 503,
    "TL-5041": 504,
}


async def api_error_handler(request: Request, exc: ApiError) -> JSONResponse:
    return JSONResponse(
        status_code=HTTP_STATUS.get(exc.code, 500),
        content={
            "code": exc.code,
            "message": exc.message,
            "detail": exc.detail,
            "trace_id": request.headers.get("x-trace-id", "-"),
        },
    )
