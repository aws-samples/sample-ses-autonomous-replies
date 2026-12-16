# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Offline tests of scripts/reset_tests.py: it deletes a test address's credits, daily counts and stored
emails, nobody else's, and only for a test address or a sample customer."""
import importlib.util
import json
import sys
from decimal import Decimal
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
_spec = importlib.util.spec_from_file_location("reset_tests", ROOT / "scripts" / "reset_tests.py")
reset_tests = importlib.util.module_from_spec(_spec)
sys.modules["reset_tests"] = reset_tests
_spec.loader.exec_module(reset_tests)

TESTER, OTHER = "you@example.org", "someone@example.net"


class ConditionFailed(Exception):
    response = {"Error": {"Code": "ConditionalCheckFailedException"}}


class FakeTable:
    """The calls reset_tests.py makes, on a list of items, one page at a time so paging is exercised."""

    def __init__(self, key: list[str], items: list[dict]):
        self.key, self.items = key, items

    def _page(self, matches, kwargs):
        start = kwargs.get("ExclusiveStartKey", {}).get("at", 0)
        page = {"Items": matches[start:start + 1]}
        if start + 1 < len(matches):
            page["LastEvaluatedKey"] = {"at": start + 1}
        return page

    def query(self, **kwargs):
        sender = kwargs["ExpressionAttributeValues"][":s"]
        return self._page([i for i in self.items if i["Sender"] == sender], kwargs)

    def scan(self, **kwargs):
        customer = kwargs["ExpressionAttributeValues"][":c"]
        return self._page([i for i in self.items if i.get("Customer") == customer], kwargs)

    def delete_item(self, Key, **kwargs):
        [item] = [i for i in self.items if all(i[k] == v for k, v in Key.items())] or [None]
        if "ConditionExpression" in kwargs and (item is None or item.get("Customer") != kwargs["ExpressionAttributeValues"][":c"]):
            raise ConditionFailed()
        if item is not None:
            self.items.remove(item)


class FakeSession:
    region_name = "eu-west-3"

    def __init__(self, messages, credits):
        self.tables = {"messages-table": messages, "credits-table": credits}

    def client(self, name):
        assert name == "cloudformation"
        return self

    def describe_stacks(self, StackName):
        return {"Stacks": [{"Outputs": [{"OutputKey": "MessagesTableName", "OutputValue": "messages-table"},
                                        {"OutputKey": "CreditsTableName", "OutputValue": "credits-table"}]}]}

    def resource(self, name):
        return self

    def Table(self, name):
        return self.tables[name]


@pytest.fixture
def stack(tmp_path, monkeypatch):
    context = tmp_path / "cdk.context.json"
    context.write_text(json.dumps({"customerAliases": {TESTER: ["carla@example.com"]}}))
    monkeypatch.setattr(reset_tests, "CONTEXT_FILE", context)
    monkeypatch.setattr(reset_tests, "ROOT", tmp_path)
    messages = FakeTable(["Sender", "MessageId"], [
        {"Sender": TESTER, "MessageId": "<m1@example.org>"},
        {"Sender": TESTER, "MessageId": "<m2@example.org>"},
        {"Sender": TESTER, "MessageId": "#handovers#2026-12-08"},
        {"Sender": "carla@example.com", "MessageId": "<c1@example.com>"},
        {"Sender": OTHER, "MessageId": "<o1@example.net>"},
    ])
    credits = FakeTable(["OrderId"], [
        {"OrderId": "SD-104514", "Customer": TESTER, "AmountCents": Decimal(349)},
        {"OrderId": "SD-104516", "Customer": OTHER, "AmountCents": Decimal(500)},
    ])
    return FakeSession(messages, credits)


def test_it_deletes_the_test_addresss_credits_counts_and_emails_and_nothing_else(stack, capsys):
    assert reset_tests.main(["--yes"], session=stack) == 0
    out = capsys.readouterr().out
    assert f"{TESTER}: 1 credit (SD-104514 $3.49), 1 daily count, 2 stored emails" in out
    assert "Deleted 1 credit, 1 daily count and 2 stored emails." in out
    assert [i["Sender"] for i in stack.tables["messages-table"].items] == ["carla@example.com", OTHER]
    assert [i["OrderId"] for i in stack.tables["credits-table"].items] == ["SD-104516"]


def test_a_dry_run_deletes_nothing(stack, capsys):
    assert reset_tests.main(["--dry-run"], session=stack) == 0
    assert "Dry run: deleted nothing." in capsys.readouterr().out
    assert len(stack.tables["messages-table"].items) == 5 and len(stack.tables["credits-table"].items) == 2


def test_a_sample_customer_the_console_sent_as_can_be_reset(stack):
    assert reset_tests.main(["--yes", "--address", "Carla@example.com"], session=stack) == 0
    assert [i["Sender"] for i in stack.tables["messages-table"].items].count("carla@example.com") == 0
    assert len(stack.tables["credits-table"].items) == 2


def test_an_address_that_isnt_test_data_is_refused(stack):
    with pytest.raises(SystemExit):
        reset_tests.main(["--yes", "--address", OTHER], session=stack)
    assert len(stack.tables["messages-table"].items) == 5


def test_without_a_terminal_it_needs_yes(stack, monkeypatch):
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    with pytest.raises(SystemExit):
        reset_tests.main([], session=stack)
    assert len(stack.tables["credits-table"].items) == 2


def test_a_person_who_says_no_keeps_everything(stack, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt="": "n")
    assert reset_tests.main([], session=stack) == 0
    assert "Deleted nothing." in capsys.readouterr().out
    assert len(stack.tables["messages-table"].items) == 5


def test_a_credit_that_is_no_longer_the_addresss_is_kept(stack):
    found = reset_tests.find(stack.tables["messages-table"], stack.tables["credits-table"], TESTER)
    stack.tables["credits-table"].items[0]["Customer"] = OTHER  # another email got the order's credit meanwhile
    deleted, failed = reset_tests.delete(stack.tables["messages-table"], stack.tables["credits-table"], TESTER, found)
    assert deleted["credits"] == 0 and failed == []
    assert len(stack.tables["credits-table"].items) == 2


def test_with_no_test_address_it_says_to_name_one(stack, tmp_path):
    (tmp_path / "cdk.context.json").write_text("{}")
    with pytest.raises(SystemExit):
        reset_tests.main(["--dry-run"], session=stack)
