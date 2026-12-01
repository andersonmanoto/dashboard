"""
Roteamento de leads por canal (contrato: docs/lead-channel-routing-contrato-backend.md).

Decide, de forma independente pra cada canal (email, sms, nuyu, salesbound),
se um lead entra na fila daquele canal:

- só regras ativas e vigentes do canal, do mesmo lead_type do lead
  (neworder e abandon nunca se misturam);
- uma regra casa quando, em cada dimensão (rede, nicho, produto, potes,
  ticket, idioma), ela é NULL ("todos") ou igual ao valor do lead. Lead sem
  valor numa dimensão só casa regra NULL nela;
- entre as que casam, vence a mais específica (mais dimensões preenchidas),
  depois a de maior priority, depois a criada por último;
- sem regra que case, ou canal inativo/inexistente: o lead não entra.

O critério próprio de cada canal (Nuyu com upsell, AWeber BG/DS24 só front,
listas do SMS/AWeber) continua no EventProcessor; a regra entra por cima.

Com o roteamento desligado (LEAD_ROUTING_ENABLED=false, o padrão) tudo passa,
igual ao comportamento antes do contrato. Ligado, mas sem conseguir ler as
regras (tabelas ainda não criadas, Supabase fora): usa a última leitura boa;
se nunca leu nenhuma, deixa passar (fail-open) e loga erro -- o seed de
go-live é catch-all em todos os canais, então "deixar passar" é o mesmo que
a regra faria.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Optional

from loguru import logger

CHANNEL_EMAIL = "email"
CHANNEL_SMS = "sms"
CHANNEL_NUYU = "nuyu"
CHANNEL_SALESBOUND = "salesbound"

LEAD_NEWORDER = "neworder"
LEAD_ABANDON = "abandon"

# Dimensões opcionais da regra, na ordem do contrato.
DIMENSIONS = ("network_id", "niche_id", "product_id", "quantity", "ticket", "language")


def _norm(dim: str, value):
    """Valor comparável: ids/textos como str; idioma e ticket sem caixa."""
    if value is None:
        return None
    if dim == "quantity":
        try:
            return int(value)
        except (TypeError, ValueError):
            return None
    text = str(value).strip()
    if not text:
        return None
    if dim in ("language", "ticket"):
        return text.upper()
    return text.lower()


def _parse_ts(value) -> Optional[datetime]:
    if not value:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        ts = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


@dataclass(frozen=True)
class LeadContext:
    """Valores do lead usados no match (None = sem valor naquela dimensão)."""

    lead_type: str
    network_id: Optional[str] = None
    niche_id: Optional[str] = None
    product_id: Optional[str] = None
    quantity: Optional[int] = None
    ticket: Optional[str] = None
    language: Optional[str] = None

    def value(self, dim: str):
        return _norm(dim, getattr(self, dim))


@dataclass(frozen=True)
class Rule:
    id: str
    channel_id: str
    lead_type: str
    network_id: Optional[str] = None
    niche_id: Optional[str] = None
    product_id: Optional[str] = None
    quantity: Optional[int] = None
    ticket: Optional[str] = None
    language: Optional[str] = None
    priority: int = 0
    is_active: bool = True
    starts_at: Optional[datetime] = None
    ends_at: Optional[datetime] = None
    created_at: Optional[datetime] = None

    @classmethod
    def from_row(cls, row: dict) -> "Rule":
        return cls(
            id=str(row["id"]),
            channel_id=str(row["channel_id"]),
            lead_type=row["lead_type"],
            network_id=row.get("network_id"),
            niche_id=row.get("niche_id"),
            product_id=row.get("product_id"),
            quantity=row.get("quantity"),
            ticket=row.get("ticket"),
            language=row.get("language"),
            priority=row.get("priority") or 0,
            is_active=row.get("is_active", True) is not False,
            starts_at=_parse_ts(row.get("starts_at")),
            ends_at=_parse_ts(row.get("ends_at")),
            created_at=_parse_ts(row.get("created_at")),
        )

    def value(self, dim: str):
        return _norm(dim, getattr(self, dim))

    @property
    def specificity(self) -> int:
        return sum(1 for dim in DIMENSIONS if self.value(dim) is not None)

    def is_current(self, now: datetime) -> bool:
        if not self.is_active:
            return False
        if self.starts_at and self.starts_at > now:
            return False
        if self.ends_at and self.ends_at <= now:
            return False
        return True

    def matches(self, ctx: LeadContext) -> bool:
        for dim in DIMENSIONS:
            wanted = self.value(dim)
            if wanted is not None and wanted != ctx.value(dim):
                return False
        return True


_EPOCH = datetime.min.replace(tzinfo=timezone.utc)


def pick_rule(
    rules: list[Rule], ctx: LeadContext, now: Optional[datetime] = None
) -> Optional[Rule]:
    """
    Regra vencedora entre as de UM canal, ou None se nenhuma casa.
    Pré-filtro por lead_type, depois especificidade > priority > created_at.
    """
    now = now or datetime.now(timezone.utc)
    candidates = [
        r
        for r in rules
        if r.lead_type == ctx.lead_type and r.is_current(now) and r.matches(ctx)
    ]
    if not candidates:
        return None
    return max(
        candidates,
        key=lambda r: (r.specificity, r.priority, r.created_at or _EPOCH),
    )


@dataclass(frozen=True)
class RoutingDecision:
    allowed: bool
    rule_id: Optional[str] = None
    reason: str = ""


@dataclass(frozen=True)
class RoutingConfig:
    """channels ativos (slug -> id) e regras agrupadas por channel_id."""

    active_channels: dict[str, str]
    rules_by_channel: dict[str, list[Rule]]

    @classmethod
    def from_rows(cls, channels: list[dict], rules: list[dict]) -> "RoutingConfig":
        active = {
            row["slug"]: str(row["id"])
            for row in channels
            if row.get("is_active", True) is not False
        }
        by_channel: dict[str, list[Rule]] = {}
        for row in rules:
            rule = Rule.from_row(row)
            by_channel.setdefault(rule.channel_id, []).append(rule)
        return cls(active_channels=active, rules_by_channel=by_channel)


class LeadRouter:
    """
    Avalia as regras de canal com cache curto (as regras mudam pelo painel;
    ~200 linhas no total, então lê tudo de uma vez a cada `ttl_seconds`).

    loader: função sem argumentos que devolve (channels, rules) como listas
    de dicts -- DatabaseRepository.fetch_lead_routing_config em produção.
    """

    def __init__(
        self,
        loader: Callable[[], tuple[list[dict], list[dict]]],
        enabled: bool = False,
        ttl_seconds: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._loader = loader
        self.enabled = enabled
        self._ttl = ttl_seconds
        self._clock = clock
        self._config: Optional[RoutingConfig] = None
        self._loaded_at: Optional[float] = None
        self._lock = threading.Lock()

    def _get_config(self) -> Optional[RoutingConfig]:
        now = self._clock()
        if self._config is not None and self._loaded_at is not None:
            if now - self._loaded_at < self._ttl:
                return self._config
        with self._lock:
            if (
                self._config is not None
                and self._loaded_at is not None
                and self._clock() - self._loaded_at < self._ttl
            ):
                return self._config
            try:
                channels, rules = self._loader()
                self._config = RoutingConfig.from_rows(channels, rules)
                self._loaded_at = self._clock()
            except Exception:
                logger.exception(
                    "Roteamento de leads: falha ao ler channels/lead_channel_rules"
                    + (" (usando a última leitura)" if self._config else "")
                )
                # Não martela o banco: tenta de novo só depois do TTL
                if self._config is not None:
                    self._loaded_at = self._clock()
            return self._config

    def decide(self, channel: str, ctx: LeadContext) -> RoutingDecision:
        if not self.enabled:
            return RoutingDecision(True, reason="roteamento_desligado")
        config = self._get_config()
        if config is None:
            return RoutingDecision(True, reason="regras_indisponiveis")
        channel_id = config.active_channels.get(channel)
        if not channel_id:
            return RoutingDecision(False, reason="canal_inativo")
        rule = pick_rule(config.rules_by_channel.get(channel_id, []), ctx)
        if rule is None:
            return RoutingDecision(False, reason="sem_regra")
        return RoutingDecision(True, rule_id=rule.id, reason="regra")

    def allows(self, channel: str, ctx: LeadContext, context: str = "") -> bool:
        """decide() com log sem PII (canal, regra, motivo, id do lead)."""
        decision = self.decide(channel, ctx)
        if self.enabled:
            if decision.allowed:
                logger.debug(
                    f"Roteamento: {channel} aceita {ctx.lead_type} "
                    f"(regra {decision.rule_id or decision.reason}) | {context}"
                )
            else:
                logger.info(
                    f"Roteamento: {channel} não recebe {ctx.lead_type} "
                    f"({decision.reason}) | {context}"
                )
        return decision.allowed


ALLOW_ALL = LeadRouter(loader=lambda: ([], []), enabled=False)
