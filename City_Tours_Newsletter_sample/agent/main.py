# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""The AnyCompany City Tours agent, served on Amazon Bedrock AgentCore Runtime.

The Reply action of the rule set calls this runtime directly with each email, as an SES
event. inbound.handle decides who is writing, from the readers table, and builds one
request for answer(), the model loop:

    request   {"reader": {"id": "rd-...", "firstName": "Ann", "tier": "member"},
               "message": {"id": "<message id>", "subject": "...", "text": "the new text"},
               "history": [{"role": "reader" | "agent", "text": "..."}],
               "now": "2026-11-20T14:15:00+00:00"}
    result    {"reply": "...", "request": "question", "tier": "member", "bookingIds": ["BK-..."],
               "consulted": ["get_tour_details:market-food-walk-boston", "notes:market-food-walk-boston"]}

inbound.handle turns the result into the Reply action's response. Tours run in more than one
city, so "now" must carry a UTC offset, and the model is told the local time in each city.
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
import sys
import time
import traceback
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from zoneinfo import ZoneInfo

HERE = pathlib.Path(__file__).parent
sys.path.insert(0, str(HERE))

import archive_check  # noqa: E402  (packaged beside this file)
import inbound  # noqa: E402
import tours  # noqa: E402
from throttling import error_code, retry_if_throttled  # noqa: E402

# The runtime serves the agent on this port and reads these two paths.
PORT = 8080
# AgentCore Runtime needs the agent on every interface, 0.0.0.0 ("HTTP protocol contract"), and the
# stack sets AGENT_HOST to that. Run anywhere else, it takes requests only from this computer.
HOST = os.environ.get("AGENT_HOST", "127.0.0.1")
INVOCATIONS_PATH = "/invocations"
PING_PATH = "/ping"
# The session header for the HTTP protocol ("Use isolated sessions for agents", AgentCore
# Developer Guide). Unverified: that the runtime passes it to the container.
SESSION_HEADER = "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id"

FOUNDATION_MODEL_ID = "anthropic.claude-haiku-5-5"

# Model calls per email. Each tool round is one call, so this bounds the time and cost of
# one answer. The Reply action waits for the whole answer.
MAX_MODEL_CALLS = 8
# A model call with no response after this long is cut off (the client's read timeout), and no call
# starts with less time than this left before the deadline. Converse isn't streamed, so the read
# timeout bounds the wait for the model's response. The client makes one attempt, so botocore
# doesn't retry. A call refused as throttled, or that failed in a way _retry_model_error accepts, is
# made once more, after a second, only if this long is still left (agent/throttling.py). Before the
# read timeout starts, the 5-second connect timeout applies to each address DNS returns in turn,
# again to the TLS handshake and to each write of the request (urllib3 2.8.0, util/connection.py and
# connectionpool.py), so a call can end after the deadline. Not handled: the
# guardrail's check of the reply, the handover email and the stored turn come after the model loop,
# bounded only by their clients' timeouts.
MODEL_CALL_SECONDS = 15
# Besides a throttle, the Converse errors after which a call is made once more, which botocore's
# standard retry mode retries too: InternalServerException (HTTP 500), ServiceUnavailableException
# (503) and ModelNotReadyException (429) (the bedrock-runtime model and botocore/retries/standard.py
# in botocore 1.44.12). _retry_model_error adds botocore's ConnectionError.
MODEL_ERRORS_TO_RETRY = frozenset({"InternalServerException", "ServiceUnavailableException", "ModelNotReadyException"})
MAX_HISTORY_ENTRIES = 12
MAX_TEXT_CHARS = 4000

REQUEST_TYPES = ("question", "booking", "cancellation", "private_quote", "join", "newsletter", "unsubscribe", "other")

# The address anyone can email to ask for an issue: an address at the receiving subdomain of the
# ingress point. The agent gives it to a reader who asks for an issue to go to someone else.
REQUEST_ADDRESS = os.environ.get("REQUEST_ADDRESS", "")

REPLY_TOOL_NAME = "send_reply"
REPLY_TOOL = {"toolSpec": {
    "name": REPLY_TOOL_NAME,
    "description": "Sends the reply email to the reader. Call it exactly once, after any other tools.",
    "inputSchema": {"json": {
        "type": "object",
        "properties": {
            "reply": {"type": "string", "description": "The complete plain-text body of the reply email."},
            "request": {"type": "string", "enum": list(REQUEST_TYPES),
                        "description": "What the reader's email asks for."},
        },
        "required": ["reply", "request"],
    }},
}}

# Kept out of system_prompt.md so that editing the prompt cannot break the response.
RESPONSE_INSTRUCTIONS = f"""Finish every email by calling {REPLY_TOOL_NAME} once, with the whole email body in reply. Set request to:
- question: questions about tours that your sources answer, with nothing booked or cancelled.
- booking: the reader asked to book, whether or not the booking was made.
- cancellation: the reader asked to cancel a booking.
- private_quote: the reader wants the Private Driver Day Trip or another custom trip, which a person quotes.
- join: the reader asked to join the club, whether or not they have joined yet.
- newsletter: the reader asked for a newsletter issue, to subscribe to the newsletter, or for an issue to go to someone else.
- unsubscribe: the reader wants no more newsletters.
- other: anything else, including a question your sources don't answer."""

FALLBACK_REPLY = (
    "Thank you for your email. We could not answer it automatically, so a member of the "
    "team will reply to you soon."
)


class BadRequest(ValueError):
    """The request is not one inbound.handle builds."""


def _model_id() -> str:
    override = os.environ.get("CONVERSE_MODEL_ID")
    if override:
        return override
    region = os.environ.get("AWS_REGION", "")
    prefix = "eu" if region.startswith("eu-") else "apac" if region.startswith("ap-") else "us"
    return f"{prefix}.{FOUNDATION_MODEL_ID}"


def _cities(catalog: list[dict]) -> dict[str, str]:
    """Each city in the catalog and its time zone."""
    return {tour["city"]: tour["timeZone"] for tour in sorted(catalog, key=lambda tour: tour["city"])}


# "Re:", "Fwd:" and the like, in the languages mail apps commonly use, once or several times.
REPLY_PREFIXES = re.compile(r"^\s*(?:(?:re|fw|fwd|aw|wg|sv|tr|rv|antw)\s*(?:\[\d+\])?\s*:\s*)+", re.IGNORECASE)


def issue_for_subject(issues: list[dict], subject: str) -> dict | None:
    """The newsletter issue whose title the subject carries, as in "Re: Boston by Feet, ...".

    The reader can change the subject, so it only chooses which of the company's own issues
    the model reads. It never decides who the reader is or what the agent may do.
    """
    title = REPLY_PREFIXES.sub("", subject or "").strip().casefold()
    return next((issue for issue in issues if str(issue.get("title", "")).strip().casefold() == title), None)


PROMPT_FILE = HERE / "system_prompt.md"
HTML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)


def prompt_text() -> str:
    """system_prompt.md without its HTML comments, which are notes for developers."""
    return HTML_COMMENT.sub("", PROMPT_FILE.read_text(encoding="utf-8")).strip()


def archive_code(catalog: list[dict], issues: list[dict], knowledge: list[dict]) -> str:
    """The archive check code of what this agent sends the model, for the tours, issues and notes given.

    scripts/run_archive_check.py calls it with the same tables to work out the expected code.
    """
    return archive_check.code(archive_check.entries(
        prompt_text(), RESPONSE_INSTRUCTIONS, tours.TOOL_SPECS + [REPLY_TOOL], catalog, issues, knowledge))


def issue_request_line(address: str) -> str:
    """The sentence that gives the model the issue request address, which system_prompt.md names."""
    return f"The issue request address is {address}." if address else "There is no issue request address."


def _system_prompt(first_name: str, now: datetime, cities: dict[str, str], issue: dict | None = None,
                   check_code: str = "", tier: str = "guest") -> str:
    prompt = prompt_text()
    local_times = "; ".join(
        f"{now.astimezone(ZoneInfo(zone)).strftime('%A %Y-%m-%d, %H:%M')} in {city} ({zone})"
        for city, zone in cities.items()
    )
    newsletter = ""
    if issue:
        newsletter = (
            f"\n\nThe reader is replying to our newsletter issue {issue['issue']} for {issue['city']}, "
            f"\"{issue['title']}\" (issueId {issue['issueId']}). Its text follows, between the lines.\n"
            f"---\n{tours.issue_text(issue)}\n---"
        )
    check = f"\n\n{archive_check.CODE_LABEL}{check_code}" if check_code else ""
    return (
        f"{prompt}\n\nNow it is {local_times}. The reader's first name is "
        f"{first_name or 'not known'}, and their tier is {tier}. {issue_request_line(REQUEST_ADDRESS)} "
        f"The contact address is {inbound.CONTACT_EMAIL}.{newsletter}\n\n{RESPONSE_INSTRUCTIONS}{check}"
    )


def _clip(value, limit: int = MAX_TEXT_CHARS) -> str:
    return value[:limit] if isinstance(value, str) else ""


def read_request(payload) -> dict:
    """The fields of a request from inbound.handle, checked."""
    if not isinstance(payload, dict) or "Records" in payload:
        raise BadRequest("answer() takes the request inbound.handle builds, not the SES event.")
    reader = payload.get("reader") or {}
    message = payload.get("message") or {}
    if not isinstance(reader.get("id"), str) or not reader["id"]:
        raise BadRequest("reader.id is required.")
    if reader.get("tier") not in tours.TIERS:
        raise BadRequest(f"reader.tier must be one of {', '.join(tours.TIERS)}.")
    if not isinstance(message.get("id"), str) or not message["id"]:
        raise BadRequest("message.id is required.")
    try:
        now = datetime.fromisoformat(payload.get("now", ""))
    except (TypeError, ValueError) as error:
        raise BadRequest("now must be an ISO 8601 date and time.") from error
    if now.tzinfo is None:
        raise BadRequest("now must include a UTC offset.")

    history = [
        {"role": entry.get("role"), "text": _clip(entry.get("text"))}
        for entry in (payload.get("history") or [])[-MAX_HISTORY_ENTRIES:]
        if isinstance(entry, dict) and entry.get("role") in ("reader", "agent")
    ]
    return {
        "reader_id": reader["id"],
        "first_name": _clip(reader.get("firstName"), 64),
        "tier": reader["tier"],
        "message_id": message["id"],
        "subject": _clip(message.get("subject"), 250),
        "text": _clip(message.get("text")),
        "history": history,
        "now": now,
    }


def _user_message(request: dict) -> str:
    """The new email, after a transcript of the earlier turns.

    The transcript goes in the user message rather than as earlier model turns, because the
    reader wrote half of it and it is no more trusted than the new email.
    """
    lines = []
    if request["history"]:
        lines.append("Earlier emails in this conversation, oldest first:")
        for entry in request["history"]:
            speaker = "Reader" if entry["role"] == "reader" else "City Tours"
            lines.append(f"--- {speaker}:\n{entry['text']}")
        lines.append("")
    lines.append(f"New email from the reader. Subject: {request['subject']}\n\n{request['text']}")
    return "\n".join(lines)


def _retry_model_error(error: BaseException) -> bool:
    """True for a Converse error MODEL_ERRORS_TO_RETRY names, or for a botocore ConnectionError."""
    if error_code(error) in MODEL_ERRORS_TO_RETRY:
        return True
    try:
        from botocore.exceptions import ConnectionError as NotConnected
    except ImportError:  # the offline tests also run without botocore
        return False
    # In botocore 1.44.12 a ConnectionError is an EndpointConnectionError, ConnectTimeoutError or
    # ProxyConnectionError, raised before the request leaves, or an SSLError, raised for a TLS error
    # at any point, also while the response is read (botocore/exceptions.py; urllib3 2.8.0,
    # connectionpool.py and response.py). Converse changes nothing, as the tools
    # run in answer() after its response, so a second call repeats no action. A call that raised an
    # HTTPClientError, such as ReadTimeoutError or ConnectionClosedError, isn't made again.
    return isinstance(error, NotConnected)


def answer(payload, bedrock=None, store=None, membership=None, send_issue=None, subscription=None,
           unsubscription=None, sender_authenticated: bool = False, deadline: float | None = None,
           clock=time.monotonic) -> dict:
    """One reply: the model calls tools until it calls send_reply, or the budget runs out.

    membership, send_issue, subscription and unsubscription are inbound.py's callbacks for this
    reader: join the club, get an issue, subscribe, unsubscribe. sender_authenticated is True when
    the email's From domain passed DMARC: without it, the tools that act for the reader refuse
    (tours.ACTING_TOOLS). deadline, on clock's scale, is when the answer has to be ready.
    """
    request = read_request(payload)
    if bedrock is None:
        import boto3
        from botocore.config import Config

        # total_max_attempts counts the first request; max_attempts counts only retries
        # (botocore/config.py).
        bedrock = boto3.client("bedrock-runtime", config=Config(
            read_timeout=MODEL_CALL_SECONDS, connect_timeout=5, retries={"total_max_attempts": 1}))
    tools = tours.TourTools(store or tours.DynamoStore(), request["reader_id"], request["message_id"], request["now"],
                            tier=request["tier"], membership=membership, issue_sender=send_issue,
                            subscription=subscription, unsubscription=unsubscription,
                            sender_authenticated=sender_authenticated)

    catalog, issues = tools.store.list_tours(), tools.store.list_issues()
    cities = _cities(catalog)
    issue = issue_for_subject(issues, request["subject"])
    if issue:
        tools.consulted.append(f"newsletter:{issue['issueId']} (from the subject)")
    # From the same tours, issues and notes the tools read, for this reply.
    check_code = archive_code(catalog, issues, tools.store.list_knowledge())
    system = [{"text": _system_prompt(request["first_name"], request["now"], cities, issue, check_code,
                                      request["tier"])}]
    messages = [{"role": "user", "content": [{"text": _user_message(request)}]}]
    tool_config = {"tools": tours.TOOL_SPECS + [REPLY_TOOL], "toolChoice": {"auto": {}}}

    for _ in range(MAX_MODEL_CALLS):
        if deadline is not None and deadline - clock() < MODEL_CALL_SECONDS:
            # Not enough time for another model call: the reader gets the fallback reply now,
            # rather than a better one that could come after the deadline.
            tools.consulted.append("deadline")
            return _result(FALLBACK_REPLY, "other", tools)
        response = retry_if_throttled(
            lambda: bedrock.converse(modelId=_model_id(), system=system, messages=messages, toolConfig=tool_config),
            may_retry=lambda: deadline is None or deadline - clock() >= MODEL_CALL_SECONDS, also=_retry_model_error)
        content = response["output"]["message"]["content"]
        tool_uses = [block["toolUse"] for block in content if "toolUse" in block]

        if not tool_uses:
            # The model answered in text instead of calling send_reply. The text is the
            # reply, and "other" sends the email to a person.
            text = "".join(block.get("text", "") for block in content).strip()
            return _result(text or FALLBACK_REPLY, "other", tools)

        results = []
        final = None
        for tool_use in tool_uses:
            if tool_use.get("name") == REPLY_TOOL_NAME:
                final = tool_use
                continue
            output = tools.run(tool_use.get("name", ""), tool_use.get("input") or {})
            results.append({"toolResult": {"toolUseId": tool_use["toolUseId"], "content": [{"json": output}]}})

        if final is not None and not results:
            arguments = final.get("input") or {}
            reply = arguments.get("reply").strip() if isinstance(arguments.get("reply"), str) else ""
            request_type = arguments.get("request") if arguments.get("request") in REQUEST_TYPES else "other"
            return _result(reply or FALLBACK_REPLY, request_type if reply else "other", tools)
        if final is not None:
            # The reply was written in the same turn as other tool calls, before their
            # results existed, so it could claim a booking that failed. It is not sent.
            results.append({"toolResult": {
                "toolUseId": final["toolUseId"],
                "content": [{"json": {"error": "Not sent. Read the other tool results, then call send_reply again."}}],
                "status": "error",
            }})

        # The assistant turn goes back unchanged, reasoning blocks included, as Converse requires.
        messages.append({"role": "assistant", "content": content})
        messages.append({"role": "user", "content": results})

    return _result(FALLBACK_REPLY, "other", tools)


def _result(reply: str, request_type: str, tools: tours.TourTools) -> dict:
    # consulted lists what the answer was built from. inbound.answer_reader logs it, and hands the
    # email to a person when it shows an unsubscribe the tool refused (inbound.REFUSED_UNSUBSCRIBE).
    # The email does not carry it.
    return {"reply": reply, "request": request_type, "tier": tools.tier,
            "bookingIds": sorted(set(tools.booking_ids)), "consulted": tools.consulted}


class AgentHandler(BaseHTTPRequestHandler):
    """The two endpoints the AgentCore runtime contract requires."""

    def _send(self, status, payload):
        body = json.dumps(payload).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            # The runtime's health check sometimes closes the connection before the reply.
            # On an invocation it means the answer was lost, so that is logged.
            if self.path != PING_PATH:
                print(f"WARNING The caller closed the connection before the {status} response to {self.path}",
                      file=sys.stderr, flush=True)

    def log_message(self, format, *args):
        # The runtime checks /ping every two seconds in every session, so those lines would
        # bury the answers in the log.
        if getattr(self, "path", "") != PING_PATH:
            super().log_message(format, *args)

    def do_GET(self):
        if self.path == PING_PATH:
            self._send(200, {"status": "Healthy"})
        else:
            self._send(404, {"error": "Not found"})

    def do_POST(self):
        if self.path != INVOCATIONS_PATH:
            self._send(404, {"error": "Not found"})
            return
        length = int(self.headers.get("Content-Length") or 0)
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            self._send(400, {"error": "The request body is not JSON."})
            return
        if not isinstance(payload, dict) or "Records" not in payload:
            self._send(400, {"error": "This agent answers the Reply action's SES events."})
            return
        # A digest of the session ID, not the ID: enough to see whether the emails of one
        # conversation share a session.
        session = self.headers.get(SESSION_HEADER, "")
        print(f"INFO Invocation in session {hashlib.sha256(session.encode()).hexdigest()[:12] if session else 'none'}",
              flush=True)
        try:
            self._send(200, inbound.handle(payload, answer=answer))
        except (ValueError, TypeError) as error:
            self._send(400, {"error": str(error)})
        except Exception as error:  # noqa: BLE001 - report the failure to the caller
            # AgentCore does not pass a 500 body back to the caller, so the cause goes to
            # the runtime log as well.
            traceback.print_exc(file=sys.stderr)
            sys.stderr.flush()
            self._send(500, {"error": str(error)})


if __name__ == "__main__":
    HTTPServer((HOST, PORT), AgentHandler).serve_forever()
