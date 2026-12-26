"""Stable problem responses for public API failures."""
from dataclasses import dataclass
from uuid import uuid4

from fastapi.responses import JSONResponse


@dataclass
class ApiProblem(Exception):
    status: int
    code: str
    title: str
    detail: str
    retryable: bool = False


def problem_response(exc: ApiProblem) -> JSONResponse:
    return JSONResponse(status_code=exc.status, media_type="application/problem+json", content={
        "type": f"urn:360sus:problem:{exc.code.lower()}", "title": exc.title,
        "status": exc.status, "code": exc.code, "detail": exc.detail,
        "request_id": str(uuid4()), "retryable": exc.retryable,
    })
