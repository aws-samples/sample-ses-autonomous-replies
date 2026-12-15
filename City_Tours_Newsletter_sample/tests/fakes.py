# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""In-memory stand-ins for DynamoDB, Bedrock and Mail Manager, so the tests need no AWS account.

MemoryStore keeps the same rules as agent/tours.py's DynamoStore: a booking and its seats
change together or not at all, and only the reader who owns a booking can cancel it.
MemoryReaders keeps the rules of agent/inbound.py's ReadersStore. Neither tests the
DynamoDB condition expressions themselves.
"""

from __future__ import annotations

import copy
import importlib.util
import json
import os
import pathlib
import secrets
import sys
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

ROOT = pathlib.Path(__file__).resolve().parent.parent
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")

BOSTON = ZoneInfo("America/New_York")
# A Friday, so "tomorrow" is a Saturday: 09:00 in Boston and 15:00 in Paris.
NOW = datetime(2026, 11, 20, 9, 0, tzinfo=BOSTON)


def load(name: str, path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


# Made up for each run, so a test's boto3 session never reads a real profile.
OFFLINE_KEY = secrets.token_hex(16)


def offline_session():
    import boto3  # noqa: PLC0415

    return boto3.Session(region_name="eu-west-3", aws_access_key_id=OFFLINE_KEY, aws_secret_access_key=OFFLINE_KEY)


# The agent's own guardrail module, so inbound.py finds it when a test loads inbound by its path,
# and the fake below returns real verdicts.
guardrail = load("guardrail", ROOT / "agent" / "guardrail.py")
# The same for agent/throttling.py, which inbound.py and the issue sender import.
throttling = load("throttling", ROOT / "agent" / "throttling.py")
# The same for the issue sender, which inbound.py and harness_tools.py import when they send one.
# It reads the count table's name when it loads. Empty, so no test counts an issue in a deployed
# table that the shell names.
os.environ["ISSUE_REQUESTS_TABLE"] = ""
issue_sender = load("issue_sender", ROOT / "agent" / "issue_sender.py")


def stopped(kind: str, *findings: str):
    """A verdict for a text the guardrail stopped."""
    return guardrail.Verdict(True, kind, findings or (f"{kind}:test:BLOCKED",))


class FakeGuardrail:
    """Stands in for guardrail.Guardrail: returns the verdicts it is given, in order, and records
    every text it checks. When a list runs out, every text passes."""

    def __init__(self, inputs=(), outputs=(), error=None):
        self.inputs = list(inputs)
        self.outputs = list(outputs)
        self.error = error
        self.checked = []

    def check_input(self, text):
        return self._next("INPUT", text, self.inputs)

    def check_output(self, text):
        return self._next("OUTPUT", text, self.outputs)

    def _next(self, source, text, verdicts):
        self.checked.append((source, text))
        if self.error:
            raise self.error
        return verdicts.pop(0) if verdicts else guardrail.ALLOWED


def catalog() -> list[dict]:
    return json.loads((ROOT / "data" / "tours.json").read_text(encoding="utf-8"))["tours"]


# One published issue, as send_newsletter.py writes it to the issues table.
BOSTON_ISSUE = {
    "issueId": "boston-01", "issue": 1, "city": "Boston",
    "title": "Boston by Feet, Bike, Bus, and Mostly by Tummy",
    "subtitle": "A compact, walkable eating tour of Boston.",
    "sections": [{"heading": "The one-day route",
                  "text": "- Morning, Beacon Hill and the Common: coffee and a pastry, then a slow walk past the brick rowhouses."}],
    "contentHash": "abc",
}


class MemoryStore:
    def __init__(self, first_day: date = NOW.date(), days: int = 30):
        self.tours = {tour["tourId"]: tour for tour in catalog()}
        self._departures = {}
        for tour in self.tours.values():
            if not tour["bookable"]:
                continue
            for offset in range(days + 1):
                day = first_day + timedelta(days=offset)
                if WEEKDAYS[day.weekday()] not in tour["days"]:
                    continue
                starts = [(start, False) for start in tour["times"]] + \
                         [(start, True) for start in tour.get("memberTimes", [])]
                for start, members_only in starts:
                    key = (tour["tourId"], f"{day.isoformat()}T{start}")
                    self._departures[key] = {"tourId": key[0], "startsAt": key[1],
                                            "capacity": tour["capacity"], "seatsLeft": tour["capacity"]}
                    if members_only:
                        self._departures[key]["membersOnly"] = True
        self.bookings = {}
        self.issues = []
        self.knowledge = []

    def list_tours(self):
        return copy.deepcopy(list(self.tours.values()))

    def list_issues(self):
        return copy.deepcopy(self.issues)

    def list_knowledge(self):
        return copy.deepcopy(self.knowledge)

    def get_tour(self, tour_id):
        return copy.deepcopy(self.tours.get(tour_id))

    def departures(self, tour_id, day):
        return [copy.deepcopy(d) for (tid, starts), d in self._departures.items()
                if tid == tour_id and starts.startswith(day)]

    def get_departure(self, tour_id, starts_at):
        return copy.deepcopy(self._departures.get((tour_id, starts_at)))

    def get_booking(self, booking):
        return copy.deepcopy(self.bookings.get(booking))

    def bookings_for(self, reader_id):
        return [copy.deepcopy(b) for b in self.bookings.values() if b["readerId"] == reader_id]

    def reserve(self, booking):
        existing = self.bookings.get(booking["bookingId"])
        if existing and existing["status"] != "CANCELLED":
            return "ALREADY_BOOKED"
        departure = self._departures[(booking["tourId"], booking["startsAt"])]
        if departure["seatsLeft"] < booking["partySize"]:
            return "NOT_ENOUGH_SEATS"
        departure["seatsLeft"] -= booking["partySize"]
        self.bookings[booking["bookingId"]] = copy.deepcopy(booking)
        return "BOOKED"

    def release(self, booking, reader_id, cancelled_at):
        stored = self.bookings.get(booking["bookingId"])
        if not stored or stored["readerId"] != reader_id or stored["status"] != "CONFIRMED":
            return False
        stored["status"] = "CANCELLED"
        stored["cancelledAt"] = cancelled_at
        self._departures[(stored["tourId"], stored["startsAt"])]["seatsLeft"] += stored["partySize"]
        return True

    def seats(self, tour_id, starts_at):
        return self._departures[(tour_id, starts_at)]["seatsLeft"]


class FakeBedrock:
    """Returns scripted Converse responses in order and records every call."""

    def __init__(self, turns):
        self.turns = list(turns)
        self.calls = []

    def converse(self, **kwargs):
        self.calls.append(copy.deepcopy(kwargs))
        content = self.turns.pop(0) if self.turns else [{"text": "out of script"}]
        stop = "tool_use" if any("toolUse" in block for block in content) else "end_turn"
        return {"output": {"message": {"role": "assistant", "content": content}}, "stopReason": stop}


def tool(name, tool_input, tool_use_id=None):
    return {"toolUse": {"toolUseId": tool_use_id or f"t-{name}", "name": name, "input": tool_input}}


class FakeAnswer:
    """Stands in for main.answer: returns a scripted result and records every request.

    join, when set, is a profile the reader gives during the answer: the fake calls the
    membership callback with it and reports the reader as a member, as main.answer does.
    issue, when set, is an issueId the fake asks the send_issue callback for, keeping its result
    in issue_results. subscribe calls the subscription callback.
    """

    def __init__(self, result=None, error=None, join=None, issue=None, subscribe=False):
        self.result = result or {"reply": "Hello Ann, the food walk is 3 hours.", "request": "question",
                                 "bookingIds": [], "consulted": ["get_tour_details:market-food-walk-boston"]}
        self.error = error
        self.join = join
        self.issue = issue
        self.subscribe = subscribe
        self.issue_results = []
        self.calls = []

    def __call__(self, payload, *, membership=None, send_issue=None, subscription=None, unsubscription=None,
                 sender_authenticated=False, deadline=None, clock=None):
        self.calls.append({"payload": copy.deepcopy(payload), "deadline": deadline})
        if self.error:
            raise self.error
        result = copy.deepcopy(self.result)
        result.setdefault("tier", payload["reader"]["tier"])
        if self.join:
            membership(self.join)
            result["tier"] = "member"
        if self.subscribe:
            subscription(result["tier"])
            if result["tier"] == "guest":
                result["tier"] = "subscriber"
        if self.issue:
            self.issue_results.append(send_issue(self.issue, result["tier"], catalog()))
        return result

    def payload(self, index=-1):
        return self.calls[index]["payload"]


class MemoryReaders:
    """Stands in for inbound.ReadersStore."""

    def __init__(self, items=()):
        self.items = {item["email"]: copy.deepcopy(item) for item in items}

    def get(self, email_address):
        return copy.deepcopy(self.items.get(email_address))

    def get_or_create_guest(self, email_address, now):
        if email_address not in self.items:
            self.items[email_address] = {
                "email": email_address, "readerId": f"rd-guest{len(self.items):08d}", "tier": "guest",
                "firstName": "", "newsletter": False, "optedOut": False,
                "createdAt": now.isoformat(timespec="seconds"), "source": "email"}
        return copy.deepcopy(self.items[email_address])

    def save_turn(self, email_address, expected_version, fields):
        item = self.items.get(email_address)
        if item is None or int(item.get("stateVersion", 0)) != expected_version:
            return False
        item.update(copy.deepcopy(fields))
        item["stateVersion"] = expected_version + 1
        return True

    def set_opted_out(self, email_address):
        self.items[email_address]["optedOut"] = True

    def make_member(self, email_address, profile, now):
        self.items[email_address].update(tier="member", newsletter=True, joinedAt=now.isoformat(timespec="seconds"),
                                         **copy.deepcopy(profile))

    def subscribe(self, email_address, tier, now):
        # As ReadersStore.subscribe: tier isn't written, and only a guest's stored tier changes.
        item = self.items[email_address]
        item.update(newsletter=True, optedOut=False, subscribedAt=now.isoformat(timespec="seconds"))
        if item.get("tier") == "guest":
            item["tier"] = "subscriber"

    def claim_issue(self, email_address, issue_id, message_id, now, since):
        item = self.items[email_address]
        last = item.get("lastIssueSentAt")
        if last is None or datetime.fromisoformat(last) < since:
            item.update(lastIssueSentAt=now.isoformat(timespec="seconds"), lastIssueId=issue_id,
                        lastIssueMessageId=message_id)
            return "claimed", item["lastIssueSentAt"]
        same = item.get("lastIssueMessageId") == message_id and item.get("lastIssueId") == issue_id
        return ("same_message" if same else "too_soon"), last

    def release_issue(self, email_address, message_id):
        item = self.items[email_address]
        if item.get("lastIssueMessageId") == message_id:
            for key in ("lastIssueSentAt", "lastIssueId", "lastIssueMessageId"):
                item.pop(key, None)


class MemoryAddressList:
    """Stands in for inbound.MembersAddressList."""

    def __init__(self, error=None):
        self.addresses = []
        self.error = error

    def add(self, email_address):
        if self.error:
            raise self.error
        self.addresses.append(email_address)


class FakeSes:
    """Stands in for boto3.client("sesv2"): records each email and can fail. error fails every call;
    errors fail the first calls, one each, in order. attempts counts the calls."""

    def __init__(self, error=None, errors=()):
        self.sent = []
        self.error = error
        self.errors = list(errors)
        self.attempts = 0

    def send_email(self, **kwargs):
        self.attempts += 1
        if self.errors:
            raise self.errors.pop(0)
        if self.error:
            raise self.error
        self.sent.append(copy.deepcopy(kwargs))
        return {"MessageId": f"handover-{len(self.sent)}"}
