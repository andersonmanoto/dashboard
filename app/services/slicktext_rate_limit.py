"""
Limite de requisições da SlickText no input de leads em lote.

A API informa em toda resposta (conferido em 22/12/2026):
  x-ratelimit: 480            requisições por minuto
  x-ratelimit-remaining: 479  quanto resta na janela
  x-ratelimit-reset: 55       segundos até a janela zerar

O lote para quando restam RESERVE requisições, pra sobrar cota pros envios
automáticos (compra aprovada e abandono) que usam a mesma conta, e espera a
janela zerar. Se mesmo assim vier 429, espera e repete a mesma requisição.
"""

import asyncio
import time
from typing import Awaitable, Callable, Optional

import httpx
from loguru import logger

RESERVE = 40
RESET_MARGIN_SECONDS = 1.0
DEFAULT_RESET_SECONDS = 60.0  # 429 sem header
MAX_RESET_SECONDS = 60.0
RATE_LIMIT_ATTEMPTS = 2  # a requisição + 1 repetição depois da espera


class RateLimitedError(Exception):
    """429 mesmo depois de esperar a janela zerar."""


def _number(value: Optional[str]) -> Optional[float]:
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return None


class RateLimiter:
    """Cota de uma conta (brand_id), alimentada pelos headers das respostas."""

    def __init__(self, brand_id: str):
        self.brand_id = brand_id
        self.remaining: Optional[int] = None  # None = ainda não sabe
        self.reset_at = 0.0  # time.monotonic()

    def seconds_until_available(self) -> float:
        """0 se dá pra enviar agora; senão, quanto falta pra janela zerar."""
        wait = self.reset_at - time.monotonic()
        if wait <= 0:
            self.remaining = None  # janela nova: a próxima resposta diz a cota
            return 0.0
        if self.remaining is None or self.remaining > RESERVE:
            return 0.0
        return wait

    async def _acquire(self) -> None:
        while (wait := self.seconds_until_available()) > 0:
            await asyncio.sleep(wait)
        if self.remaining is not None:
            self.remaining -= 1

    def _observe(self, response: httpx.Response) -> None:
        reset = _number(response.headers.get("x-ratelimit-reset"))
        if response.status_code == 429:
            remaining: Optional[float] = 0
            if reset is None:
                reset = _number(response.headers.get("retry-after"))
            if reset is None:
                reset = DEFAULT_RESET_SECONDS
        else:
            remaining = _number(response.headers.get("x-ratelimit-remaining"))
        if remaining is None or reset is None:
            return
        reset_at = (
            time.monotonic() + min(reset, MAX_RESET_SECONDS) + RESET_MARGIN_SECONDS
        )
        if self.remaining is not None and time.monotonic() < self.reset_at:
            # respostas em paralelo chegam fora de ordem: vale a menor cota
            remaining = min(remaining, self.remaining)
        self.remaining = int(remaining)
        self.reset_at = reset_at

    async def request(
        self, send: Callable[[], Awaitable[httpx.Response]]
    ) -> httpx.Response:
        for attempt in range(1, RATE_LIMIT_ATTEMPTS + 1):
            await self._acquire()
            response = await send()
            self._observe(response)
            if response.status_code != 429:
                return response
            logger.warning(
                f"[SlickText] 429 no brand {self.brand_id} "
                f"(tentativa {attempt}/{RATE_LIMIT_ATTEMPTS})."
            )
        raise RateLimitedError(self.brand_id)


_limiters: dict[str, RateLimiter] = {}


def limiter_for(brand_id: str) -> RateLimiter:
    """O mesmo limitador pra todas as rodadas do processo (a cota é da conta)."""
    return _limiters.setdefault(str(brand_id), RateLimiter(str(brand_id)))
