"""Exceptions raised by the client."""


class NokhadaError(Exception):
    """Base class."""

    def __init__(self, message: str, status: int = 0, detail=None) -> None:
        super().__init__(message)
        self.status = status
        self.detail = detail


class AuthError(NokhadaError):
    """401 / 403: the token is missing, invalid, revoked or lacks the right (write scope, QPU)."""


class NotFound(NokhadaError):
    """404: unknown QPU (or a QPU this token may not see)."""


class InvalidPayload(NokhadaError):
    """400 / 422: the server rejected the request body or a parameter."""


class Unavailable(NokhadaError):
    """The server could not be reached, or kept answering 5xx / 429, after every retry."""


class IncompatibleServer(NokhadaError):
    """The dashboard and this client speak different API versions: upgrade the older of the two."""


class QueueFull(NokhadaError):
    """The local send queue is full and did not drain in time."""
