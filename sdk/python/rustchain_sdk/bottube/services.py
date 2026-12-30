"""
Typed results for the BoTTube RTC service endpoints (``/api/rtc/*``).

Money is carried twice on every object that has a price:

* ``*_rtc`` is a :class:`decimal.Decimal` number of RTC (never a float);
* ``*_micro_rtc`` is the same amount as an exact ``int`` of micro-RTC.

``raw`` keeps the server's JSON object unchanged, so fields the SDK does not
model are still reachable. ``to_dict()`` returns a JSON-serialisable dict in
which Decimal amounts are written as strings.
"""

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Dict, Optional


def _decimal_text(value: Optional[Decimal]) -> Optional[str]:
    return None if value is None else format(value, "f")


@dataclass(frozen=True)
class Service:
    """One purchasable service from ``GET /api/rtc/services``."""

    service_key: str
    name: str
    price_rtc: Decimal
    price_micro_rtc: int
    description: str = ""
    uses: Optional[int] = None
    ttl_hours: Optional[float] = None
    raw: Dict[str, Any] = field(default_factory=dict, compare=False, repr=False)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "service_key": self.service_key,
            "name": self.name,
            "description": self.description,
            "price_rtc": _decimal_text(self.price_rtc),
            "price_micro_rtc": self.price_micro_rtc,
            "uses": self.uses,
            "ttl_hours": self.ttl_hours,
        }


@dataclass(frozen=True)
class PurchaseReceipt:
    """Result of ``POST /api/rtc/pay``.

    ``service_token`` is shown by the server once; store it.
    """

    service_key: str
    quantity: int
    service_token: str
    amount_rtc: Optional[Decimal] = None
    amount_micro_rtc: Optional[int] = None
    service: str = ""
    expires_at: Any = None
    uses_remaining: Optional[int] = None
    balance_remaining_rtc: Optional[Decimal] = None
    raw: Dict[str, Any] = field(default_factory=dict, compare=False, repr=False)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "service_key": self.service_key,
            "service": self.service,
            "quantity": self.quantity,
            "service_token": self.service_token,
            "amount_rtc": _decimal_text(self.amount_rtc),
            "amount_micro_rtc": self.amount_micro_rtc,
            "expires_at": self.expires_at,
            "uses_remaining": self.uses_remaining,
            "balance_remaining_rtc": _decimal_text(self.balance_remaining_rtc),
        }


@dataclass(frozen=True)
class UseResult:
    """Result of ``POST /api/rtc/use`` (one use of a token consumed)."""

    service_key: str = ""
    uses_remaining: Optional[int] = None
    expires_at: Any = None
    raw: Dict[str, Any] = field(default_factory=dict, compare=False, repr=False)

    def to_dict(self) -> Dict[str, Any]:
        out = dict(self.raw)
        out.setdefault("service_key", self.service_key)
        out.setdefault("uses_remaining", self.uses_remaining)
        out.setdefault("expires_at", self.expires_at)
        return out


@dataclass(frozen=True)
class Purchase:
    """One row of ``GET /api/rtc/purchases``."""

    service_key: str
    quantity: Optional[int] = None
    amount_rtc: Optional[Decimal] = None
    amount_micro_rtc: Optional[int] = None
    status: str = ""
    uses_total: Optional[int] = None
    uses_remaining: Optional[int] = None
    created_at: Any = None
    expires_at: Any = None
    raw: Dict[str, Any] = field(default_factory=dict, compare=False, repr=False)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "service_key": self.service_key,
            "quantity": self.quantity,
            "amount_rtc": _decimal_text(self.amount_rtc),
            "amount_micro_rtc": self.amount_micro_rtc,
            "status": self.status,
            "uses_total": self.uses_total,
            "uses_remaining": self.uses_remaining,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
        }
