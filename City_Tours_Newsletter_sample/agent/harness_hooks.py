# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Lifecycle hooks for the City Tours harness: the checks the runtime makes in code before its model.

The Reply action sends the harness the SES event as its one user message, and sets no user id, so
nothing tells a tool who wrote. These hooks make that binding in code:

- before_invocation reads the SES event. Automated mail is denied, so it gets no reply. The
  guardrail checks the email's subject and new text: a prompt attack is denied too, because the
  model would read it in the event whatever the tools allow. For a single From address whose
  domain passed DMARC, or any single From address with REQUIRE_SENDER_AUTH off, it records the
  sender and the message for the session, whether DMARC passed, and whether the guardrail stopped
  the email for another reason, so start_email returns the fixed reply.
- before_tool_call lets a City Tours tool run only when its email and messageId arguments are that
  recorded sender and message. With no verified sender, only unverified_reply runs. For an email
  the guardrail stopped, only start_email and unverified_reply run. The tools that act for a reader
  (tours.ACTING_TOOLS) run only when DMARC passed. An unsubscribe it refuses is recorded for the
  message, and finish_reply hands that email to a person.

A Lambda hook can only allow or deny. A denied invocation ends with hook_stopped (AgentCore harness
lifecycle hooks), so the turn ends without a Reply response. The Reply action treats that as a
permanent engine error: it sends no reply, and its ActionFailurePolicy applies ("Failure behavior"
in https://docs.aws.amazon.com/ses/latest/dg/eb-rules-actions.html#eb-rules-actions-reply).
"""

from __future__ import annotations

import json
import logging
import os
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Mapping

import inbound
import tours
from guardrail import PROMPT_ATTACK, Guardrail

logger = logging.getLogger()
logger.setLevel(logging.INFO)

EMAILS_TABLE = os.environ.get("HARNESS_EMAILS_TABLE", "")
RECORD_SECONDS = 2 * 24 * 3600
GATEWAY_TOOL = "agentcore_gateway"
# The one tool that runs without a verified sender: it returns the fixed reply and changes nothing.
UNVERIFIED_TOOL = "unverified_reply"
# The reason the model gets for any other tool when no sender was verified for the email.
NOT_VERIFIED = (f"The sender of this email could not be verified, so no tool can act for anyone. "
                f"Call {UNVERIFIED_TOOL} and send its reply.")
START_TOOL = "start_email"
# The reason the model gets for any other tool, for an email the guardrail stopped. start_email
# returns the fixed reply for it, as the runtime sends.
NOT_ANSWERED = ("This email isn't answered automatically, so no tool runs for it. Make the JSON object "
                "that start_email returned your final message, and call nothing else.")
# The gateway names a tool <target>___<tool> (AgentCore Gateway Lambda targets).
# Unverified: the name the harness gives a hook, which may also start with "<server>/".
TOOL_NAME_SEPARATOR = "___"


def tool_name(raw: str) -> str:
    """The City Tours tool name, without the harness server or the gateway target before it."""
    return raw.rsplit("/", 1)[-1].rsplit(TOOL_NAME_SEPARATOR, 1)[-1]


class Emails:
    """Per session, the verified sender and message; per message, its subject and new text, and whether
    the hook refused an unsubscribe for it."""

    def __init__(self, table=None):
        if table is None:
            import boto3

            table = boto3.resource("dynamodb").Table(EMAILS_TABLE)
        self.table = table

    def _put(self, key: str, fields: dict, now: datetime) -> None:
        self.table.put_item(Item={"id": key, **fields, "expiresAt": int(now.timestamp()) + RECORD_SECONDS})

    def _get(self, key: str) -> dict | None:
        return self.table.get_item(Key={"id": key}, ConsistentRead=True).get("Item")

    def put_session(self, session_id: str, fields: dict, now: datetime) -> None:
        self._put(f"session#{session_id}", fields, now)

    def get_session(self, session_id: str) -> dict | None:
        return self._get(f"session#{session_id}") if session_id else None

    def put_message(self, message_id: str, fields: dict, now: datetime) -> None:
        self._put(f"message#{message_id}", fields, now)

    def get_message(self, message_id: str) -> dict | None:
        return self._get(f"message#{message_id}") if message_id else None

    def put_refused_unsubscribe(self, message_id: str, now: datetime) -> None:
        """Records that the hook refused an unsubscribe for the message. It is an item of its own:
        before_invocation rewrites the message's record for each delivery of the email, and a repeat
        delivery could start before the first one's finish_reply."""
        self._put(f"refused-unsubscribe#{message_id}", {}, now)

    def refused_unsubscribe(self, message_id: str) -> bool:
        return bool(message_id) and self._get(f"refused-unsubscribe#{message_id}") is not None


def allow(reason: str = "") -> dict:
    return {"decision": "allow", **({"reason": reason} if reason else {})}


def deny(reason: str) -> dict:
    return {"decision": "deny", "reason": reason[:1024]}


def handler(event: Mapping[str, Any], _context=None) -> dict:
    return decide(event, Emails())


def decide(event: Mapping[str, Any], emails, now: datetime | None = None, guardrail=None) -> dict:
    now = now or datetime.now(timezone.utc)
    kind = event.get("event")
    session_id = str(event.get("sessionId") or "")
    context = event.get("context") or {}
    if kind == "before_invocation":
        return before_invocation(session_id, context, emails, now, guardrail or Guardrail())
    if kind == "before_tool_call":
        return before_tool_call(session_id, context, emails, now)
    return allow()


def ses_event(context: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """Records[0].ses from the last user message, or None when the hook can't read it whole."""
    if context.get("truncated"):
        return None
    users = [message for message in context.get("messages") or [] if message.get("role") == "user"]
    if not users:
        return None
    text = "".join(block.get("text", "") for block in users[-1].get("content") or [] if isinstance(block, dict))
    try:
        return inbound.read_event(json.loads(text))
    except (TypeError, ValueError):
        return None


def json_bytes(value: Any) -> int:
    """The size of value as compact JSON in UTF-8. The harness doesn't say how it measures its
    64 KiB, so this is close to it, not the same."""
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def log_context_size(session_id: str, context: Mapping[str, Any]) -> None:
    """Logs the hook context's size and the roles of its messages, never their text. The harness
    keeps the newest messages that fit in 64 KiB, and none when the newest alone doesn't
    (AgentCore lifecycle hooks)."""
    messages = context.get("messages") if isinstance(context.get("messages"), list) else []
    roles = Counter(str(message.get("role")) for message in messages if isinstance(message, Mapping))
    logger.info("Session %s: hook context %d bytes, messageCount %s, %d messages kept (%s)%s", session_id,
                json_bytes(context), context.get("messageCount"), len(messages),
                ", ".join(f"{role} {count}" for role, count in sorted(roles.items())) or "none",
                ", truncated" if context.get("truncated") else "")


def log_event_size(session_id: str, message_id: str, ses: Mapping[str, Any]) -> None:
    """Logs the size of each part of the SES event, never its text."""
    logger.info("Session %s: message %s: SES event %d bytes: %s", session_id, message_id, json_bytes(ses),
                ", ".join(f"{key} {json_bytes(value)}" for key, value in sorted(ses.items())))


def before_invocation(session_id: str, context: Mapping[str, Any], emails, now: datetime, guardrail) -> dict:
    log_context_size(session_id, context)
    ses = ses_event(context)
    if ses is None:
        # Over the hooks' 64 KiB, or not an SES event. The session's record is cleared, so every
        # tool except unverified_reply is refused, and the model is told to send its fixed reply,
        # even to a sender whose domain passed DMARC. The Reply action reuses one session for the
        # turns of each recipient's thread in a conversation, so without this an earlier email's sender and DMARC result would
        # apply. Not handled: none of the checks below runs. The model reads an event the guardrail
        # hasn't checked, a prompt attack isn't denied, and automated mail, such as an out-of-office
        # reply, isn't denied either, so it can get that reply.
        emails.put_session(session_id, {"messageId": "", "sender": "", "verified": False, "dmarcPass": False}, now)
        logger.info("Session %s: no complete SES event; tools will be refused", session_id)
        return allow("No SES event to check.")
    mail = ses.get("mail") or {}
    message = inbound.parse_message(ses.get("content", ""))
    message_id = inbound.message_identifier(mail, message)
    inbound.log_previous_replies(ses, message_id, prefix=f"Session {session_id}: ")
    log_event_size(session_id, message_id, ses)
    if inbound.is_automated(mail, message):
        logger.info("Session %s: automated message %s gets no reply", session_id, message_id)
        return deny("Automated mail gets no reply.")
    if inbound.replies_elsewhere(mail, message, inbound.sender_address(mail, message)):
        # The tools act for the From address, so only mail whose reply address is the reader's is answered.
        logger.info("Session %s: message %s gets no reply: its Reply-To names an address other than the From",
                    session_id, message_id)
        return deny("An email whose Reply-To names another address gets no reply.")

    subject, latest = inbound.subject_of(mail, message), inbound.latest_text(message)
    # The guardrail checks the subject and the new text. An error here fails the hook, and the
    # harness's hook failure mode is deny, so the email gets no reply and the Reply action fails.
    # Not handled: the harness model reads the whole SES event, so the rest reaches it unchecked:
    # headers other than the subject, the other parts of a multipart email, everything from the
    # first quote marker on (inbound.QUOTE_MARKERS, and in an HTML part also the first element that
    # holds a quote), the reader's own lines after it included, what html_text leaves out (style
    # sheets, scripts, comments, attributes such as alt text, markup past the first 100,000
    # characters), text past the first 250 characters of the subject or 4,000 of the new text, and
    # all of a body that latest_text can't read, such as one in a charset Python doesn't know or of
    # a type other than text/plain and text/html. Only the instructions tell the model to answer the
    # new text that start_email returns.
    checked = guardrail.check_input(f"{subject}\n\n{latest}")
    if checked.kind == PROMPT_ATTACK:
        logger.info("Session %s: message %s gets no reply: the guardrail found a prompt attack (%s)",
                    session_id, message_id, checked.summary())
        return deny("The guardrail found a prompt attack, so this email gets no reply.")

    sender = inbound.sender_address(mail, message)
    # verified: the sender is answered. dmarcPass: their domain passed DMARC, which the tools that act
    # for a reader need, whatever REQUIRE_SENDER_AUTH says. Both come from the event, not the model.
    verified = bool(sender) and inbound.sender_may_be_answered(ses)
    authenticated = bool(sender) and inbound.sender_is_authenticated(ses)
    stopped = {"blocked": checked.kind} if checked.blocked else {}
    emails.put_session(session_id, {"messageId": message_id, "sender": sender if verified else "",
                                    "verified": verified, "dmarcPass": authenticated, **stopped}, now)
    if verified:
        emails.put_message(message_id, {"sender": sender, "subject": subject, "latest": latest,
                                        "dmarcPass": authenticated, **stopped}, now)
    if checked.blocked:
        logger.info("Session %s: the guardrail stopped message %s (%s); it gets the fixed reply",
                    session_id, message_id, checked.summary())
    if authenticated:
        standing = "verified"
    elif verified:
        standing = "answered without a DMARC pass, so the tools that act for a reader will refuse"
    else:
        standing = "not verified"
    logger.info("Session %s: message %s, sender %s", session_id, message_id, standing)
    return allow()


def before_tool_call(session_id: str, context: Mapping[str, Any], emails, now: datetime) -> dict:
    if context.get("toolType") != GATEWAY_TOOL:
        return deny("Only the City Tours tools can run.")
    name = tool_name(str(context.get("toolName") or ""))
    if name == UNVERIFIED_TOOL:
        return allow()
    tool_input = context.get("toolInput")
    if not isinstance(tool_input, dict) or tool_input.get("truncated"):
        return deny("The tool input could not be checked.")

    session = emails.get_session(session_id)
    if not session or not session.get("verified"):
        return deny(NOT_VERIFIED)
    email = str(tool_input.get("email") or "").strip().lower()
    message_id = str(tool_input.get("messageId") or "").strip()
    if email != session["sender"] or message_id != session["messageId"]:
        return deny(f"The tools act only for this email's sender. Call {name} again with email "
                    f"{session['sender']} and messageId {session['messageId']}.")
    if session.get("blocked") and name != START_TOOL:
        return deny(NOT_ANSWERED)
    if name in tours.ACTING_TOOLS and not session.get("dmarcPass"):
        logger.info("Session %s: %s refused: the From domain didn't pass DMARC", session_id, name)
        if name == "unsubscribe":
            # Nothing opts out such a sender, so finish_reply reads this and hands the email to a
            # person, whatever its request label.
            # Not handled: a finish_reply called in the same model response may run before this is
            # written, and the write can fail. Then only the label hands the email over: unsubscribe,
            # or one a person gets anyway, such as private_quote. With another, such as newsletter,
            # it reaches nobody. The instructions tell the model to call finish_reply on its own.
            try:
                emails.put_refused_unsubscribe(session["messageId"], now)
            except Exception:  # noqa: BLE001 - the call is refused either way, with the reason the model needs
                logger.exception("Session %s: the refused unsubscribe wasn't recorded for finish_reply", session_id)
        return deny(tours.NOT_AUTHENTICATED)
    return allow()
