"""Application errors, built on FastAPI's HTTPException.

Services raise these; FastAPI's built-in HTTPException handler turns them into
`{"detail": "..."}` responses with the right status code. Routes never catch them.
"""

from fastapi import HTTPException, status


class AppError(HTTPException):
    status_code: int = status.HTTP_400_BAD_REQUEST

    def __init__(self, detail: str) -> None:
        super().__init__(status_code=self.status_code, detail=detail)


class NotFoundError(AppError):
    status_code = status.HTTP_404_NOT_FOUND


class ConflictError(AppError):
    status_code = status.HTTP_409_CONFLICT


class DomainValidationError(AppError):
    status_code = status.HTTP_422_UNPROCESSABLE_CONTENT


class ServiceUnavailableError(AppError):
    """A dependency that is not the client's fault cannot serve the request right now (e.g. media)."""

    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
