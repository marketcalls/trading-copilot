"""Errors raised by the chart services, each carrying its HTTP mapping.

The routes translate them one to one: ``status_code`` and ``error_type`` go
straight into the JSON answer, ``hints`` tell a proposer how to fix a
rejected anchor, and a conflict carries the current record so the client
can re-render without another round trip.
"""

from __future__ import annotations

from typing import Any


class ChartError(Exception):
    """Base class. ``error_type`` is the machine-readable code in API answers."""

    status_code: int = 400
    error_type: str = "invalid_request"

    def __init__(self, message: str, *, hints: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.hints = hints or {}


class ChartValidationError(ChartError):
    """The request is malformed or names something invalid (HTTP 400)."""


class GeometryError(ChartValidationError):
    """An anchor is not on a real bar, or a price is too far from the bars."""

    error_type = "invalid_geometry"


class PayloadTooLargeError(ChartValidationError):
    """The request body is over the route's limit (HTTP 413)."""

    status_code = 413
    error_type = "payload_too_large"


class NotFoundError(ChartError):
    status_code = 404
    error_type = "not_found"


class ConflictError(ChartError):
    """A 409. ``current`` is the record as it is now (annotation or chart state)."""

    status_code = 409
    error_type = "conflict"

    def __init__(self, message: str, *, current: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.current = current


class VersionConflictError(ConflictError):
    error_type = "version_conflict"


class InvalidTransitionError(ConflictError):
    """The status machine does not allow this change from the current status."""

    error_type = "invalid_transition"
