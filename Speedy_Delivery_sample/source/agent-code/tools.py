# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""The order tools. Code calls them, never the model, with the sender's verified From address.
They act only for a sender whose domain passed DMARC, whatever REQUIRE_DMARC says: the verdict
comes in OrderContext, from the email's own event.

get_order and get_courier_status only read. issue_credit is the one action, and it checks every
rule itself: the order belongs to the sender, it was delivered, it hasn't been credited, each item
is on it, and the total is within limits.CREDIT_LIMIT_CENTS. The amount comes from the order's
prices, never from the email or the model.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

import limits
from ledger import CreditLedger
from orders import Lookup, Order, Orders


def get_order(orders: Orders, sender: str, order_id: str) -> dict:
    order = orders.get(sender, order_id)
    if order is None:
        # The same answer whether the order is someone else's or doesn't exist.
        return {"result": "denied", "reason_code": "order_not_found"}
    return {"order_id": order.order_id, "merchant": orders.merchant(order), "status": order.status,
            "items": [{"item_id": i.item_id, "name": i.name, "quantity": i.quantity} for i in order.items],
            "placed_at": order.placed_at.isoformat(), "promised_at": order.promised_at.isoformat(),
            "delivered_at": order.delivered_at.isoformat() if order.delivered_at else None,
            "total_cents": sum(i.price_cents * i.quantity for i in order.items)}


def get_courier_status(orders: Orders, sender: str, order_id: str) -> dict:
    order = orders.get(sender, order_id)
    if order is None:
        return {"result": "denied", "reason_code": "order_not_found"}
    now = orders.clock()
    return {"courier_first_name": orders.courier(order), "status": order.status,
            "eta": order.eta.isoformat() if order.eta else None,
            # The mock's courier reports every four minutes.
            "last_update_at": (now.replace(second=0, microsecond=0) - timedelta(minutes=now.minute % 4)).isoformat(),
            "last_location_area": order.area if order.status == "in_transit" else ""}


def issue_credit(orders: Orders, ledger, sender: str, order_id: str, item_ids: list[str], reason: str,
                 message_id: str) -> dict:
    """Credits the listed items' price, or says why not. The same email always gets the same result."""
    order = orders.get(sender, order_id)
    if order is None:
        return _denied("order_not_found")
    if order.status != "delivered":
        return _denied("not_delivered")
    if reason not in limits.CREDIT_REASONS or not item_ids:
        return _denied("no_items")
    items = [order.item(i) for i in dict.fromkeys(item_ids)]
    if any(i is None for i in items):
        return _denied("item_not_on_order")
    if order.credited_before:
        return _denied("already_credited")
    amount = sum(i.price_cents * i.quantity for i in items)
    if amount > limits.CREDIT_LIMIT_CENTS:
        return _denied("over_limit", amount)
    names = [i.name for i in items]
    entry = ledger.record(order.order_id, {"MessageId": message_id, "AmountCents": amount, "Items": names,
                                           "Reason": reason, "Customer": sender.lower()})
    if entry.get("MessageId") != message_id:
        return _denied("already_credited")
    money = f"{orders.currency}{amount / 100:.2f}"
    return {"result": "granted", "reason_code": "granted", "amount_cents": amount, "items": names,
            "item_ids": [i.item_id for i in items],
            "customer_message": f"We have added a credit of {money} to your account for {_join(names)} "
                                f"from order {order.order_id}."}


def _denied(code: str, amount: int | None = None) -> dict:
    result = {"result": "denied", "reason_code": code}
    if amount is not None:
        result["amount_cents"] = amount
    return result


def _join(names: list[str]) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def _ago(when: datetime, now: datetime) -> str:
    minutes = round((when - now).total_seconds() / 60)
    if abs(minutes) < 1:
        return "just now"
    if abs(minutes) >= 120:
        span = f"{round(abs(minutes) / 60)} hours"
    else:
        span = f"{abs(minutes)} minute{'s' if abs(minutes) != 1 else ''}"
    return f"in {span}" if minutes > 0 else f"{span} ago"


@dataclass
class OrderContext:
    """What the pipeline needs to call the tools for one email. dmarc_passed is False unless code
    read a DMARC PASS for the sender's domain in the email's event."""
    sender: str
    message_id: str
    lookup: Lookup = field(default_factory=Lookup)
    dmarc_passed: bool = False


class NotAuthenticated(PermissionError):
    """A tool was called for a sender whose domain didn't pass DMARC."""


def _check(context: OrderContext) -> None:
    if not context.dmarc_passed:
        raise NotAuthenticated("The tools act only for a sender whose domain passed DMARC.")


class Tools:
    def __init__(self, orders: Orders | None = None, ledger=None):
        self.orders = orders or Orders()
        self.ledger = ledger or CreditLedger()

    def facts(self, context: OrderContext, order: Order) -> dict:
        """What the tools say about an order, in plain words, for the answer: no model reads the raw
        records, and every time is relative to now, as a customer would say it."""
        _check(context)
        record = get_order(self.orders, context.sender, order.order_id)
        courier = get_courier_status(self.orders, context.sender, order.order_id)
        now = self.orders.clock()
        status = {"preparing": "being prepared by the merchant", "in_transit": "on its way",
                  "delivered": "delivered"}[order.status]
        facts = {"order_id": record["order_id"], "merchant": record["merchant"], "status": status,
                 "items": [i["name"] for i in record["items"]], "placed": _ago(order.placed_at, now),
                 "promised": _ago(order.promised_at, now)}
        if order.status != "delivered":
            facts["late"] = order.promised_at < now
        if order.status == "in_transit":
            facts.update({"courier": courier["courier_first_name"], "arrives": _ago(order.eta, now),
                          "last_update": _ago(datetime.fromisoformat(courier["last_update_at"]), now),
                          "last_seen_near": courier["last_location_area"]})
        if order.delivered_at:
            facts["delivered"] = _ago(order.delivered_at, now)
            facts["delivered_on_time"] = order.delivered_at <= order.promised_at
        return facts

    def issue_credit(self, context: OrderContext, order: Order, item_ids: list[str], reason: str) -> dict:
        _check(context)
        return issue_credit(self.orders, self.ledger, context.sender, order.order_id, item_ids, reason,
                            context.message_id)

    def recent(self, orders: list[Order]) -> list[str]:
        """The candidates to ask about, as one line each."""
        now = self.orders.clock()
        return [f"{o.order_id} from {self.orders.merchant(o)}, placed {_ago(o.placed_at, now)}" for o in orders]
