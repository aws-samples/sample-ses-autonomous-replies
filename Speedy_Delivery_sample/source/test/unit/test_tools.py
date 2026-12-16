# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""The order data, the order tools and the credits ledger, offline."""
import json
from datetime import datetime, timedelta, timezone

import pytest

import limits
import tools
from ledger import CreditLedger, MemoryLedger
from orders import ORDERS_FILE, Orders
from tools import OrderContext, Tools

NOW = datetime(2026, 12, 10, 18, 45, tzinfo=timezone.utc)


def orders(**kwargs):
    return Orders(clock=lambda: NOW, aliases=kwargs.pop("aliases", {}), **kwargs)


def credit(sender="carla@example.com", order_id="SD-104514", items=("I1",), reason="missing", message_id="m1",
           ledger=None, data=None):
    return tools.issue_credit(orders(data=data), ledger if ledger is not None else MemoryLedger(), sender, order_id,
                              list(items), reason, message_id)


# -- The seed data --------------------------------------------------------------------------

def test_the_seed_data_covers_the_scenarios_with_fictional_names():
    data = json.loads(ORDERS_FILE.read_text())
    assert len(data["orders"]) >= 12 and len(data["merchants"]) >= 5 and len(data["couriers"]) >= 4
    assert len({o["order_id"] for o in data["orders"]}) == len(data["orders"])
    assert {o["status"] for o in data["orders"]} == {"preparing", "in_transit", "delivered"}
    assert all(o["customer"].endswith("@example.com") for o in data["orders"])


def test_times_are_relative_to_now():
    late = orders().get("ana@example.com", "SD-104512")
    assert late.promised_at == NOW - timedelta(minutes=15) and late.eta == NOW + timedelta(minutes=12)


# -- Finding the order ----------------------------------------------------------------------

def test_an_order_number_in_the_email_finds_the_senders_order():
    lookup = orders().identify("ana@example.com", "Where is sd-104512?")
    assert lookup.order.order_id == "SD-104512"


def test_another_customers_order_number_finds_nothing_and_says_so():
    lookup = orders().identify("ana@example.com", "Where is SD-104514?")
    assert lookup.order is None and lookup.not_theirs == "SD-104514"
    assert [o.order_id for o in lookup.candidates] == ["SD-104512"]


def test_without_a_number_the_only_recent_order_is_used():
    assert orders().identify("ben@example.com", "Where is my dinner?").order.order_id == "SD-104513"


def test_two_recent_orders_are_both_candidates():
    lookup = orders().identify("farah@example.com", "Where is my order?")
    assert lookup.order is None and [o.order_id for o in lookup.candidates] == ["SD-104517", "SD-104518"]


def test_an_old_order_is_not_a_candidate_but_its_number_still_finds_it():
    assert orders().identify("gus@example.com", "Where is my order?").candidates == []
    assert orders().identify("gus@example.com", "About SD-104519").order.order_id == "SD-104519"


def test_the_conversations_order_is_used_for_a_reply_without_a_number():
    lookup = orders().identify("farah@example.com", "Still waiting", earlier_order_id="SD-104518")
    assert lookup.order.order_id == "SD-104518"


def test_an_alias_lets_a_test_address_act_as_a_sample_customer():
    lookup = orders(aliases={"me@mail.example.org": "ana@example.com"}).identify("Me@Mail.Example.org", "Hi")
    assert lookup.order.order_id == "SD-104512"


def test_an_alias_can_stand_for_several_customers_or_all_of_them():
    several = orders(aliases={"me@mail.example.org": ["ana@example.com", "carla@example.com"]})
    assert [o.order_id for o in several.owned_by("me@mail.example.org")] == ["SD-104512", "SD-104514"]
    everyone = orders(aliases={"me@mail.example.org": "*"})
    assert len(everyone.owned_by("me@mail.example.org")) == len(json.loads(ORDERS_FILE.read_text())["orders"])
    assert everyone.get("me@mail.example.org", "SD-104520").customer == "hana@example.com"


def test_aliases_come_from_the_environment(monkeypatch):
    monkeypatch.setenv("CUSTOMER_ALIASES", json.dumps({"Me@Mail.Example.org": "ANA@example.com"}))
    assert Orders(clock=lambda: NOW).aliases == {"me@mail.example.org": ["ana@example.com"]}
    monkeypatch.setenv("CUSTOMER_ALIASES", "not json")
    assert Orders(clock=lambda: NOW).aliases == {}


# -- The read tools -------------------------------------------------------------------------

def test_get_order_and_the_courier_return_the_documented_fields():
    record = tools.get_order(orders(), "ana@example.com", "SD-104512")
    assert set(record) == {"order_id", "merchant", "status", "items", "placed_at", "promised_at", "delivered_at",
                           "total_cents"}
    assert record["merchant"] == "Greenleaf Market" and record["total_cents"] == 349 + 420 + 260
    courier = tools.get_courier_status(orders(), "ana@example.com", "SD-104512")
    assert set(courier) == {"courier_first_name", "status", "eta", "last_update_at", "last_location_area"}
    assert courier["courier_first_name"] == "Sam" and courier["last_location_area"] == "Market Square"


@pytest.mark.parametrize("tool", [tools.get_order, tools.get_courier_status])
def test_the_read_tools_never_show_another_customers_order(tool):
    assert tool(orders(), "ana@example.com", "SD-104514") == {"result": "denied", "reason_code": "order_not_found"}
    assert tool(orders(), "ana@example.com", "SD-999999") == {"result": "denied", "reason_code": "order_not_found"}


def test_the_facts_for_the_answer_are_plain_and_relative():
    t = Tools(orders(), MemoryLedger())
    late = t.facts(OrderContext("ana@example.com", "m1", dmarc_passed=True),
                   t.orders.get("ana@example.com", "SD-104512"))
    assert late == {"order_id": "SD-104512", "merchant": "Greenleaf Market", "status": "on its way",
                    "items": ["Oat milk, 1 litre", "Sourdough loaf", "Tomatoes, 500 g"], "placed": "75 minutes ago",
                    "promised": "15 minutes ago", "late": True, "courier": "Sam", "arrives": "in 12 minutes",
                    "last_update": "1 minute ago", "last_seen_near": "Market Square"}
    delivered = t.facts(OrderContext("carla@example.com", "m1", dmarc_passed=True),
                        t.orders.get("carla@example.com", "SD-104514"))
    assert delivered["delivered"] == "40 minutes ago" and "courier" not in delivered and "late" not in delivered
    assert delivered["delivered_on_time"] is False  # promised 50 minutes ago, delivered 40 minutes ago


# -- issue_credit ---------------------------------------------------------------------------

def test_a_credit_for_a_missing_item_is_its_price_and_says_so():
    result = credit()
    assert result["result"] == "granted" and result["amount_cents"] == 349 and result["item_ids"] == ["I1"]
    assert result["customer_message"] == ("We have added a credit of $3.49 to your account for Oat milk, 1 litre "
                                          "from order SD-104514.")


def test_two_items_are_credited_together():
    result = credit(items=("I1", "I4", "I1"))
    assert result["amount_cents"] == 349 + 199 and "Oat milk, 1 litre and Bananas, 1 kg" in result["customer_message"]


@pytest.mark.parametrize("kwargs, code", [
    ({"sender": "ana@example.com"}, "order_not_found"),
    ({"order_id": "SD-104512", "sender": "ana@example.com"}, "not_delivered"),
    ({"items": ()}, "no_items"),
    ({"reason": "refund"}, "no_items"),
    ({"items": ("I9",)}, "item_not_on_order"),
    ({"sender": "dev@example.com", "order_id": "SD-104515"}, "already_credited"),
    ({"sender": "emma@example.com", "order_id": "SD-104516"}, "over_limit"),
])
def test_each_rule_denies_a_credit(kwargs, code):
    result = credit(**kwargs)
    assert result["result"] == "denied" and result["reason_code"] == code


def test_the_limit_is_in_one_place(monkeypatch):
    monkeypatch.setattr(limits, "CREDIT_LIMIT_CENTS", 300)
    assert credit()["reason_code"] == "over_limit"


def test_one_credit_per_order_but_the_same_email_gets_the_same_credit():
    ledger = MemoryLedger()
    first = credit(ledger=ledger)
    assert credit(ledger=ledger) == first
    assert credit(ledger=ledger, message_id="m2", items=("I4",))["reason_code"] == "already_credited"
    assert ledger.items["SD-104514"]["MessageId"] == "m1"


class FakeTable:
    """A credits table that refuses a second write for an order, as the condition makes DynamoDB do."""

    def __init__(self):
        self.items = {}

    def put_item(self, Item, ConditionExpression):
        from botocore.exceptions import ClientError

        assert ConditionExpression == "attribute_not_exists(OrderId)"
        if Item["OrderId"] in self.items:
            raise ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "PutItem")
        self.items[Item["OrderId"]] = Item

    def get_item(self, Key, ConsistentRead):
        return {"Item": self.items.get(Key["OrderId"])}


def test_the_dynamodb_ledger_uses_a_conditional_write():
    ledger = CreditLedger(table=FakeTable())
    assert credit(ledger=ledger)["result"] == "granted"
    assert credit(ledger=ledger)["result"] == "granted"
    assert credit(ledger=ledger, message_id="m2")["reason_code"] == "already_credited"


def test_the_candidates_are_described_in_one_line_each():
    t = Tools(orders(), MemoryLedger())
    assert t.recent(t.orders.owned_by("farah@example.com")) == [
        "SD-104517 from Sunrise Bakery, placed 10 minutes ago",
        "SD-104518 from Harbor Street Pharmacy, placed 5 hours ago"]
