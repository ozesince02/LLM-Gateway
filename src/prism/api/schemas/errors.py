"""The gateway's error body shape, per docs/API_CONTRACT.md §Error Responses:

    {"error": {"message": ..., "type": ..., "code": ...}}

Every rejection returns this same shape with a distinct, documented `type`/
`code` pair so a caller can branch on the failure reason programmatically.
"""

from __future__ import annotations

from fastapi.responses import JSONResponse


def error_response(status_code: int, message: str, error_type: str, code: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"error": {"message": message, "type": error_type, "code": code}},
    )
