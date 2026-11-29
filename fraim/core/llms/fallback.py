# SPDX-License-Identifier: MIT
# Copyright (c) 2025 Resourcely Inc.

"""Provider fallback support for LLM calls.

When one provider is unavailable (outage, rate limiting, exhausted quota, bad or missing credentials, retired
model), the LiteLLM wrapper can hand the request to the next model in a configured chain instead of failing the
whole scan.

This module holds the pieces that are independent of the actual LiteLLM call:

* ``is_provider_failure`` decides whether an error means "this provider can't serve us right now" (fall back) as
  opposed to "our request is wrong" (fail fast: another provider will not fix it).
* ``ProviderHealth`` remembers which models are unavailable so that a dead provider isn't retried, with full
  backoff, on every one of the hundreds of chunk requests a scan makes.
* ``AllProvidersFailedError`` is raised once every model in the chain has failed.
"""

import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass

import httpx
from litellm.exceptions import (
    APIConnectionError,
    AuthenticationError,
    BudgetExceededError,
    ContextWindowExceededError,
    InternalServerError,
    NotFoundError,
    PermissionDeniedError,
    RateLimitError,
    ServiceUnavailableError,
    Timeout,
)

from fraim.core.utils.retry.http import is_quota_cap_error, should_retry_request

# Errors that will not fix themselves: bad/missing credentials, retired or unknown model, exhausted quota.
# A model that fails this way is skipped for the rest of the run.
_PERSISTENT_TYPES = (AuthenticationError, PermissionDeniedError, NotFoundError, BudgetExceededError)
_PERSISTENT_STATUS_CODES = (401, 403, 404)

# Errors that mean "this provider can't serve us" but may well recover shortly.
_TRANSIENT_TYPES = (
    RateLimitError,
    ServiceUnavailableError,
    InternalServerError,
    APIConnectionError,
    Timeout,
    httpx.TransportError,
    ContextWindowExceededError,
)

# How long a model that failed transiently before moving on
DEFAULT_COOLDOWN_SECONDS = 60.0


def _status_code(exc: BaseException) -> int | None:
    """Best-effort extraction of an HTTP status code from an exception."""
    code = getattr(exc, "status_code", None)
    if isinstance(code, int):
        return code
    response = getattr(exc, "response", None)
    code = getattr(response, "status_code", None) or getattr(response, "status", None)
    return code if isinstance(code, int) else None


def is_persistent_failure(exc: BaseException) -> bool:
    """True if the error will not go away by waiting (quota, credentials, unknown model)."""
    return (
        is_quota_cap_error(exc) or isinstance(exc, _PERSISTENT_TYPES) or _status_code(exc) in _PERSISTENT_STATUS_CODES
    )


def is_provider_failure(exc: BaseException) -> bool:
    """Decide whether an error should trigger fallback to the next provider.

    Fall back on errors that are about the *provider*: outages, rate limits, timeouts, connection failures,
    exhausted quota, bad credentials, unknown/retired models and malformed responses. Do NOT fall back on errors
    that are about *our request* (for example a 400 caused by an invalid prompt) or on bugs in our own code,
    because trying another provider cannot fix those and would just hide them.
    """
    if is_persistent_failure(exc):
        return True
    if isinstance(exc, _TRANSIENT_TYPES):
        return True
    # Covers HTTP 408/409/429/5xx and transport errors coming from non-LiteLLM sources.
    return should_retry_request(exc)


@dataclass(frozen=True)
class ProviderAttempt:
    """One failed attempt against a model in the fallback chain."""

    model: str
    error: BaseException

    def summary(self) -> str:
        message = getattr(self.error, "message", None) or str(self.error)
        first_line = message.strip().splitlines()[0] if message.strip() else ""
        return f"{self.model}: {type(self.error).__name__}: {first_line[:200]}"


class AllProvidersFailedError(Exception):
    """Raised when every model in the fallback chain has failed."""

    def __init__(self, attempts: list[ProviderAttempt]) -> None:
        self.attempts = attempts
        lines = "; ".join(a.summary() for a in attempts) or "no providers available"
        super().__init__(f"All LLM providers failed. {lines}")


class ProviderHealth:
    """Tracks which models in a fallback chain are currently usable.

    A single instance is shared by an LLM and all the copies made by ``with_tools``, so a provider that has been
    found dead stays skipped across the whole scan.
    """

    def __init__(
        self,
        cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.cooldown_seconds = cooldown_seconds
        self._clock = clock
        self._persistent: dict[str, BaseException] = {}
        self._cooldown_until: dict[str, float] = {}
        self._last_error: dict[str, BaseException] = {}
        self.successes: Counter[str] = Counter()
        self.failures: Counter[str] = Counter()

    def is_available(self, model: str) -> bool:
        if model in self._persistent:
            return False
        return self._clock() >= self._cooldown_until.get(model, 0.0)

    def is_permanently_unavailable(self, model: str) -> bool:
        return model in self._persistent

    def record_success(self, model: str) -> None:
        self.successes[model] += 1
        self._cooldown_until.pop(model, None)

    def record_failure(self, model: str, exc: BaseException) -> None:
        self.failures[model] += 1
        self._last_error[model] = exc
        if is_persistent_failure(exc):
            self._persistent[model] = exc
        else:
            self._cooldown_until[model] = self._clock() + self.cooldown_seconds

    def last_error(self, model: str) -> BaseException | None:
        return self._last_error.get(model)
