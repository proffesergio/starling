from fastapi import Request
from fastapi.responses import JSONResponse


class ProblemException(Exception):
    """RFC 7807 problem detail carried as an exception."""

    def __init__(
        self,
        status: int,
        title: str,
        detail: str | None = None,
        type_uri: str = "about:blank",
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(title)
        self.status = status
        self.title = title
        self.detail = detail
        self.type_uri = type_uri
        self.headers = headers or {}


async def problem_exception_handler(
    _request: Request, exc: ProblemException
) -> JSONResponse:
    body: dict[str, object] = {
        "type": exc.type_uri,
        "title": exc.title,
        "status": exc.status,
    }
    if exc.detail:
        body["detail"] = exc.detail
    return JSONResponse(
        status_code=exc.status,
        content=body,
        headers=exc.headers,
        media_type="application/problem+json",
    )


async def unhandled_exception_handler(_request: Request, _exc: Exception) -> JSONResponse:
    return JSONResponse(
        status_code=500,
        content={
            "type": "about:blank",
            "title": "Internal server error",
            "status": 500,
        },
        media_type="application/problem+json",
    )
