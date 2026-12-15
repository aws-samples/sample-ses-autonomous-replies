#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""A local web page for the person who deployed City Tours: the SES setup at a glance, and an issue
of the newsletter sent to the readers you choose.

Usage, from the City_Tours_Newsletter_sample folder, after scripts/setup_ses.py:
    python3 scripts/console.py [--port 8790] [--no-browser]

It prints http://127.0.0.1:8790/#token=<a token for this run>, and on macOS opens it in your
default browser. Elsewhere, paste it into your browser's address bar. The page shows:

- the SES account, the From address's identity, the threading configuration set, the rule set and
  its rules, the ingress point, the stack's outputs and the readers, read from AWS each time;
- the issues under newsletter/, with a preview of each tier's version;
- the readers you choose: from the readers table, from a CSV file in the format of
  newsletter_subscribers.csv (email,first_name), or typed in, each with what would happen to them,
  before anything is sent;
- the archive check: the code a reply should end with now, and whether the code at the end of an
  answer you paste matches it. It reads the tables as scripts/run_archive_check.py --expected
  does, and doesn't call the agent.

It sends as scripts/send_newsletter.py does: one email per reader, through the configuration set
scripts/setup_ses.py recorded, after giving the agent the issue's text. Members get the member
version and subscribers the subscriber version. A reader who opted out is never sent to. Any other
address gets the issue only when you tick "Add new addresses as newsletter subscribers", which adds
it to the readers table as scripts/seed_data.py does.

The server listens on 127.0.0.1, so only this computer can reach it, and it answers only requests
addressed to that host and port. The address it prints ends with #token= and a token made for this
run. The page sends the token with each request to /api/, and the server refuses such a request
without it. Another user of this computer can reach 127.0.0.1 too, but doesn't have the token, so
can't read the readers or send. To keep the token from them, the console opens the address itself
only on macOS, where osascript reads it on its standard input: elsewhere the browser would get it
on its command line, and on Linux any user can list another's command lines. The page's own files
and the previews need no token: they hold no reader data. The server also refuses a request that
a browser marks as coming from another site, so another website open in it can't use the console.
"""

from __future__ import annotations

import argparse
import base64
import csv
import hmac
import io
import json
import pathlib
import re
import secrets
import socket
# Suppressed for the scanners: subprocess runs only /usr/bin/osascript, with a list and no shell.
import subprocess  # nosec B404
import sys
import time
import traceback
from datetime import datetime, timezone
from email.utils import parseaddr
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import newsletter  # noqa: E402  (beside this file)
import run_archive_check  # noqa: E402
import seed_data  # noqa: E402
import send_newsletter  # noqa: E402
import setup_ses  # noqa: E402

sys.path.append(str(run_archive_check.AGENT))
import archive_check  # noqa: E402  (the agent's own: how a reply's code is read and compared)

HOST = "127.0.0.1"
PAGE_DIR = pathlib.Path(__file__).resolve().parent / "console_page"
# The page's files, by the path the browser asks for. Nothing else is served from disk.
STATIC = {"/": ("index.html", "text/html; charset=utf-8"),
          "/console.js": ("console.js", "text/javascript; charset=utf-8"),
          "/console.css": ("console.css", "text/css; charset=utf-8")}
PAGE_POLICY = ("default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; frame-src 'self'; "
               "img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
# The preview is the email's own HTML, with inline styles and its images as data URLs, and no scripts.
PREVIEW_POLICY = "default-src 'none'; style-src 'unsafe-inline'; img-src data:; frame-ancestors 'self'"
MAX_BODY_BYTES = 1024 * 1024
# What each POST path runs. Each is under /api/, so a body is read only from a request with the token.
POST_ROUTES = {"/api/check": "check", "/api/send": "send", "/api/archive-check": "check_reply"}
# How long the server waits on a client's connection for each part of its request, or for it to
# take the answer. The server answers one request at a time, so a client that connected and sent
# nothing would otherwise hold it. Not handled: a program that keeps sending a byte at a time, or
# keeps opening connections that send nothing, holds it for as long as it does.
CLIENT_TIMEOUT_SECONDS = 5
# The header the page sends this run's token in, on each request to /api/.
AUTH_HEADER = "X-Console-Token"
# Control characters in the log as \xNN, as http.server's own log writes them, so that a request
# can't write escape sequences to the terminal.
LOG_ESCAPES = str.maketrans({code: f"\\x{code:02x}" for code in (*range(0x20), *range(0x7f, 0xa0))})
MAX_RECIPIENTS = 200
TIERS = send_newsletter.NEWSLETTER_TIERS
SEPARATORS = re.compile(r"[,;\n]+")
# What the code in a pasted answer means. The expected code is worked out when you check, so a
# change to the tables after the answer was written also gives "stale".
REPLY_MEANINGS = {
    "passed": "The answer was written with this checkout's instructions and tools, and the tours, issues and "
              "knowledge files the tables hold now.",
    "stale": "The answer has another code. An older version wrote it, or the deployed instructions or tools "
             "differ from this checkout: run npx cdk deploy. Uploading knowledge, sending a new issue or "
             "reloading the tours after the answer was written also changes the code.",
    "missing": "The answer has no code, or says \"not found\". Check that your own text in the reply said "
               "\"archive check\", and that you pasted the end of the agent's answer. If both are right, the "
               "code didn't reach the model.",
}


class ConsoleError(ValueError):
    """A request the console refuses, with the reason for the page."""


# -- Recipients -----------------------------------------------------------------------------------

def parse_recipients(csv_text: str = "", typed: str = "", selected=()) -> tuple[list[dict], list[str]]:
    """One entry per address, from a CSV file, typed text and the readers picked from the table,
    and the problems found.

    The CSV has an email column and an optional first_name column, as newsletter_subscribers.csv
    has, or no header and one address per line. Typed text takes addresses separated by commas,
    semicolons or new lines, with or without a name: "Ann <ann@example.com>".
    """
    found: dict[str, dict] = {}
    problems: list[str] = []

    def add(address: str, first_name: str, where: str) -> None:
        address, first_name = address.strip().lower(), first_name.strip()[:40]
        # U+FFFD takes the place of a character a conversion couldn't read. The page refuses a CSV
        # file that isn't UTF-8, but any text can still hold U+FFFD from an earlier conversion, and
        # a first name would be stored and greeted with it.
        damaged = next((text for text in (address, first_name) if "\ufffd" in text), "")
        if damaged:
            problems.append(f"{where}: {damaged!r} has the character U+FFFD, which a conversion leaves in place "
                            "of one it couldn't read. Correct it and check again.")
        elif not seed_data.EMAIL.fullmatch(address):
            problems.append(f"{where}: {address or '(empty)'!r} is not one email address.")
        elif address not in found:
            found[address] = {"email": address, "firstName": first_name}

    # newline="" lets the csv module end a line at CR, LF or CRLF, as seed_data.py's open() does.
    # strict makes a quote that never closes an error. Without it, the rest of the file, other
    # readers' addresses included, would be read as one first name.
    reader = csv.reader(io.StringIO(csv_text.lstrip("\ufeff"), newline=""), strict=True)
    # Each row with the line it starts on. Blank lines are left out but still counted, so the
    # number is the one a text editor shows.
    rows, line = [], 1
    try:
        for row in reader:
            if any(cell.strip() for cell in row):
                rows.append((line, row))
            line = reader.line_num + 1
    except csv.Error as error:  # such as that quote, or a field over the csv module's 131,072-character limit
        problem = f"CSV line {line} can't be read as CSV: {error}."
        # The csv module's message for text after a closing quote, as in "Ann" followed by a space,
        # says only what it expected: ',' expected after '"' (Python 3.9, 3.12 to 3.15).
        if "expected after" in str(error):
            problem += (" Something follows a closing quote, such as a space before the comma or at the end of the "
                        "line. Remove it, or move it inside the quotes.")
        problems.append(problem)
    header = [cell.strip().lower() for cell in rows[0][1]] if rows else []
    if "email" in header:
        email_at = header.index("email")
        name_at = header.index("first_name") if "first_name" in header else None
        rows = rows[1:]
    else:
        email_at, name_at = 0, None
    for line, row in rows:
        name = row[name_at] if name_at is not None and len(row) > name_at else ""
        add(row[email_at] if len(row) > email_at else "", name, f"CSV line {line}")

    for chunk in (part.strip() for part in SEPARATORS.split(typed)):
        if not chunk:
            continue
        name, address = parseaddr(chunk)
        if seed_data.EMAIL.fullmatch(address.strip().lower()) and " " not in address:
            add(address, (name.split() or [""])[0], "Typed")
        elif seed_data.EMAIL.findall(chunk):
            for address in seed_data.EMAIL.findall(chunk):
                add(address, "", "Typed")
        else:
            add(chunk, "", "Typed")

    for address in selected:
        add(str(address), "", "Selected")
    return list(found.values()), problems


def plan(entries: list[dict], readers_table, add_new: bool) -> list[dict]:
    """What happens to each address: the version it gets, or why it gets nothing."""
    steps = []
    for entry in entries:
        reader = readers_table.get_item(Key={"email": entry["email"]}, ConsistentRead=True).get("Item")
        first_name = entry["firstName"] or (reader or {}).get("firstName", "")
        step = {"email": entry["email"], "firstName": first_name, "tier": (reader or {}).get("tier", "")}
        if reader and reader.get("optedOut"):
            step.update(action="skip", reason="opted out of the newsletter: never sent to")
        elif reader and reader.get("tier") in TIERS and reader.get("newsletter"):
            step.update(action="send", version=reader["tier"])
        elif reader and reader.get("tier") in TIERS:
            step.update(action="skip", reason="the newsletter is turned off for this reader")
        elif add_new:
            step.update(action="add", version="subscriber",
                        reason="a guest, added as a subscriber" if reader else "added to the readers table as a subscriber")
        else:
            step.update(action="skip", reason=("a guest" if reader else "not in the readers table") +
                        ": tick \"Add new addresses as newsletter subscribers\" to send")
        steps.append(step)
    return steps


# -- The console ----------------------------------------------------------------------------------

class Console:
    """What the page asks for. The AWS clients and tables are passed in, so the tests can fake them."""

    def __init__(self, state: dict, outputs: dict, *, ses, mailmanager, dynamodb, sleep=time.sleep,
                 now=lambda: datetime.now(timezone.utc), issues_dir: pathlib.Path = newsletter.ISSUES_DIR,
                 cannot_send: str = "", expected_code=None, cannot_check: str = "", sender=None,
                 cannot_read_threading: str = ""):
        self.state, self.outputs = state, outputs
        # sender sends the emails, with one attempt at each. ses makes the reads, which keep
        # botocore's retries: a read can't send anything twice. Without sender, ses sends too.
        self.sender = sender or ses
        # Why this console can't send, such as a boto3 without SES v2 attachments, or "". The
        # setup and the previews still work.
        self.cannot_send = cannot_send
        # Why ses and mailmanager can't read message threading and the Reply action, from
        # setup_ses.sdk_problem, or "". An older botocore leaves out the fields it doesn't know.
        self.cannot_read_threading = cannot_read_threading
        # A function that returns the archive check code a reply should end with now, and why there
        # is none when it is None.
        self.expected_code, self.cannot_check = expected_code, cannot_check
        self.ses, self.mailmanager, self.dynamodb = ses, mailmanager, dynamodb
        self.sleep, self.now, self.issues_dir = sleep, now, issues_dir

    def table(self, output: str):
        return self.dynamodb.Table(self.outputs[output])

    # The configuration, one section at a time, so one failing call doesn't hide the rest.
    def config(self) -> list[dict]:
        sections = [("Account", self._account), ("Sending identity", self._identity),
                    ("Configuration set", self._configuration_set), ("Rule set", self._rule_set),
                    ("Ingress point", self._ingress_point), ("Stack", self._stack), ("Readers", self._readers)]
        result = []
        for title, read in sections:
            try:
                result.append({"title": title, "rows": read()})
            except Exception as error:  # noqa: BLE001 - shown in its section
                result.append({"title": title, "error": f"{type(error).__name__}: {error}"})
        return result

    def _account(self) -> list[list[str]]:
        account = self.ses.get_account()
        quota = account.get("SendQuota", {})
        sent, max_day = quota.get("SentLast24Hours", 0), quota.get("Max24HourSend", 0)
        # -1 is an account with no daily limit.
        used = (f"{sent:,.0f} sent in the last 24 hours, with no daily limit" if max_day < 0
                else f"{sent:,.0f} of {max_day:,.0f} sent in the last 24 hours")
        return [["Account and Region", f"{self.state.get('account', '')} in {self.state.get('region', '')}"],
                ["This console", f"can't send: {self.cannot_send}" if self.cannot_send else "can send"],
                ["Sending", "enabled" if account.get("SendingEnabled") else "paused"],
                ["Production access", "yes" if account.get("ProductionAccessEnabled")
                 else "no: the sandbox sends only to verified addresses"],
                ["Enforcement", account.get("EnforcementStatus", "")],
                ["Quota", f"{used}, up to {quota.get('MaxSendRate', 0):g} a second"]]

    def _identity(self) -> list[list[str]]:
        # The identity SES sends under: the first verified one of the From address, its domain and
        # each parent domain, as in setup_ses.py. One that exists but isn't verified is passed over.
        found = []
        for candidate in setup_ses.identity_candidates(self.state.get("fromAddress", "")):
            try:
                identity = self.ses.get_email_identity(EmailIdentity=candidate)
            except Exception as error:  # noqa: BLE001 - only "not found" moves on to the parent domain
                if setup_ses.error_code(error) != "NotFoundException":
                    raise
                continue
            found.append((candidate, identity))
            if identity.get("VerifiedForSendingStatus"):
                break
        if not found:
            raise LookupError("No SES identity covers the From address.")
        # With none verified, SES won't send, and the most specific one is shown as not verified.
        name, identity = found[-1] if found[-1][1].get("VerifiedForSendingStatus") else found[0]
        mail_from = identity.get("MailFromAttributes", {})
        return [["From", self.state.get("fromHeader", "")],
                ["Email address" if "@" in name else "Domain",
                 f"{name}: {'verified' if identity.get('VerifiedForSendingStatus') else 'not verified'}"],
                ["DKIM", identity.get("DkimAttributes", {}).get("Status", "")],
                ["MAIL FROM domain", f"{mail_from.get('MailFromDomain', '(none)')}: "
                                     f"{mail_from.get('MailFromDomainStatus', '')}"]]

    def _configuration_set(self) -> list[list[str]]:
        if self.cannot_read_threading:
            raise RuntimeError(self.cannot_read_threading)
        name = self.state.get("configurationSet", "")
        found = self.ses.get_configuration_set(ConfigurationSetName=name)
        threading = found.get("TrackingOptions", {}).get("MessageThreading", {})
        archive = found.get("ArchivingOptions", {}).get("ArchiveArn", "")
        return [["Name", name],
                ["Message threading", threading.get("Status", "not set")],
                ["Replies go to", threading.get("ReplyRuleSetArn", "").rsplit("/", 1)[-1]],
                ["Reply-To", f"{threading.get('ReplyToDisplayName', '')} "
                             f"<{threading.get('ReplyToLocalPartPrefix', '')}-<token>@ the MAIL FROM domain>"],
                ["Archive", archive.rsplit("/", 1)[-1] or "none"]]

    def _rule_set(self) -> list[list[str]]:
        if self.cannot_read_threading:
            raise RuntimeError(self.cannot_read_threading)
        rule_set = self.mailmanager.get_rule_set(RuleSetId=self.state.get("ruleSetId", ""))
        rows = [["Name", rule_set.get("RuleSetName", "")]]
        for rule in rule_set.get("Rules", []):
            actions = []
            for action in rule.get("Actions", []):
                kind = next(iter(action), "")
                engine = next(iter(action[kind].get("Engine", {})), "") if kind == "Reply" else ""
                actions.append(f"{kind} ({engine})" if engine else kind)
            rows.append([f"Rule {rule.get('Name', '')}",
                         ("conditions; " if rule.get("Conditions") else "no conditions; ") + ", ".join(actions)])
        return rows

    def _ingress_point(self) -> list[list[str]]:
        if not self.state.get("ingressPointId"):
            return [["Ingress point", "none: setup_ses.py ran with --scope outbound"]]
        point = self.mailmanager.get_ingress_point(IngressPointId=self.state["ingressPointId"])
        return [["Name", point.get("IngressPointName", "")], ["Status", point.get("Status", "")],
                ["Receiving domain", self.state.get("receivingDomain", "")], ["MX target", point.get("ARecord", "")]]

    def _stack(self) -> list[list[str]]:
        rows = [["Stack", self.state.get("stackName", "")],
                ["Runtime", self.outputs.get("RuntimeArn", "").rsplit("/", 1)[-1]],
                ["Model", self.outputs.get("ModelId", "")]]
        if self.outputs.get("GuardrailId"):
            rows.append(["Guardrail", f"{self.outputs['GuardrailId']}, version {self.outputs.get('GuardrailVersion', '')}"])
        if self.outputs.get("HarnessArn"):
            rows.append(["Harness", self.outputs["HarnessArn"].rsplit("/", 1)[-1]])
        return rows

    def _readers(self) -> list[list[str]]:
        readers = send_newsletter.scan_all(self.table("ReadersTableName"))
        count = lambda tier: sum(1 for reader in readers if reader.get("tier") == tier)  # noqa: E731
        return [["Members", str(count("member"))], ["Subscribers", str(count("subscriber"))],
                ["Guests", str(count("guest"))],
                ["Opted out", str(sum(1 for reader in readers if reader.get("optedOut")))],
                ["Get the newsletter", str(len(send_newsletter.recipients(readers)))]]

    def readers(self) -> list[dict]:
        """Everyone in the readers table, from seed_data.py's CSV files or joining by email."""
        readers = send_newsletter.scan_all(self.table("ReadersTableName"))
        return sorted(({"email": reader["email"], "firstName": reader.get("firstName", ""),
                        "tier": reader.get("tier", ""), "newsletter": bool(reader.get("newsletter")),
                        "optedOut": bool(reader.get("optedOut")), "source": reader.get("source", "")}
                       for reader in readers), key=lambda reader: reader["email"])

    # Issues
    def issues(self) -> dict:
        """The issues that load, and why each other folder doesn't, so one bad folder hides none of
        the others."""
        found, problems = [], []
        for name in self._folders():
            try:
                issue = self._load(name)
            except ConsoleError as error:
                problems.append(str(error))
                continue
            found.append({"id": name, "title": issue.get("title", ""), "city": issue.get("city", ""),
                          "issue": issue.get("issue", "")})
        return {"issues": found, "problems": problems}

    def _folders(self) -> list[str]:
        """Each folder with an issue.json, and each the console can't look into, which issues()
        then names with the error."""
        names = []
        for path in self.issues_dir.iterdir():
            # stat(), as is_file() raises PermissionError for a folder without permissions in Python
            # 3.9 to 3.13, and from 3.14 returns False, so that the folder wouldn't be named.
            try:
                (path / "issue.json").stat()
            except (FileNotFoundError, NotADirectoryError):
                continue
            except OSError:
                pass
            names.append(path.name)
        return sorted(names)

    def _load(self, name: str) -> dict:
        try:
            return newsletter.load_issue(name, self.issues_dir)
        except Exception as error:  # noqa: BLE001 - shown with the folder's name
            # load_issue's messages name a file but not its folder, and every issue has a section-1.jpg.
            raise ConsoleError(f"newsletter/{name} doesn't load: {type(error).__name__}: {error}") from None

    def _issue(self, issue_id: str) -> dict:
        # Only a folder the listing names, so a request can't name another path.
        if issue_id not in self._folders():
            raise ConsoleError(f"No issue {issue_id!r} under newsletter/.")
        return self._load(issue_id)

    def _tours(self) -> list[dict]:
        return send_newsletter.newsletter_tours(send_newsletter.scan_all(self.table("ToursTableName")))

    def preview(self, issue_id: str, tier: str) -> str:
        if tier not in TIERS:
            raise ConsoleError(f"No {tier!r} version: choose member or subscriber.")
        def inline(image: dict) -> str:
            return f"data:{image['contentType']};base64,{base64.b64encode(image['path'].read_bytes()).decode('ascii')}"
        return newsletter.render(self._issue(issue_id), "Ann", self._tours(), image_src=inline, tier=tier,
                                 perks=newsletter.member_perks())["html"]

    # Recipients and sending
    def check(self, body: dict) -> dict:
        selected = body.get("selected") or []
        if not isinstance(selected, list):
            raise ConsoleError("selected must be a list of addresses.")
        entries, problems = parse_recipients(str(body.get("csv", "")), str(body.get("typed", "")), selected)
        steps = plan(entries, self.table("ReadersTableName"), bool(body.get("addNew")))
        return {"steps": steps, "problems": problems, "sending": sum(step["action"] != "skip" for step in steps)}

    def send(self, body: dict) -> dict:
        if self.cannot_send:
            raise ConsoleError(f"This console can't send: {self.cannot_send}")
        issue_id = str(body.get("issue", ""))
        issue = self._issue(issue_id)
        checked = self.check(body)
        if checked["problems"]:
            raise ConsoleError("Fix the addresses first: " + " ".join(checked["problems"]))
        sending = [step for step in checked["steps"] if step["action"] != "skip"]
        if not sending:
            raise ConsoleError("Nobody to send to.")
        if len(sending) != body.get("expected"):
            raise ConsoleError("The recipients changed since you checked them. Check them again.")
        if len(sending) > MAX_RECIPIENTS:
            raise ConsoleError(f"At most {MAX_RECIPIENTS} readers at a time. scripts/send_newsletter.py sends to all of them.")
        if not self.state.get("fromHeader") or not self.state.get("configurationSet"):
            raise ConsoleError("No From address or configuration set recorded. Run scripts/setup_ses.py first.")
        quota = self.ses.get_account().get("SendQuota", {})
        max_day = quota.get("Max24HourSend", 0)
        # "A value of -1 signifies an unlimited quota." (SendQuota, SES API v2 reference)
        left = max(max_day - quota.get("SentLast24Hours", 0), 0)
        if max_day >= 0 and len(sending) > left:
            raise ConsoleError(f"Only {left:g} emails are left in the 24-hour quota.")
        gap = 1 / quota["MaxSendRate"] if quota.get("MaxSendRate") else 1.0

        # Before the first email, so the agent can quote the issue to the first reply.
        published = send_newsletter.publish_to_agent(self.table("IssuesTableName"), issue_id, issue)
        readers, tours, perks = self.table("ReadersTableName"), self._tours(), newsletter.member_perks()
        results = []
        for index, step in enumerate(sending):
            result = {"email": step["email"], "version": step["version"]}
            try:
                if step["action"] == "add":
                    seed_data.save_reader(readers, {"email": step["email"], "tier": "subscriber",
                                                    "firstName": step["firstName"]}, self.now())
                email = newsletter.render(issue, step["firstName"] or "there", tours, tier=step["version"], perks=perks)
                if len(email["html"].encode("utf-8")) > newsletter.MAX_HTML_BYTES:
                    raise ConsoleError("The HTML is over 100 KB, and Gmail would cut it short. Shorten the issue.")
                request = send_newsletter.email_request(email, step["email"], self.state["fromHeader"],
                                                        self.state["configurationSet"])
                result["messageId"] = send_newsletter.send_email(self.sender, request, sleep=self.sleep)
            except Exception as error:  # noqa: BLE001 - reported for this reader; the others still go
                result["error"] = f"{type(error).__name__}: {error}"
                # No answer after the request may have reached SES, so the page says the email may have gone.
                if send_newsletter.may_have_been_sent(error):
                    result["notConfirmed"] = True
            results.append(result)
            if index < len(sending) - 1:
                self.sleep(gap)
        return {"issue": issue_id, "published": published, "results": results}

    # The archive check
    def check_reply(self, body: dict) -> dict:
        """The code a reply should end with now and, for a pasted answer, the code it has and what that means."""
        if self.expected_code is None:
            raise ConsoleError(f"This console can't work out the archive check code: {self.cannot_check}")
        try:
            expected = self.expected_code()
        except Exception as error:  # noqa: BLE001 - shown on the page
            raise ConsoleError(f"Couldn't work out the expected code: {type(error).__name__}: {error}") from None
        reply = str(body.get("reply", ""))
        if not reply.strip():
            return {"expected": expected, "found": "", "state": "", "meaning": "", "note": ""}
        found = archive_check.read_code(reply)
        state = archive_check.state(expected, found, replied=True)
        codes = {code.lower() for code in archive_check.CODE_LINE.findall(reply)}
        note = (f"The text has {len(codes)} different archive check lines, perhaps from quoted earlier answers. "
                "This compared the first. Paste only the latest answer to be sure.") if len(codes) > 1 else ""
        return {"expected": expected, "found": found, "state": state, "meaning": REPLY_MEANINGS[state], "note": note}


# -- The web server -------------------------------------------------------------------------------

def make_handler(console: Console, port: int, token: str):
    origins = {f"http://{HOST}:{port}", f"http://localhost:{port}"}
    hosts = {f"{HOST}:{port}", f"localhost:{port}"}

    class Handler(BaseHTTPRequestHandler):
        server_version = "CityToursConsole"
        timeout = CLIENT_TIMEOUT_SECONDS

        def _reply(self, status: int, body: bytes, content_type: str, policy: str = PAGE_POLICY) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", policy)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, value, policy: str = PAGE_POLICY) -> None:
            self._reply(status, json.dumps(value).encode("utf-8"), "application/json", policy)

        def _failed(self, error: Exception, policy: str = PAGE_POLICY) -> None:
            # An AWS, file or other error: the page gets its type and message, and the terminal
            # the traceback.
            traceback.print_exc()
            self._json(500, {"error": f"{type(error).__name__}: {error}"}, policy)

        def _allowed(self, path: str) -> bool:
            """Whether to answer the request. A refused one is answered with the reason."""
            # A name other than this host and port is a DNS rebinding attempt, or a mistake.
            if self.headers.get("Host") not in hosts:
                self._json(421, {"error": "Use the address the console printed."})
                return False
            # Browsers send Sec-Fetch-Site: "none" for an address you open yourself, "same-origin"
            # from this page, and "same-site" or "cross-site" from any other page, including one
            # on another port of this computer (W3C Fetch Metadata Request Headers). Unverified: that
            # Safari sends it. Other programs needn't send it, so for /api/ the token below is what
            # stops them.
            if self.headers.get("Sec-Fetch-Site", "none") not in ("none", "same-origin"):
                self._json(403, {"error": "Only the console's own page can do that."})
                return False
            # Every program and user on this computer can reach 127.0.0.1, so the readers and
            # sending need this run's token, which only the address the console printed has.
            sent = self.headers.get(AUTH_HEADER, "").encode("utf-8")
            if path.startswith("/api/") and not hmac.compare_digest(sent, token.encode("utf-8")):
                self._json(403, {"error": "Open the address the console printed, which ends with #token= and the "
                                          "token of this run. Each run of the console makes a new one."})
                return False
            return True

        def do_GET(self) -> None:  # noqa: N802 - the http.server interface
            url = urlsplit(self.path)
            if not self._allowed(url.path):
                return
            query = {key: values[0] for key, values in parse_qs(url.query).items()}
            # The preview's errors show in its frame, which the page's policy would refuse.
            policy = PREVIEW_POLICY if url.path == "/preview" else PAGE_POLICY
            try:
                if url.path in STATIC:
                    name, content_type = STATIC[url.path]
                    self._reply(200, (PAGE_DIR / name).read_bytes(), content_type)
                elif url.path == "/preview":
                    html = console.preview(query.get("issue", ""), query.get("tier", "subscriber"))
                    self._reply(200, html.encode("utf-8"), "text/html; charset=utf-8", PREVIEW_POLICY)
                elif url.path == "/api/config":
                    self._json(200, {"sections": console.config()})
                elif url.path == "/api/issues":
                    self._json(200, console.issues())
                elif url.path == "/api/readers":
                    self._json(200, {"readers": console.readers()})
                else:
                    self._json(404, {"error": "Not found."})
            except ConsoleError as error:
                self._json(400, {"error": str(error)}, policy)
            except socket.timeout:
                # The client didn't take the answer in time. http.server logs "Request timed out"
                # and closes the connection. A 500 would wait on it as long again.
                raise
            except Exception as error:  # noqa: BLE001 - shown on the page
                self._failed(error, policy)

        def _body_length(self) -> int | None:
            """The length of the request's body, or None when the request was answered with why
            it can't be read. Checked before anything is read."""
            value = self.headers.get("Content-Length")
            if value is None:
                # Not read as 0: the page always sends a length, and a body sent in chunks would
                # go unread.
                self._json(411, {"error": "Send the length of the body in Content-Length."})
                return None
            # "Content-Length = 1*DIGIT" (RFC 9110, section 8.6). int() would also
            # take -1, which reads to the end of the connection, +1 and 1_000. isdigit() alone would
            # take "³", which int() refuses.
            value = value.strip()
            if not (value.isascii() and value.isdigit()):
                self._json(400, {"error": "Content-Length must be the body's length in bytes."})
                return None
            # Compared by length first, as int() refuses more than 4,300 digits.
            digits = value.lstrip("0") or "0"
            if len(digits) > len(str(MAX_BODY_BYTES)) or int(digits) > MAX_BODY_BYTES:
                self._json(413, {"error": "That is more than 1 MB."})
                return None
            return int(digits)

        def do_POST(self) -> None:  # noqa: N802
            path = urlsplit(self.path).path
            if not self._allowed(path):
                return
            if path not in POST_ROUTES:
                self._json(404, {"error": "Not found."})
                return
            # Only the console's own page: a page on another site sends its own Origin, and can't
            # send JSON here without a preflight, which this server never answers.
            if self.headers.get("Origin") not in origins:
                self._json(403, {"error": "Only the console's own page can do that."})
                return
            if not str(self.headers.get("Content-Type", "")).startswith("application/json"):
                self._json(415, {"error": "Send JSON."})
                return
            length = self._body_length()
            if length is None:
                return
            try:
                data = self.rfile.read(length)
            # socket.timeout is TimeoutError from Python 3.10. In 3.9 it is a class of its own, which
            # `except TimeoutError` doesn't catch.
            except socket.timeout:
                self._json(408, {"error": f"The body didn't arrive within {CLIENT_TIMEOUT_SECONDS} seconds."})
                return
            try:
                body = json.loads(data or b"{}")
                if not isinstance(body, dict):
                    raise ConsoleError("Send a JSON object.")
                self._json(200, getattr(console, POST_ROUTES[path])(body))
            except (ConsoleError, ValueError) as error:
                self._json(400, {"error": str(error)})
            except socket.timeout:  # the client didn't take the answer in time, as in do_GET
                raise
            except Exception as error:  # noqa: BLE001 - shown on the page
                self._failed(error)

        def log_message(self, format, *args) -> None:  # noqa: A002 - the http.server interface
            # The method, path and status only: request bodies hold addresses. A request line that
            # doesn't parse, or doesn't arrive in time, leaves the method and path unset, and
            # http.server then logs its own message, such as "Request timed out".
            path = urlsplit(getattr(self, "path", "")).path
            detail = args[1] if len(args) > 1 else format % args
            line = f"{getattr(self, 'command', None) or '-'} {path or '-'} {detail}"
            sys.stderr.write(line.translate(LOG_ESCAPES) + "\n")

    return Handler


def expected_archive_code(outputs: dict, session):
    """A function that works out the code a reply should end with now, as run_archive_check.py --expected
    does: from this checkout's instructions and tool descriptions, and the tours, issues and knowledge
    files in the stack's tables."""
    _, agent_main, tours = run_archive_check.load_agent(outputs)

    def expected() -> str:
        store = tours.DynamoStore(resource=session.resource("dynamodb"), client=session.client("dynamodb"))
        return agent_main.archive_code(store.list_tours(), store.list_issues(), store.list_knowledge())

    return expected


def open_in_browser(url: str) -> str:
    """Open url in the default browser, and return why it didn't, or "" when it did."""
    # The address holds the token, and ps shows every user's command lines on macOS, and on Linux
    # by default. webbrowser puts the address on one for xdg-open, for BROWSER and, from Python
    # 3.15, for macOS's /usr/bin/open (webbrowser.py of Python 3.12 and 3.15).
    # osascript reads it on its standard input instead.
    if sys.platform != "darwin":
        return "The console opens it itself only on macOS, where it can keep the token off the browser's command line."
    try:
        # Suppressed for the scanners: a fixed path in a list, with no shell. The address goes on
        # standard input.
        done = subprocess.run(["/usr/bin/osascript"], input=f'open location "{url}"', text=True, capture_output=True)  # nosec B603
    except OSError as error:
        return f"osascript didn't run: {error.strerror}."
    return "" if done.returncode == 0 else f"osascript couldn't open it: {done.stderr.strip()}"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=8790, help="The port on 127.0.0.1. Default 8790.")
    parser.add_argument("--no-browser", action="store_true",
                        help="Only print the address. Without it, on macOS, the console also opens it in your "
                             "default browser.")
    args = parser.parse_args()

    state = setup_ses.load_state()
    if not state.get("region"):
        raise SystemExit("No .ses-setup.json with a Region. Run scripts/setup_ses.py first.")
    import boto3

    session = boto3.Session(region_name=state["region"])
    outputs = setup_ses.stack_outputs(session.client("cloudformation"), state.get("stackName", "CityTours"))
    ses = session.client("sesv2")
    cannot_send = ("" if "Attachments" in ses.meta.service_model.shape_for("Message").members else
                   f"boto3 {boto3.__version__} has no SES v2 attachments. Upgrade boto3.")
    try:
        expected_code, cannot_check = expected_archive_code(outputs, session), ""
    except KeyError as error:
        expected_code, cannot_check = None, f"the stack has no output {error}. Run npx cdk deploy."
    except ImportError as error:
        expected_code, cannot_check = None, f"the agent's code under agent/ didn't load: {error}"
    mailmanager = session.client("mailmanager")
    cannot_read_threading = setup_ses.sdk_problem(ses, mailmanager)
    console = Console(state, outputs, ses=ses, sender=send_newsletter.ses_client(session), mailmanager=mailmanager,
                      dynamodb=session.resource("dynamodb"), cannot_send=cannot_send, expected_code=expected_code,
                      cannot_check=cannot_check, cannot_read_threading=cannot_read_threading)
    if cannot_send:
        print(f"Note: {cannot_send} The page shows the setup and the previews, and won't send.")
    if cannot_check:
        print(f"Note: the page can't check archive check codes: {cannot_check}")
    if cannot_read_threading:
        print(f"Note: the page can't show the configuration set or the rule set: {cannot_read_threading}")

    token = secrets.token_urlsafe(32)
    try:
        server = HTTPServer((HOST, args.port), make_handler(console, args.port, token))
    except OSError as error:
        raise SystemExit(f"Can't listen on {HOST}:{args.port}: {error.strerror}. Choose another with --port.") from None
    # A browser doesn't send the part after #, so the token is in no request's path, and the log,
    # which has only the method, path and status, never has it. The page reads it there and sends
    # it in a header.
    url = f"http://{HOST}:{args.port}/#token={token}"
    print(f"City Tours console: {url}  (Ctrl+C to stop)")
    not_opened = "" if args.no_browser else open_in_browser(url)
    if not_opened:
        print(f"Paste that address into your browser's address bar. {not_opened}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print()
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
