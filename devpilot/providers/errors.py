"""One set of exceptions for every model provider, so callers never handle SDK types."""

from typing import Any

from devpilot.providers.base import ProviderError


class TransientProviderError(ProviderError):
    """Worth retrying: the same request may succeed later."""


class RateLimitedError(TransientProviderError):
    pass


class ProviderTimeoutError(TransientProviderError):
    pass


class ProviderUnavailableError(TransientProviderError):
    pass


class AuthenticationError(ProviderError):
    pass


class QuotaExhaustedError(ProviderError):
    """Out of credit or out of daily quota. Retrying within a run doesn't help."""


class InvalidRequestError(ProviderError):
    pass


QUOTA_HINTS = ("credit balance", "billing", "perday", "per day", "insufficient_quota")


def _status(exc: BaseException) -> int | None:
    for name in ("status_code", "code"):
        value: Any = getattr(exc, name, None)
        if isinstance(value, int):
            return value
    return None


def normalize_error(exc: BaseException) -> ProviderError:
    """Map an SDK or network exception to a ProviderError subclass."""
    if isinstance(exc, ProviderError) and type(exc) is not ProviderError:
        return exc
    message = f"{type(exc).__name__}: {exc}" if not isinstance(exc, ProviderError) else str(exc)
    lowered = message.lower()
    status = _status(exc)
    if any(hint in lowered for hint in QUOTA_HINTS):
        return QuotaExhaustedError(message)
    if status in {401, 403}:
        return AuthenticationError(message)
    if status == 429:
        return RateLimitedError(message)
    if status == 408 or "timeout" in lowered or "timed out" in lowered:
        return ProviderTimeoutError(message)
    if status is not None and status >= 500:
        return ProviderUnavailableError(message)
    if status is not None and status >= 400:
        return InvalidRequestError(message)
    if "connection" in type(exc).__name__.lower() or "cannot reach" in lowered:
        return ProviderUnavailableError(message)
    return exc if isinstance(exc, ProviderError) else ProviderError(message)
