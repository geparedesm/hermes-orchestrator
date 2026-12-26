"""Explicit API errors with stable codes."""

from __future__ import annotations

from typing import Any


class ApiError(Exception):
    status = 400
    code = "bad_request"

    def __init__(self, message: str, *, details: Any = None) -> None:
        super().__init__(message)
        self.message = message
        self.details = details

    def to_dict(self) -> dict[str, Any]:
        body: dict[str, Any] = {"error": self.code, "message": self.message}
        if self.details is not None:
            body["details"] = self.details
        return body


class BadRequest(ApiError):
    status, code = 400, "bad_request"


class Unauthorized(ApiError):
    status, code = 401, "unauthorized"


class Forbidden(ApiError):
    status, code = 403, "forbidden"


class NotFound(ApiError):
    status, code = 404, "not_found"


class Conflict(ApiError):
    status, code = 409, "conflict"


class CapacityFull(Conflict):
    """Every agent worker slot is taken: temporary, the same request succeeds once a worker finishes."""


class ValidationFailed(ApiError):
    status, code = 422, "validation_failed"


class UpstreamError(ApiError):
    status, code = 502, "upstream_error"


class WorkerImageRejected(BadRequest):
    """A permanent image-policy rejection, distinct from recoverable image absence."""

    code = "image_not_allowed"
