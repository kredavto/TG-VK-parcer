"""HTTP-клиент с ограничением скорости, повторами и вежливыми заголовками."""

from __future__ import annotations

import logging
import random
import time
from typing import Any

import httpx

logger = logging.getLogger(__name__)


class RateLimiter:
    """Простой ограничитель скорости: не более N запросов в секунду."""

    def __init__(self, rate_per_second: float = 1.0) -> None:
        self.min_interval = 1.0 / rate_per_second if rate_per_second > 0 else 0.0
        self._last_call = 0.0

    def wait(self) -> None:
        if self.min_interval <= 0:
            return
        elapsed = time.monotonic() - self._last_call
        remaining = self.min_interval - elapsed
        if remaining > 0:
            time.sleep(remaining + random.uniform(0, self.min_interval * 0.15))
        self._last_call = time.monotonic()


class HttpClient:
    """Обёртка над httpx.Client с ретраями, rate-limit и обработкой ошибок."""

    def __init__(
        self,
        *,
        user_agent: str,
        rate_limit: float = 1.0,
        timeout: float = 25.0,
        max_retries: int = 3,
        proxy: str | None = None,
    ) -> None:
        self.limiter = RateLimiter(rate_limit)
        self.max_retries = max_retries
        self._client = httpx.Client(
            headers={
                "User-Agent": user_agent,
                "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
                "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
            },
            timeout=timeout,
            follow_redirects=True,
            proxy=proxy,
        )
        self.request_count = 0

    def get(self, url: str, **kwargs: Any) -> httpx.Response:
        """GET с ретраями на сетевых ошибках и 5xx."""
        last_error: Exception | None = None

        for attempt in range(1, self.max_retries + 1):
            self.limiter.wait()
            try:
                response = self._client.get(url, **kwargs)
                self.request_count += 1
            except httpx.HTTPError as exc:
                last_error = exc
                logger.warning("Сетевая ошибка (%s/%s) для %s: %s", attempt, self.max_retries, url, exc)
            else:
                if response.status_code < 500:
                    return response
                last_error = httpx.HTTPStatusError(
                    f"HTTP {response.status_code}",
                    request=response.request,
                    response=response,
                )
                logger.warning("Ответ %s (%s/%s) для %s", response.status_code, attempt, self.max_retries, url)

            if attempt < self.max_retries:
                time.sleep(min(2 ** attempt, 8) + random.uniform(0, 1))

        raise RuntimeError(f"Не удалось получить {url}: {last_error}")

    def get_json(self, url: str, **kwargs: Any) -> dict[str, Any]:
        response = self.get(url, **kwargs)
        response.raise_for_status()
        return response.json()

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "HttpClient":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()
