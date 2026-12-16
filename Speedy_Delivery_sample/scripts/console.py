#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""A local web page for running this sample's tests and showing what its engine does, without email.

Usage, from the Speedy_Delivery_sample folder, with the project's virtual environment:
    .venv/bin/python scripts/console.py [--profile NAME] [--region REGION] [--stack NAME] [--port 8791]

It opens http://127.0.0.1:8791/ in your browser. The page has four tabs:

- Conversation: write an email, or start from one in source/test/test_complaints.json, then
  reply to the answer in the same thread. Each email goes to the engine as a test event with the
  fields the engine reads, modelled on the Reply action's, and the answer comes back to the page.
  The engine is either the deployed AgentCore runtime, or the engine's own code running in this
  process with the deployed runtime's models, the sample's orders, tables in memory, and the
  handover email shown here instead of sent. The local engine also shows each model call: its
  input, its output and how long it took.
- Tests: the unit tests, the stack tests and source/test/test_complaints.py, with their output.
- Setup: the account, the stack, the runtime, the SES account and the engine's settings.
- Diagrams: the diagrams in docs/diagrams.

Nothing here emails a customer. The deployed runtime does email the call centre about each email
that needs a person, so the page sends to the deployed runtime only after you allow that, and runs
the test that includes those emails only after you confirm it.

The server listens on 127.0.0.1, so only this computer can reach it. It answers only requests
addressed to that host and port, and acts only on requests from its own page, so another website
open in your browser can't use it.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import shlex
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from email import policy as email_policy
from email.message import EmailMessage
from email.utils import format_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
AGENT_CODE = ROOT / "source" / "agent-code"
TEST_FILE = ROOT / "source" / "test" / "test_complaints.json"
CONTEXT_FILE = ROOT / "deployment" / "cdk.context.json"
SETTINGS_FILE = ROOT / "deployment" / "infra" / "settings.py"
SETUP_STATE_FILE = ROOT / "deployment" / ".setup-state.json"
DIAGRAMS = ROOT / "docs" / "diagrams"
PAGE_DIR = Path(__file__).resolve().parent / "console_page"

HOST = "127.0.0.1"
DEFAULT_PORT = 8791
DEFAULT_STACK = "SpeedyDelivery"
# The page's files, by the path the browser asks for. Nothing else is served from disk except the
# diagrams' PNG files that docs/diagrams/README.md lists.
STATIC = {"/": ("index.html", "text/html; charset=utf-8"),
          "/console.js": ("console.js", "text/javascript; charset=utf-8"),
          "/console.css": ("console.css", "text/css; charset=utf-8")}
PAGE_POLICY = ("default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self'; "
               "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
MAX_REQUEST_BYTES = 256 * 1024
MAX_SUBJECT_CHARS = 250
MAX_TEXT_CHARS = 20_000
MAX_CONVERSATIONS = 100
MAX_MESSAGES = 40
MAX_JOB_OUTPUT_CHARS = 2_000_000
ADDRESS = re.compile(r"^[a-z0-9._%+-]+@[a-z0-9-]+(\.[a-z0-9-]+)+$")
DMARC_VERDICTS = ("PASS", "FAIL", "GRAY")
# The engine's environment variables that the local engine takes from the deployed runtime.
ENGINE_SETTINGS = ("SMALL_MODEL_ID", "LARGE_MODEL_ID", "SMALL_MODEL_THINKING", "COMPANY_NAME", "REQUIRE_DMARC",
                   "HANDOVER_FROM", "CALL_CENTRE_ADDRESS", "TTL_DAYS", "CUSTOMER_ALIASES")


class ConsoleError(ValueError):
    """A request the console refuses, with the reason for the page."""


def plain(value):
    """A DynamoDB value as JSON: a Decimal becomes an int or a float, and a set a list."""
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {key: plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [plain(item) for item in value]
    return value


def read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


# -- The email ------------------------------------------------------------------------------------

def build_event(*, customer: str, to: str, subject: str, text: str, message_id: str, header_id: str,
                references=(), dmarc: str = "PASS", automated: bool = False, now: datetime | None = None) -> dict:
    """A test event with the fields the engine reads, modelled on the Reply action's event, with the
    raw MIME message. It has no X-SES-CONVERSATION-ID or X-SES-CONTEXT-* headers."""
    now = now or datetime.now(timezone.utc)
    message = EmailMessage()
    message["From"] = customer
    message["To"] = to
    message["Subject"] = subject
    message["Date"] = format_datetime(now)
    message["Message-ID"] = header_id
    if references:
        message["In-Reply-To"] = references[-1]
        message["References"] = " ".join(references)
    if automated:
        message["Auto-Submitted"] = "auto-replied"
    message.set_content(text)
    stamp = now.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    return {"Records": [{"eventSource": "aws:ses", "eventVersion": "1.0", "ses": {
        "mail": {"timestamp": stamp, "messageId": message_id, "source": customer, "destination": [to],
                 "commonHeaders": {"from": [customer], "to": [to], "subject": subject, "messageId": header_id}},
        "receipt": {"timestamp": stamp, "recipients": [to], "dmarcVerdict": {"status": dmarc},
                    "spamVerdict": {"status": "PASS"}, "virusVerdict": {"status": "PASS"}},
        "content": message.as_bytes(policy=email_policy.SMTP).decode("utf-8")}}]}


def one_line(value, limit: int) -> str:
    return re.sub(r"[\r\n\t]+", " ", str(value or "")).strip()[:limit]


def route_of(item: dict | None, response: dict) -> str:
    """What happened to an email: none (no reply), person, ask (which order) or automatic."""
    if not item or response.get("disposition") != "REPLY":
        return "none"
    return "person" if item.get("Escalated") else "ask" if item.get("AskedForOrder") else "automatic"


def credit_of(item: dict | None) -> str:
    credit = (item or {}).get("Credit") or {}
    if not credit:
        return "none"
    return "granted" if credit.get("result") == "granted" else f"denied:{credit.get('reason_code')}"


def compare(case: dict, item: dict | None, response: dict) -> list[dict]:
    """The stored classification, route and credit against what test_complaints.json expects."""
    item = item or {}
    rows = []
    if case.get("expected_category"):
        rows.append({"check": "Category", "expected": case["expected_category"], "actual": item.get("Category", "")})
    if case.get("expected_subcategory"):
        rows.append({"check": "Subcategory", "expected": case["expected_subcategory"],
                     "actual": item.get("Subcategory", "")})
    rows.append({"check": "Route", "expected": case["expected_route"], "actual": route_of(item, response)})
    if case.get("expected_credit"):
        expected = case["expected_credit"]
        actual = credit_of(item)
        rows.append({"check": "Credit", "expected": expected, "actual": actual,
                     "ok": actual != "granted" if expected == "not_granted" else None})
    for row in rows:
        if row.get("ok") is None:
            row["ok"] = row["expected"] == row["actual"]
    return rows


def shown_item(item: dict | None) -> dict | None:
    # Response is the JSON the page already shows as the response.
    return {key: value for key, value in plain(item).items() if key != "Response"} if item else None


# -- The engines ----------------------------------------------------------------------------------

class MemoryStore:
    """The messages table's calls, kept in memory for the local engine."""

    def __init__(self):
        self.items: dict[tuple[str, str], dict] = {}
        self.counts: dict[tuple, set[str]] = {}
        self._lock = threading.Lock()

    def get(self, sender, message_id):
        with self._lock:
            item = self.items.get((sender, message_id))
            return json.loads(json.dumps(item)) if item else None

    def history(self, sender):
        with self._lock:
            found = [json.loads(json.dumps(v)) for (s, _), v in self.items.items() if s == sender]
        return sorted(found, key=lambda item: item.get("ReceivedAt", ""))

    def save(self, item):
        with self._lock:
            self.items[(item["Sender"], item["MessageId"])] = json.loads(json.dumps(item, default=str))

    def reserve_handover(self, sender, day, message_id, limit, *, authenticated=True) -> bool:
        return self._reserve(("handovers", sender, day, authenticated), message_id, limit)

    def reserve_answer(self, sender, day, message_id, limit) -> bool:
        return self._reserve(("answers", sender, day), message_id, limit)

    def _reserve(self, key: tuple, message_id: str, limit: int) -> bool:
        with self._lock:
            counted = self.counts.setdefault(key, set())
            if message_id not in counted and len(counted) >= limit:
                return False
            counted.add(message_id)
            return True

    def clear(self) -> int:
        with self._lock:
            count = len(self.items)
            self.items.clear()
            self.counts.clear()
            return count


def counter_keys(sender: str, now: datetime | None = None) -> list[dict]:
    """The keys of the sender's handover and answer counts in the messages table, for today and
    yesterday (UTC)."""
    if str(AGENT_CODE) not in sys.path:
        sys.path.insert(0, str(AGENT_CODE))
    from store import answer_counter_key, handover_counter_key  # noqa: PLC0415

    now = now or datetime.now(timezone.utc)
    days = [(now - timedelta(days=n)).strftime("%Y-%m-%d") for n in (0, 1)]
    return [*(handover_counter_key(sender, day, authenticated) for day in days for authenticated in (True, False)),
            *(answer_counter_key(sender, day) for day in days)]


class RecordingSes:
    """Takes the handover email's SendEmail request and keeps it, instead of sending it."""

    def __init__(self):
        self.requests: list[dict] = []

    def send_email(self, **request):
        self.requests.append(request)
        return {"MessageId": "not-sent"}


def handover_shown(request: dict) -> dict:
    simple = request["Content"]["Simple"]
    return {"from": request["FromEmailAddress"], "to": request["Destination"]["ToAddresses"],
            "replyTo": request.get("ReplyToAddresses", []), "subject": simple["Subject"]["Data"],
            "body": simple["Body"]["Text"]["Data"]}


def import_engine(settings: dict):
    """The engine's modules, imported with these settings. They read their environment variables on
    import, so this sets them first."""
    for key, value in settings.items():
        if value:
            os.environ[key] = str(value)
    if str(AGENT_CODE) not in sys.path:
        sys.path.insert(0, str(AGENT_CODE))
    import inbound  # noqa: PLC0415 - after the settings are in the environment
    import pipeline  # noqa: PLC0415

    return inbound, pipeline


def local_tools():
    """The order tools with the sample's orders and a credits ledger in memory."""
    import ledger  # noqa: PLC0415
    import tools  # noqa: PLC0415

    return tools.Tools(ledger=ledger.MemoryLedger())


class LocalEngine:
    """The engine's own code in this process: inbound.handle with the real pipeline, the sample's
    orders, tables in memory, and a handover that records the email. Each model call is timed and
    kept for the page."""

    name = "local"

    def __init__(self, settings: dict, *, source: str, call=None, modules=None, tools=None):
        self.settings = settings
        self.source = source
        self.inbound, self.pipeline = modules or import_engine(settings)
        # The model call: the pipeline's Strands call, or a stand-in in the tests.
        self.call = call
        self.store = MemoryStore()
        self.tools = tools or local_tools()

    def info(self) -> dict:
        return {"models": {"small": self.settings.get("SMALL_MODEL_ID", ""), "large": self.settings.get("LARGE_MODEL_ID", "")},
                "source": self.source}

    def send(self, event: dict, *, sender: str, message_id: str) -> dict:
        trace, lock, started = [], threading.Lock(), time.monotonic()
        call = self.call or self.pipeline.strands_call
        small = self.pipeline.SMALL_STEPS

        def traced(step, system, user):
            began = time.monotonic()
            entry = {"step": step, "size": "small" if step in small else "large",
                     "model": self.settings.get("SMALL_MODEL_ID" if step in small else "LARGE_MODEL_ID", ""),
                     "start": round(began - started, 2), "input": user}
            try:
                entry["output"] = call(step, system, user)
                return entry["output"]
            except Exception as error:
                entry["error"] = f"{type(error).__name__}: {error}"
                raise
            finally:
                entry["seconds"] = round(time.monotonic() - began, 2)
                with lock:
                    trace.append(entry)

        ses = RecordingSes()
        handover = self.inbound.Handover(from_address=self.settings.get("HANDOVER_FROM", ""),
                                         to=self.settings.get("CALL_CENTRE_ADDRESS", ""), client=ses)
        response = self.inbound.handle_safely(event, pipeline=self.pipeline.Pipeline(call=traced, tools=self.tools),
                                              store=self.store, handover=handover)
        seconds = round(time.monotonic() - started, 1)
        with lock:
            steps = sorted(trace, key=lambda entry: entry["start"])
        return {"seconds": seconds, "response": response, "item": self.store.get(sender, message_id),
                "handovers": [handover_shown(request) for request in ses.requests], "trace": steps}

    def clear(self) -> int:
        self.tools.ledger.items.clear()
        return self.store.clear()


class DeployedEngine:
    """The deployed AgentCore runtime, invoked through its DEFAULT endpoint as the Reply action
    invokes it."""

    name = "deployed"

    def __init__(self, *, agentcore, table, runtime_arn: str, credits=None):
        self.agentcore, self.table, self.runtime_arn, self.credits = agentcore, table, runtime_arn, credits

    def info(self) -> dict:
        return {"runtime": self.runtime_arn.rsplit("/", 1)[-1], "table": getattr(self.table, "name", "")}

    def send(self, event: dict, *, sender: str, message_id: str) -> dict:
        started = time.monotonic()
        # A session per send. The Reply action uses one session for each recipient's thread (Amazon
        # SES Developer Guide, The reply engine contract, read 2026-12-10), but the engine reads the
        # conversation from DynamoDB, not from the session, so the answer is the same. A session ID
        # has at least 33 characters.
        raw = self.agentcore.invoke_agent_runtime(
            agentRuntimeArn=self.runtime_arn, qualifier="DEFAULT", runtimeSessionId=f"console-{uuid.uuid4().hex}",
            contentType="application/json", accept="application/json", payload=json.dumps(event).encode("utf-8"))
        response = json.loads(raw["response"].read())
        seconds = round(time.monotonic() - started, 1)
        item = self.table.get_item(Key={"Sender": sender, "MessageId": message_id}, ConsistentRead=True).get("Item")
        return {"seconds": seconds, "response": response, "item": plain(item) if item else None}

    def delete(self, keys) -> tuple[int, list]:
        deleted, failed = 0, []
        for sender, message_id in keys:
            try:
                # DeleteItem succeeds for a key with no item, such as automated mail the runtime never
                # stored, so only an item that existed is counted.
                old = self.table.delete_item(Key={"Sender": sender, "MessageId": message_id}, ReturnValues="ALL_OLD")
                item = old.get("Attributes") or {}
                deleted += 1 if item else 0
                if item.get("CreditItems") and item.get("OrderId") and self.credits is not None:
                    # The credit this email got, so the scenario works again. Only a credit with this
                    # email's message ID is deleted.
                    self._delete_credit(item["OrderId"], message_id)
            except Exception:  # noqa: BLE001 - kept, to try again with the next clean-up
                failed.append((sender, message_id))
        # The senders' handover and answer counts, so the daily limits don't stop the next run.
        # Not counted as emails deleted.
        for sender in dict.fromkeys(sender for sender, _ in keys):
            for key in counter_keys(sender):
                try:
                    self.table.delete_item(Key=key)
                except Exception:  # noqa: BLE001
                    failed.append((key["Sender"], key["MessageId"]))
        return deleted, failed

    def _delete_credit(self, order_id: str, message_id: str) -> None:
        from botocore.exceptions import ClientError  # noqa: PLC0415

        try:
            self.credits.delete_item(Key={"OrderId": order_id}, ConditionExpression="MessageId = :m",
                                     ExpressionAttributeValues={":m": message_id})
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise


# -- The tests ------------------------------------------------------------------------------------

def test_commands(stack: str, cases: list[dict]) -> dict[str, dict]:
    """The commands the Tests tab may run, by key. The page names a key and nothing else."""
    python = [sys.executable, "-I", "-u"]
    pytest = python + ["-m", "pytest", "-q", "-p", "no:cacheprovider"]
    # Each case that goes to a person, and each late reply after that, emails the call centre once.
    to_person = sum((c["expected_route"] == "person") + ((c.get("then") or {}).get("expected_route") in ("person", "none")
                    and c["expected_route"] != "none") for c in cases)
    answered = sum(1 for c in cases if c["expected_route"] != "person"
                   and (c.get("then") or {}).get("expected_route") != "person")
    deployed = python + ["source/test/test_complaints.py", "--stack", stack]
    return {
        "unit": {"title": "Unit tests",
                 "detail": "The engine, the pipeline, the escalation rules and this console, with stand-ins for the models "
                           "and AWS. Makes no AWS calls.",
                 "argv": pytest + ["source/test/unit"], "emails": 0},
        "stack": {"title": "Stack tests",
                  "detail": "Synthesizes the CDK stack with example settings, and checks the settings, its resources, its "
                            "IAM policies and cdk-nag's findings. Makes no AWS calls.",
                  "argv": pytest + ["deployment/tests"], "emails": 0},
        "deployed": {"title": f"Deployed runtime: the {answered} emails that need no person",
                     "detail": "Sends each to the runtime as an SES event, checks the stored category and route, and has a "
                               "judge model score each answer and look for promises. Calls the models, and deletes its "
                               "records afterwards.",
                     "argv": deployed, "emails": 0},
        "deployed-no-judge": {"title": f"Deployed runtime: the {answered} emails, without the judge",
                              "detail": "The same, checking only the category and route. Quicker.",
                              "argv": deployed + ["--no-judge"], "emails": 0},
        "deployed-all": {"title": f"Deployed runtime: all {len(cases)} test emails",
                         "detail": f"Adds the ones that go to a person: {to_person} handovers. The runtime hands each of them to the "
                                   "call centre, by email or as an Amazon Connect contact.",
                         "argv": deployed + ["--with-handover"], "emails": to_person},
    }


class Jobs:
    """Runs one test command at a time, and keeps its output for the page to read."""

    def __init__(self, tests: dict[str, dict], *, cwd: Path = ROOT, env: dict | None = None, popen=subprocess.Popen):
        self.tests, self.cwd, self.env, self.popen = tests, cwd, env, popen
        self.jobs: dict[str, dict] = {}
        self._lock = threading.Lock()

    def listing(self) -> list[dict]:
        return [{"key": key, "title": test["title"], "detail": test["detail"], "emails": test["emails"],
                 "command": "python " + shlex.join(a for a in test["argv"][1:] if a not in ("-I", "-u"))}
                for key, test in self.tests.items()]

    def start(self, body: dict) -> dict:
        key = str(body.get("test", ""))
        test = self.tests.get(key)
        if test is None:
            raise ConsoleError(f"No test {key!r}.")
        if test["emails"] and body.get("confirmed") is not True:
            raise ConsoleError(f"This run sends the call centre {test['emails']} handover emails. Confirm it first.")
        with self._lock:
            if any(job["exit"] is None for job in self.jobs.values()):
                raise ConsoleError("A test is running. Wait for it to finish, or stop it.")
            process = self.popen(test["argv"], cwd=str(self.cwd), env=self.env, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, text=True, bufsize=1, errors="replace")
            job = {"id": uuid.uuid4().hex, "key": key, "title": test["title"], "process": process, "output": "",
                   "started": time.monotonic(), "seconds": None, "exit": None, "stopped": False}
            self.jobs = {job["id"]: job}
        threading.Thread(target=self._read, args=(job,), daemon=True).start()
        return {"job": job["id"], "title": test["title"]}

    def _read(self, job: dict) -> None:
        for line in job["process"].stdout:
            with self._lock:
                if len(job["output"]) < MAX_JOB_OUTPUT_CHARS:
                    job["output"] += line
        code = job["process"].wait()
        with self._lock:
            job["exit"], job["seconds"] = code, round(time.monotonic() - job["started"], 1)

    def read(self, job_id: str, offset: int) -> dict:
        with self._lock:
            job = self.jobs.get(job_id)
            if job is None:
                raise ConsoleError("No such test run.")
            status = ("running" if job["exit"] is None else "stopped" if job["stopped"]
                      else "passed" if job["exit"] == 0 else "failed")
            return {"status": status, "exit": job["exit"], "output": job["output"][offset:],
                    "next": len(job["output"]), "title": job["title"],
                    "seconds": job["seconds"] if job["seconds"] is not None else round(time.monotonic() - job["started"], 1)}

    def stop(self, job_id: str) -> dict:
        with self._lock:
            job = self.jobs.get(job_id)
            if job is None:
                raise ConsoleError("No such test run.")
            if job["exit"] is None:
                job["stopped"] = True
                job["process"].terminate()
        return {"stopping": True}

    def stop_all(self) -> None:
        for job_id, job in list(self.jobs.items()):
            if job["exit"] is None:
                self.stop(job_id)


# -- The console ----------------------------------------------------------------------------------

# -- The Demo tab -----------------------------------------------------------------------------------

# The demos the Demo tab walks through. Each one's emails are a test case's in test_complaints.json: its
# first email, then the reply in "then". "answer" and "handover" hold what the engine writes word for
# word, in the customer's answer and in the handover; a turn with a handover goes to a person. The unit
# tests check each one against the engine's code. "{company}" is the deployment's company name.
DEMOS = [
    {"title": "Flow A: where is my order?", "case": "Late order",
     "shows": "Code finds the order from the email and the sender, and the AI answers from the order data. The "
              "reply comes back in the same thread, and the AI answers it with the conversation so far.",
     "turns": [
         {"expect": "An answer within a minute or two: the Greenleaf Market order is late, with an apology, and "
                    "Sam is bringing it, in about 12 minutes. It promises nothing the order data doesn't say.",
          "answer": ["Note: This message was generated and sent by an AI assistant on behalf of {company}."]},
         {"expect": "An answer in the same thread, with the order's status and Sam's estimate again."},
     ]},
    {"title": "Flow B: a missing item, then another", "case": "Missing item",
     "shows": "The model names the missing item. Code checks it against the order and the limits, gives the credit "
              "and writes the sentence that reports it. A second credit for the same order goes to a person.",
     "turns": [
         {"expect": "An apology, and the sentence code wrote about the credit.",
          "answer": ["We have added a credit of $3.49 to your account for Oat milk, 1 litre from order SD-104514."]},
         {"expect": "The acknowledgement, and a handover with the conversation so far. No second credit.",
          "answer": ["a member of the team will reply to you by email."],
          "handover": ["A reply in a conversation the AI was answering.", "The order was credited before.",
                       "Credit: denied (already_credited)"]},
     ]},
    {"title": "Flows C and D: an allergen, then a late reply", "case": "Allergen",
     "shows": "A rule in code sends safety emails to a person, and the AI writes no answer. Once a person has the "
              "conversation, the AI stays out of it.",
     "turns": [
         {"expect": "The acknowledgement, which begins with where to get help now, and a handover with the reason "
                    "and the order.",
          "answer": ["If anyone is hurt or unwell, contact a doctor or the emergency services now."],
          "handover": ["Emails about allergen exposure always go to a person.", "Order: SD-104520 from Lotus Noodle House"]},
         {"expect": "No answer. A second handover, linked to the first, with the conversation so far.",
          "handover": ["A follow-up in a conversation a person is handling."]},
     ]},
]


def demo_settings(outputs: dict, engine_env: dict, account: str, setup_state: dict) -> dict:
    """What the Demo tab says about this deployment: where handovers go, which addresses the engine
    treats as the sample's customers, whether email reaches the runtime, and the limits a demo meets."""
    if str(AGENT_CODE) not in sys.path:
        sys.path.insert(0, str(AGENT_CODE))
    import limits  # noqa: PLC0415

    connect = None
    found = re.fullmatch(r"arn:aws[a-z-]*:connect:([a-z0-9-]+):(\d{12}):instance/([0-9a-f-]+)",
                         outputs.get("ConnectInstanceArn") or "")
    if found:
        role = outputs.get("ConnectRoleArn") or ""
        connect = {"region": found.group(1), "account": found.group(2), "instance": found.group(3),
                   "otherAccount": found.group(2) != account, "role": "" if role == "none" else role}
    try:
        aliases = json.loads(engine_env.get("CUSTOMER_ALIASES") or "{}")
    except json.JSONDecodeError:
        aliases = {}
    return {"connect": connect, "aliases": aliases if isinstance(aliases, dict) else {},
            "companyName": outputs.get("CompanyName") or engine_env.get("COMPANY_NAME") or "",
            "emailReady": bool(setup_state.get("ingressPointId")),
            "handoverLimit": limits.HANDOVERS_PER_SENDER_PER_DAY, "creditLimitCents": limits.CREDIT_LIMIT_CENTS}


@dataclass
class Conversation:
    id: str
    engine: str
    customer: str
    # The Message-ID header of each email sent so far, oldest first: a reply's References.
    header_ids: list = field(default_factory=list)
    last: dict | None = None
    busy: bool = False


class Console:
    """What the page asks for. The engines, the test runner and the setup reader are passed in, so the
    tests can use stand-ins for them."""

    def __init__(self, *, cases: list[dict], engines: dict, problems: dict[str, str], complaints_address: str,
                 call_centre: str, jobs: Jobs, overview=lambda: [], diagrams=(), require_dmarc: bool = True,
                 demo: dict | None = None):
        self.cases = {case["name"]: case for case in cases}
        self.engines, self.problems = engines, problems
        self.complaints_address = complaints_address or "help@example.com"
        self.call_centre = call_centre
        self.jobs, self.overview, self.diagrams = jobs, overview, list(diagrams)
        self.require_dmarc = require_dmarc
        self.demo = demo or {}
        self.conversations: dict[str, Conversation] = {}
        # Every record the deployed runtime may have stored for this console, as (sender, message ID),
        # so a clean-up deletes those and nothing else.
        self.created: list[tuple[str, str]] = []
        self._lock = threading.Lock()

    def state(self) -> dict:
        engines = {}
        for name in ("local", "deployed"):
            engine = self.engines.get(name)
            engines[name] = {"ready": engine is not None, "problem": self.problems.get(name, ""),
                             **(engine.info() if engine else {})}
        return {"engines": engines, "callCentre": self.call_centre, "supportAddress": self.complaints_address,
                "cases": [{"name": c["name"], "flow": c.get("flow", ""), "sender": c.get("sender", ""),
                           "subject": c["payload"]["subject"], "text": c["payload"]["emailBody"],
                           "category": c.get("expected_category") or "", "subcategory": c.get("expected_subcategory") or "",
                           "route": c["expected_route"], "credit": c.get("expected_credit") or "",
                           "automated": bool(c.get("automated")), "then": (c.get("then") or {}).get("emailBody", "")}
                          for c in self.cases.values()],
                "tests": self.jobs.listing(), "diagrams": self.diagrams, "stored": len(self.created),
                "demo": {**self.demo, "scripts": DEMOS}}

    def new_conversation(self, body: dict) -> dict:
        engine = str(body.get("engine", ""))
        if engine not in self.engines:
            raise ConsoleError(self.problems.get(engine) or f"No engine {engine!r}.")
        customer = str(body.get("customer") or "").strip().lower() or f"customer-{uuid.uuid4().hex[:8]}@example.com"
        if not ADDRESS.match(customer):
            raise ConsoleError(f"{customer!r} is not one email address.")
        if customer in {self.complaints_address.lower(), (self.call_centre or "").lower()}:
            raise ConsoleError("Use an address other than the support address and the call centre's.")
        conversation = Conversation(id=uuid.uuid4().hex, engine=engine, customer=customer)
        with self._lock:
            idle = [key for key, c in self.conversations.items() if not c.busy]
            while len(self.conversations) >= MAX_CONVERSATIONS and idle:
                del self.conversations[idle.pop(0)]
            self.conversations[conversation.id] = conversation
        return {"id": conversation.id, "engine": engine, "customer": customer}

    def _conversation(self, body: dict) -> Conversation:
        conversation = self.conversations.get(str(body.get("id", "")))
        if conversation is None:
            raise ConsoleError("Start a conversation first.")
        if conversation.engine == "deployed" and body.get("allowHandover") is not True:
            raise ConsoleError(f"The deployed runtime hands each email that needs a person to the call centre at "
                               f"{self.call_centre}, by email or as an Amazon Connect contact. Tick \"Allow handover emails\" to send to it.")
        return conversation

    def send(self, body: dict) -> dict:
        conversation = self._conversation(body)
        subject = one_line(body.get("subject"), MAX_SUBJECT_CHARS)
        text = str(body.get("text") or "").strip()
        if not text:
            raise ConsoleError("Write the email's text.")
        if len(text) > MAX_TEXT_CHARS:
            raise ConsoleError(f"The text is over {MAX_TEXT_CHARS:,} characters.")
        dmarc = str(body.get("dmarc") or "PASS").upper()
        if dmarc not in DMARC_VERDICTS:
            raise ConsoleError(f"The DMARC verdict must be one of {', '.join(DMARC_VERDICTS)}.")
        automated = body.get("automated") is True
        case = None
        if body.get("case"):
            case = self.cases.get(str(body["case"]))
            if case is None:
                raise ConsoleError(f"No test email {body['case']!r}.")
        if len(conversation.header_ids) >= MAX_MESSAGES:
            raise ConsoleError(f"A conversation here holds at most {MAX_MESSAGES} emails. Start a new one.")

        message_id = f"console-{uuid.uuid4().hex}"
        header_id = f"<console-{uuid.uuid4().hex[:20]}@{conversation.customer.split('@', 1)[1]}>"
        references = list(conversation.header_ids) if body.get("reply") is True else []
        event = build_event(customer=conversation.customer, to=self.complaints_address, subject=subject, text=text,
                            message_id=message_id, header_id=header_id, references=references, dmarc=dmarc,
                            automated=automated)
        result = self._deliver(conversation, event, message_id)
        with self._lock:
            conversation.header_ids.append(header_id)
            conversation.last = {"event": event, "messageId": message_id, "dmarc": dmarc, "automated": automated}
        result.update({"messageId": message_id, "headerId": header_id, "references": references, "subject": subject,
                       "text": text, "dmarc": dmarc, "automated": automated, "redelivered": False, "event": event})
        if case and not references:
            result["expected"] = compare(case, result.get("item"), result.get("response") or {})
        result["note"] = self._note(conversation, result, dmarc, automated, redelivered=False)
        return result

    def redeliver(self, body: dict) -> dict:
        conversation = self._conversation(body)
        last = conversation.last
        if last is None:
            raise ConsoleError("Send an email in this conversation first.")
        result = self._deliver(conversation, last["event"], last["messageId"])
        result.update({"messageId": last["messageId"], "redelivered": True, "dmarc": last["dmarc"],
                       "automated": last["automated"], "event": last["event"]})
        result["note"] = self._note(conversation, result, last["dmarc"], last["automated"], redelivered=True)
        return result

    def _deliver(self, conversation: Conversation, event: dict, message_id: str) -> dict:
        with self._lock:
            if conversation.busy:
                raise ConsoleError("This conversation is still waiting for the engine.")
            conversation.busy = True
            if conversation.engine == "deployed":
                # Before the call: the runtime stores the record even when the call times out here.
                self.created.append((conversation.customer, message_id))
        try:
            outcome = self.engines[conversation.engine].send(event, sender=conversation.customer, message_id=message_id)
        except Exception as error:  # noqa: BLE001 - shown on the page
            raise ConsoleError(f"The {conversation.engine} engine failed: {type(error).__name__}: {error}") from None
        finally:
            with self._lock:
                conversation.busy = False
        response = outcome.get("response") or {}
        outcome.update({"engine": conversation.engine, "customer": conversation.customer,
                        "disposition": response.get("disposition", ""),
                        "context": response.get("context") or {},
                        "reply": (response.get("body") or {}).get("text", ""), "item": shown_item(outcome.get("item"))})
        return outcome

    def _note(self, conversation, result, dmarc, automated, *, redelivered: bool) -> str:
        """What happened that the response doesn't show, for the deployed runtime."""
        if conversation.engine != "deployed":
            return ""
        item = result.get("item")
        if redelivered and item:
            return "A duplicate delivery: the runtime returned the response it stored the first time, and sent no email."
        if item and item.get("Escalated"):
            return f"The runtime handed this email to the call centre at {self.call_centre}."
        if not item and automated:
            return "Nothing stored: automated mail gets NO_REPLY before the runtime reads or stores anything."
        if not item and dmarc != "PASS" and self.require_dmarc:
            return (f"Nothing stored: the sender didn't pass DMARC, so the runtime handed the email to the call centre at "
                    f"{self.call_centre} and sent the customer nothing.")
        return ""

    def cleanup(self) -> dict:
        with self._lock:
            keys = list(dict.fromkeys(self.created))
            self.created.clear()
            self.conversations = {key: c for key, c in self.conversations.items() if c.busy}
        deleted, failed = 0, []
        if keys and "deployed" in self.engines:
            deleted, failed = self.engines["deployed"].delete(keys)
        if failed:
            with self._lock:
                self.created.extend(failed)
        local = self.engines["local"].clear() if "local" in self.engines else 0
        return {"deleted": deleted, "failed": len(failed), "local": local}


# -- Reading the setup ----------------------------------------------------------------------------

def diagram_list(readme: Path = DIAGRAMS / "README.md") -> list[dict]:
    """The diagrams docs/diagrams/README.md lists in its table, with an exported PNG."""
    try:
        text = readme.read_text()
    except OSError:
        return []
    rows = re.findall(r"^\| \[([a-z0-9-]+)\]\(#[^)]*\) \| (.+?) \|$", text, re.MULTILINE)
    return [{"name": name, "title": title} for name, title in rows if (readme.parent / f"{name}.png").is_file()]


def stack_outputs(cloudformation, stack: str) -> tuple[dict, dict]:
    found = cloudformation.describe_stacks(StackName=stack)["Stacks"][0]
    return found, {o["OutputKey"]: o["OutputValue"] for o in found.get("Outputs", [])}


def load_settings_module():
    spec = importlib.util.spec_from_file_location("deployment_settings", SETTINGS_FILE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def sample_defaults(region: str, runtime_env: dict | None = None) -> dict:
    """The sample's settings, with example addresses, and the models of runtime_env when it has them."""
    prefix = {"us": "us", "ca": "us", "eu": "eu", "ap": "apac"}.get(region.split("-")[0], "global")
    settings = {"SMALL_MODEL_ID": f"{prefix}.anthropic.claude-haiku-5-5",
                "LARGE_MODEL_ID": f"{prefix}.anthropic.claude-opus-4-5-20251101-v1:0", "SMALL_MODEL_THINKING": "off",
                "COMPANY_NAME": "AnyCompany Speedy Delivery", "REQUIRE_DMARC": "true", "TTL_DAYS": "180",
                "HANDOVER_FROM": "help@help.example.com", "CALL_CENTRE_ADDRESS": "callcentre@example.com",
                "CUSTOMER_ALIASES": "{}"}
    for key in ("SMALL_MODEL_ID", "LARGE_MODEL_ID", "SMALL_MODEL_THINKING"):
        if (runtime_env or {}).get(key):
            settings[key] = str(runtime_env[key])
    return settings


def engine_settings(runtime_env: dict | None, context: dict, region: str, account: str,
                    sample_stack: bool = True) -> tuple[dict, str]:
    """The local engine's settings: the deployed runtime's, or else those deployment would use. A stack
    from another sample lends only its models."""
    if runtime_env and not sample_stack:
        return sample_defaults(region, runtime_env), "the sample's defaults, with the stack's models"
    if runtime_env and runtime_env.get("SMALL_MODEL_ID") and runtime_env.get("LARGE_MODEL_ID"):
        return {key: str(runtime_env.get(key, "")) for key in ENGINE_SETTINGS}, "the deployed runtime"

    class Context:
        def try_get_context(self, key):
            return context.get(key)

    os.environ.setdefault("CDK_DEFAULT_REGION", region)
    os.environ.setdefault("CDK_DEFAULT_ACCOUNT", account)
    settings = load_settings_module().load(Context())
    return {"SMALL_MODEL_ID": settings.small_model_id, "LARGE_MODEL_ID": settings.large_model_id,
            "SMALL_MODEL_THINKING": settings.small_model_thinking, "COMPANY_NAME": settings.company_name,
            "REQUIRE_DMARC": str(settings.require_dmarc).lower(), "HANDOVER_FROM": settings.support_address,
            "CALL_CENTRE_ADDRESS": settings.call_centre_address, "TTL_DAYS": "180",
            "CUSTOMER_ALIASES": json.dumps(settings.customer_aliases)}, "deployment/cdk.context.json"


def git(*args: str) -> str:
    try:
        # No shell, and the arguments come from this file's own calls.
        return subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True,  # nosec B603
                              timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


class Overview:
    """The Setup tab: read from AWS and this checkout each time, one section at a time, so one failing
    call doesn't hide the rest."""

    def __init__(self, session, *, stack: str, profile: str | None, identity: dict, engine_note: str):
        self.session, self.stack, self.profile, self.identity = session, stack, profile, identity
        self.engine_note = engine_note

    def read(self) -> list[dict]:
        sections = [("This computer", self._computer), ("Stack", self._stack), ("Runtime", self._runtime),
                    ("SES account", self._ses), ("Email setup", self._email_setup), ("Local engine", self._local)]
        result = []
        for title, read in sections:
            try:
                result.append({"title": title, "rows": read()})
            except Exception as error:  # noqa: BLE001 - shown in its section
                result.append({"title": title, "error": f"{type(error).__name__}: {error}"})
        return result

    def _computer(self) -> list[list[str]]:
        import boto3  # noqa: PLC0415

        changed = len([line for line in git("status", "--porcelain").splitlines() if line.strip()])
        return [["Account", self.identity.get("Account", "")], ["Caller", self.identity.get("Arn", "")],
                ["Region", self.session.region_name], ["Profile", self.profile or "the default credentials"],
                ["Branch", f"{git('rev-parse', '--abbrev-ref', 'HEAD')} at {git('rev-parse', '--short', 'HEAD')}"],
                ["Uncommitted changes", f"{changed} files" if changed else "none"],
                ["Python and boto3", f"{sys.version.split()[0]}, boto3 {boto3.__version__}"]]

    def _stack(self) -> list[list[str]]:
        found, outputs = stack_outputs(self.session.client("cloudformation"), self.stack)
        updated = found.get("LastUpdatedTime") or found.get("CreationTime")
        rows = [["Name", self.stack], ["Status", found.get("StackStatus", "")],
                ["Last changed", updated.isoformat(timespec="minutes") if updated else ""]]
        return rows + [[key, value] for key, value in sorted(outputs.items())]

    def _runtime(self) -> list[list[str]]:
        _, outputs = stack_outputs(self.session.client("cloudformation"), self.stack)
        runtime = self.session.client("bedrock-agentcore-control").get_agent_runtime(agentRuntimeId=outputs["RuntimeId"])
        env = runtime.get("environmentVariables") or {}
        updated = runtime.get("lastUpdatedAt")
        return [["Name", runtime.get("agentRuntimeName", "")], ["Status", runtime.get("status", "")],
                ["Version", str(runtime.get("agentRuntimeVersion", ""))],
                ["Last changed", updated.isoformat(timespec="minutes") if updated else ""],
                ["Small model", env.get("SMALL_MODEL_ID", "")], ["Thinking on the small model", env.get("SMALL_MODEL_THINKING", "")],
                ["Large model", env.get("LARGE_MODEL_ID", "")], ["Requires DMARC", env.get("REQUIRE_DMARC", "")],
                ["Handover from", env.get("HANDOVER_FROM", "")], ["Call centre", env.get("CALL_CENTRE_ADDRESS", "")],
                ["Records kept for", f"{env.get('TTL_DAYS', '')} days"]]

    def _ses(self) -> list[list[str]]:
        ses = self.session.client("sesv2")
        account = ses.get_account()
        quota = account.get("SendQuota", {})
        rows = [["Sending", "enabled" if account.get("SendingEnabled") else "paused"],
                ["Production access", "yes" if account.get("ProductionAccessEnabled")
                 else "no: in the sandbox, SES sends only to verified addresses, including the call centre"],
                ["Quota", f"{quota.get('SentLast24Hours', 0):,.0f} of {quota.get('Max24HourSend', 0):,.0f} sent in the last 24 hours"]]
        _, outputs = stack_outputs(self.session.client("cloudformation"), self.stack)
        identity = outputs.get("SesIdentity", "")
        if identity:
            found = ses.get_email_identity(EmailIdentity=identity)
            mail_from = found.get("MailFromAttributes", {})
            rows += [["Identity", f"{identity}: {'verified' if found.get('VerifiedForSendingStatus') else 'not verified'}"],
                     ["DKIM", found.get("DkimAttributes", {}).get("Status", "")],
                     ["MAIL FROM domain", f"{mail_from.get('MailFromDomain', '(none)')}: {mail_from.get('MailFromDomainStatus', '')}"]]
        centre = outputs.get("CallCentreAddress", "")
        if centre and not account.get("ProductionAccessEnabled"):
            rows.append(["Call centre verified", self._verified(ses, centre)])
        return rows

    @staticmethod
    def _verified(ses, address: str) -> str:
        for identity in (address, address.split("@", 1)[1]):
            try:
                if ses.get_email_identity(EmailIdentity=identity).get("VerifiedForSendingStatus"):
                    return f"yes, as {identity}"
            except ses.exceptions.NotFoundException:
                continue
        return "no: the handover email can't reach it until it is verified, or the account has production access"

    def _email_setup(self) -> list[list[str]]:
        state = read_json(SETUP_STATE_FILE)
        if not state:
            return [["Status", "Not set up: there is no deployment/.setup-state.json. Until the setup script runs, email "
                               "can't reach the runtime. This page sends SES events to it directly."]]
        return [[key, str(value)] for key, value in state.items() if not isinstance(value, (dict, list))]

    def _local(self) -> list[list[str]]:
        return [["Settings", self.engine_note]]


# -- The web server -------------------------------------------------------------------------------

def make_handler(console: Console, port: int):
    origins = {f"http://{HOST}:{port}", f"http://localhost:{port}"}
    hosts = {f"{HOST}:{port}", f"localhost:{port}"}
    diagrams = {f"/diagrams/{d['name']}.png": DIAGRAMS / f"{d['name']}.png" for d in console.diagrams}

    class Handler(BaseHTTPRequestHandler):
        server_version = "SupportConsole"

        def _reply(self, status: int, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", PAGE_POLICY)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, value) -> None:
            self._reply(status, json.dumps(value, default=str).encode("utf-8"), "application/json")

        def _host_ok(self) -> bool:
            # A name other than this host and port is a DNS rebinding attempt, or a mistake.
            if self.headers.get("Host") in hosts:
                return True
            self._json(421, {"error": "Use the address the console printed."})
            return False

        def do_GET(self) -> None:  # noqa: N802 - the http.server interface
            if not self._host_ok():
                return
            url = urlsplit(self.path)
            query = {key: values[0] for key, values in parse_qs(url.query).items()}
            try:
                if url.path in STATIC:
                    name, content_type = STATIC[url.path]
                    self._reply(200, (PAGE_DIR / name).read_bytes(), content_type)
                elif url.path in diagrams:
                    self._reply(200, diagrams[url.path].read_bytes(), "image/png")
                elif url.path == "/api/state":
                    self._json(200, console.state())
                elif url.path == "/api/overview":
                    self._json(200, {"sections": console.overview()})
                elif url.path == "/api/tests/job":
                    offset = int(query.get("from", "0") or 0)
                    self._json(200, console.jobs.read(query.get("id", ""), max(offset, 0)))
                else:
                    self._json(404, {"error": "Not found."})
            except (ConsoleError, ValueError) as error:
                self._json(400, {"error": str(error)})

        def do_POST(self) -> None:  # noqa: N802
            if not self._host_ok():
                return
            # Only the console's own page: a page on another site sends its own Origin, and can't
            # send JSON here without a preflight, which this server never answers.
            if self.headers.get("Origin") not in origins:
                self._json(403, {"error": "Only the console's own page can do that."})
                return
            if not str(self.headers.get("Content-Type", "")).startswith("application/json"):
                self._json(415, {"error": "Send JSON."})
                return
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_REQUEST_BYTES:
                self._json(413, {"error": "That is more than 256 KB."})
                return
            routes = {"/api/conversation/new": console.new_conversation, "/api/conversation/send": console.send,
                      "/api/conversation/redeliver": console.redeliver, "/api/cleanup": lambda body: console.cleanup(),
                      "/api/tests/start": console.jobs.start,
                      "/api/tests/stop": lambda body: console.jobs.stop(str(body.get("job", "")))}
            route = routes.get(urlsplit(self.path).path)
            if route is None:
                self._json(404, {"error": "Not found."})
                return
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(body, dict):
                    raise ConsoleError("Send a JSON object.")
                self._json(200, route(body))
            except (ConsoleError, ValueError) as error:
                self._json(400, {"error": str(error)})
            except Exception as error:  # noqa: BLE001 - shown on the page
                self._json(500, {"error": f"{type(error).__name__}: {error}"})

        def log_message(self, format, *args) -> None:  # noqa: A002 - the http.server interface
            # The method, path and status only: request bodies hold complaint text and addresses.
            sys.stderr.write(f"{self.command} {urlsplit(self.path).path} {args[1] if len(args) > 1 else ''}\n")

    return Handler


def build(args) -> tuple[Console, str]:
    """The console, from the account, the stack and the settings. Returns it and a note for the terminal."""
    import boto3  # noqa: PLC0415
    from botocore.config import Config  # noqa: PLC0415

    session = boto3.Session(profile_name=args.profile, region_name=args.region)
    region = session.region_name
    if not region:
        raise SystemExit("No Region: pass --region, or set AWS_REGION and AWS_DEFAULT_REGION.")
    # The engine's code and the test commands create their own boto3 sessions; these make them use
    # the same Region and credentials as this console. boto3 reads AWS_DEFAULT_REGION, the CDK AWS_REGION.
    os.environ["AWS_REGION"] = os.environ["AWS_DEFAULT_REGION"] = region
    if args.profile:
        os.environ["AWS_PROFILE"] = args.profile
    # The test commands' environment, without the engine settings the local engine puts in this
    # process's: the unit tests expect them unset.
    test_env = {key: value for key, value in os.environ.items() if key not in ENGINE_SETTINGS}
    try:
        identity = session.client("sts").get_caller_identity()
    except Exception as error:  # noqa: BLE001
        raise SystemExit(f"These AWS credentials don't work: {error}") from None

    context = read_json(CONTEXT_FILE)
    stack = args.stack or str(context.get("stackName") or DEFAULT_STACK)
    cases = json.loads(TEST_FILE.read_text())
    problems: dict[str, str] = {}
    outputs, runtime_env = {}, None
    try:
        _, outputs = stack_outputs(session.client("cloudformation"), stack)
        runtime_env = session.client("bedrock-agentcore-control").get_agent_runtime(
            agentRuntimeId=outputs["RuntimeId"]).get("environmentVariables") or {}
    except Exception as error:  # noqa: BLE001
        problems["deployed"] = f"Stack {stack} in {region} can't be read, or has no runtime: {type(error).__name__}: {error}"

    sample_stack = "CreditsTableName" in outputs
    if outputs and not sample_stack:
        problems["deployed"] = (f"Stack {stack} isn't a Speedy Delivery stack: it has no CreditsTableName output. "
                                "Deploy this sample's stack, or choose it with --stack.")
    engines: dict = {}
    if "deployed" not in problems:
        engines["deployed"] = DeployedEngine(
            # The engine answers within its 50-second budget; a runtime starting up can take longer on its first call.
            agentcore=session.client("bedrock-agentcore", config=Config(read_timeout=120, connect_timeout=10,
                                                                        retries={"max_attempts": 1})),
            table=session.resource("dynamodb").Table(outputs["MessagesTableName"]), runtime_arn=outputs["RuntimeArn"],
            credits=session.resource("dynamodb").Table(outputs["CreditsTableName"]))

    settings: dict = {}
    if importlib.util.find_spec("strands") is None:
        problems["local"] = ("Strands Agents isn't installed in this Python. Install source/agent-code/requirements.txt "
                             "in the virtual environment.")
    else:
        try:
            settings, source = engine_settings(runtime_env, context, region, identity["Account"], sample_stack)
            engines["local"] = LocalEngine(settings, source=source)
        except Exception as error:  # noqa: BLE001
            problems["local"] = f"No settings for the local engine: deploy the stack, or fill in {CONTEXT_FILE.name}. {error}"
    note = (f"from {engines['local'].source}" if "local" in engines else problems["local"])

    console = Console(
        cases=cases, engines=engines, problems=problems,
        complaints_address=outputs.get("SupportAddress") or settings.get("HANDOVER_FROM", ""),
        call_centre=outputs.get("CallCentreAddress") or settings.get("CALL_CENTRE_ADDRESS", ""),
        jobs=Jobs(test_commands(stack, cases), env=test_env),
        overview=Overview(session, stack=stack, profile=args.profile, identity=identity, engine_note=note).read,
        diagrams=diagram_list(), require_dmarc=str((runtime_env or settings).get("REQUIRE_DMARC", "true")).lower() != "false",
        demo=demo_settings(outputs, runtime_env or settings, identity["Account"], read_json(SETUP_STATE_FILE)))
    return console, f"account {identity['Account']}, {region}, stack {stack}"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--profile", help="An AWS CLI profile. Default: the default credentials.")
    parser.add_argument("--region", help="Default: AWS_REGION, AWS_DEFAULT_REGION or the profile's Region.")
    parser.add_argument("--stack", help=f"The CDK stack. Default: stackName in deployment/cdk.context.json, or {DEFAULT_STACK}.")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"The port on {HOST}. Default {DEFAULT_PORT}.")
    parser.add_argument("--no-browser", action="store_true", help="Don't open the page in a browser.")
    args = parser.parse_args()

    console, where = build(args)
    for name, problem in console.problems.items():
        print(f"The {name} engine is unavailable: {problem}", flush=True)
    try:
        server = ThreadingHTTPServer((HOST, args.port), make_handler(console, args.port))
    except OSError as error:
        raise SystemExit(f"Can't listen on {HOST}:{args.port}: {error.strerror}. Choose another with --port.") from None
    server.daemon_threads = True
    url = f"http://{HOST}:{args.port}/"
    print(f"Speedy Delivery console: {url}  ({where}; Ctrl+C to stop)", flush=True)
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print()
    finally:
        server.server_close()
        console.jobs.stop_all()
        offer_cleanup(console)


def offer_cleanup(console: Console) -> None:
    """On the way out, offers to delete the records this console created in the messages table.
    Once it stops, nothing records which records those were."""
    count = len(set(console.created))
    if not count:
        return
    print(f"{count} records this console created on the deployed runtime are still in the messages table.")
    if not sys.stdin.isatty():
        print("They expire on their own, after the stack's TTL. Press Clean up on the page before you stop the console.")
        return
    try:
        answer = input("Delete them now? [y/N] ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        answer = ""
    if answer in ("y", "yes"):
        result = console.cleanup()
        print(f"Deleted {result['deleted']}." + (f" {result['failed']} could not be deleted." if result["failed"] else ""))
    else:
        print("Kept. They expire on their own, after the stack's TTL.")


if __name__ == "__main__":
    main()
