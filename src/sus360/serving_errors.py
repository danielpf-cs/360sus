"""Shared serving exception types used by the CLI and approval module."""


class ServingError(ValueError):
    """Sanitized serving-domain error safe to display at the CLI boundary."""
