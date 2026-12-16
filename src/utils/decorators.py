from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass
import functools
import logging
import random
import time
from typing import Any, Callable, TYPE_CHECKING

from src.utils.errors import ProviderTimeoutError, RETRYABLE_ERRORS

if TYPE_CHECKING:
    from src.agent.llm.contract import GenerationResult

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RetryEvent:
    """Registro estructurado de un reintento ante falla transitoria."""

    attempt: int
    error_type: str
    message: str
    next_delay_seconds: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class CallOutcome:
    """Resultado de una llamada envuelta con política de retries."""

    result: GenerationResult
    attempts: int
    retries: tuple[RetryEvent, ...]


def retry_log(event: RetryEvent) -> None:
    """Registra en log cada reintento antes de aplicar el backoff."""
    logger.debug("Retry event: %s", event.to_dict())
    logger.warning(
        "Intento %d fallido (%s). Reintentando en %.2fs...",
        event.attempt,
        event.error_type,
        event.next_delay_seconds,
    )


def _compute_delay(base_delay_seconds: float, attempt: int, jitter: bool) -> float:
    """Calcula espera exponencial con jitter opcional."""
    delay = base_delay_seconds * (2 ** (attempt - 1))
    if jitter:
        delay *= random.uniform(0.8, 1.2)
    return delay


def retry_backoff(
    max_retries: int = 3,
    base_delay_seconds: float = 0.3,
    *,
    jitter: bool = True,
    on_retry: Callable[[RetryEvent], None] | None = retry_log,
) -> Callable:
    """Decorador síncrono con backoff exponencial solo para RETRYABLE_ERRORS."""

    def decorator(func: Callable) -> Callable:
        @functools.wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> CallOutcome:
            retries: list[RetryEvent] = []
            for attempt in range(1, max_retries + 2):
                try:
                    result = func(*args, **kwargs)
                    return CallOutcome(
                        result=result,
                        attempts=attempt,
                        retries=tuple(retries),
                    )
                except RETRYABLE_ERRORS as exc:
                    if attempt > max_retries:
                        raise
                    delay = _compute_delay(base_delay_seconds, attempt, jitter)
                    event = RetryEvent(
                        attempt=attempt,
                        error_type=type(exc).__name__,
                        message=str(exc),
                        next_delay_seconds=round(delay, 4),
                    )
                    retries.append(event)
                    if on_retry:
                        on_retry(event)
                    time.sleep(delay)

            raise RuntimeError("Estado inalcanzable en retry_backoff")

        return wrapper

    return decorator


def aretry_backoff(
    max_retries: int = 3,
    base_delay_seconds: float = 0.3,
    *,
    jitter: bool = True,
    on_retry: Callable[[RetryEvent], None] | None = retry_log,
    timeout_seconds: float | None = None,
) -> Callable:
    """Decorador asíncrono con timeout opcional y backoff no bloqueante para RETRYABLE_ERRORS."""

    def decorator(func: Callable) -> Callable:
        @functools.wraps(func)
        async def wrapper(*args: Any, **kwargs: Any) -> CallOutcome:
            retries: list[RetryEvent] = []
            for attempt in range(1, max_retries + 2):
                try:
                    coro = func(*args, **kwargs)
                    result = (
                        await asyncio.wait_for(coro, timeout=timeout_seconds)
                        if timeout_seconds is not None
                        else await coro
                    )
                    return CallOutcome(
                        result=result,
                        attempts=attempt,
                        retries=tuple(retries),
                    )
                except (asyncio.TimeoutError, *RETRYABLE_ERRORS) as exc:
                    error = (
                        ProviderTimeoutError(
                            f"La llamada superó {timeout_seconds:.2f} segundos"
                        )
                        if isinstance(exc, asyncio.TimeoutError) and timeout_seconds is not None
                        else exc
                    )
                    if attempt > max_retries:
                        raise error from exc

                    delay = _compute_delay(base_delay_seconds, attempt, jitter)
                    event = RetryEvent(
                        attempt=attempt,
                        error_type=type(error).__name__,
                        message=str(error),
                        next_delay_seconds=round(delay, 4),
                    )
                    retries.append(event)
                    if on_retry:
                        on_retry(event)
                    await asyncio.sleep(delay)

            raise RuntimeError("Estado inalcanzable en aretry_backoff")

        return wrapper

    return decorator