# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""The sample's stand-in for your order and courier systems: orders.json, with times relative to now.

Replace this module with calls to your own systems. Every lookup takes the sender's verified From
address, and an order belongs only to the address it was placed with, so an order number on its
own never finds another customer's order.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import limits

ORDERS_FILE = Path(__file__).parent / "orders.json"
# The sample's order numbers: SD- and six digits.
ORDER_ID = re.compile(r"\bSD-\d{6}\b", re.IGNORECASE)


@dataclass(frozen=True)
class Item:
    item_id: str
    name: str
    quantity: int
    price_cents: int


@dataclass(frozen=True)
class Order:
    order_id: str
    customer: str
    merchant: str
    courier: str
    status: str  # preparing, in_transit or delivered
    placed_at: datetime
    promised_at: datetime
    delivered_at: datetime | None
    eta: datetime | None
    area: str
    items: tuple[Item, ...]
    credited_before: bool = False

    def item(self, item_id: str) -> Item | None:
        return next((i for i in self.items if i.item_id == item_id), None)


@dataclass
class Lookup:
    """The order an email is about, or why there isn't one."""
    order: Order | None = None
    # The sender's recent orders, when the email doesn't say which one it means.
    candidates: list[Order] = field(default_factory=list)
    # An order number in the email that isn't one of the sender's orders.
    not_theirs: str = ""


def load_aliases() -> dict[str, list[str]]:
    """Your test addresses, each mapped to the sample customers it stands for: CUSTOMER_ALIASES, a JSON
    object whose values are an address, a list of addresses, or "*" for every sample customer."""
    try:
        value = json.loads(os.environ.get("CUSTOMER_ALIASES") or "{}")
    except json.JSONDecodeError:
        return {}
    return normalise_aliases(value) if isinstance(value, dict) else {}


def normalise_aliases(aliases: dict) -> dict[str, list[str]]:
    found = {}
    for sender, customers in aliases.items():
        customers = [customers] if isinstance(customers, str) else customers
        if isinstance(customers, list):
            found[str(sender).strip().lower()] = [str(c).strip().lower() for c in customers]
    return found


class Orders:
    def __init__(self, data: dict | None = None, *, clock=None, aliases: dict[str, str] | None = None):
        self.data = data if data is not None else json.loads(ORDERS_FILE.read_text())
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.aliases = load_aliases() if aliases is None else normalise_aliases(aliases)
        self.currency = self.data.get("currency_symbol", "$")

    def merchant(self, order: Order) -> str:
        return self.data["merchants"].get(order.merchant, order.merchant)

    def courier(self, order: Order) -> str:
        return self.data["couriers"].get(order.courier, "")

    def owned_by(self, sender: str) -> list[Order]:
        """The sender's orders, newest first: their own, or those of the sample customers they stand for."""
        customers = set(self.aliases.get(sender.lower(), [sender.lower()]))
        now = self.clock()
        found = [self._order(raw, now) for raw in self.data["orders"]
                 if "*" in customers or raw["customer"].lower() in customers]
        return sorted(found, key=lambda o: o.placed_at, reverse=True)

    def get(self, sender: str, order_id: str) -> Order | None:
        return next((o for o in self.owned_by(sender) if o.order_id == order_id.upper()), None)

    def identify(self, sender: str, text: str, earlier_order_id: str = "") -> Lookup:
        """The order an email is about: an order number in it, then the conversation's order, then
        the sender's only recent order. Otherwise, the recent orders to ask about."""
        named = list(dict.fromkeys(match.upper() for match in ORDER_ID.findall(text or "")))
        for order_id in named:
            order = self.get(sender, order_id)
            if order:
                return Lookup(order=order)
        if earlier_order_id and not named:
            order = self.get(sender, earlier_order_id)
            if order:
                return Lookup(order=order)
        since = self.clock() - timedelta(hours=limits.ORDER_LOOKBACK_HOURS)
        recent = [o for o in self.owned_by(sender) if o.placed_at >= since]
        if named:
            return Lookup(candidates=recent, not_theirs=named[0])
        if len(recent) == 1:
            return Lookup(order=recent[0])
        return Lookup(candidates=recent)

    @staticmethod
    def _order(raw: dict, now: datetime) -> Order:
        def at(key):
            return now + timedelta(minutes=raw[key]) if raw.get(key) is not None else None

        return Order(order_id=raw["order_id"], customer=raw["customer"].lower(), merchant=raw["merchant"],
                     courier=raw.get("courier", ""), status=raw["status"], placed_at=at("placed"),
                     promised_at=at("promised"), delivered_at=at("delivered"), eta=at("eta"), area=raw.get("area", ""),
                     items=tuple(Item(**i) for i in raw["items"]), credited_before=bool(raw.get("credited_before")))
