# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""What the engine does with each email the Reply action sends it.

The Reply action posts each email as an SES event, Records[0].ses, with mail (metadata and
headers), receipt (recipients and verdicts) and content (the raw MIME message). It takes back:

    {"disposition": "REPLY", "body": {"text": "..."}, "context": {"route": "automatic", ...}}
    {"disposition": "NO_REPLY"}

For each email, in this order:

1. Mail no person wrote, such as an out-of-office reply or a bounce, gets NO_REPLY. So does mail
   from the call centre or from the support address itself, so the engine and the call centre
   never answer each other.
2. Mail without exactly one From address, or whose From domain didn't pass DMARC, goes to a
   person and gets NO_REPLY. An automatic reply to a forged From address would go to someone
   who never wrote. SES invokes the engine only for mail that passes SPF or DKIM aligned with its
   From domain (Amazon SES Developer Guide, How Autonomous Replies works, read 2026-12-10). A
   DMARC PASS also needs a DMARC record, so this check refuses some senders SES would answer, as
   well as covering the local engine and the console.
3. An email delivered twice gets the response it got the first time.
4. An email whose Reply-To names an address other than its From address goes to a person and
   gets NO_REPLY. The engine can't choose where SES sends the answer: the From address, or, for a
   reply to an email SES sent, the Reply-To if that address received that email. SES also gives
   the engine no stored context for such an email (Amazon SES Developer Guide, How Autonomous
   Replies works and The reply engine contract, read 2026-12-10). The customer may want the
   answer at the other address.
5. A reply in a conversation that a person is handling goes to that person, with NO_REPLY. A
   reply is matched to its conversation by SES's X-SES-CONVERSATION-ID, then by its References.
6. With REQUIRE_DMARC false, an email whose domain didn't pass DMARC goes to a person with an
   acknowledgement: the tools act only for a sender whose domain passed (tools.py). Past
   ANSWERS_PER_SENDER_PER_DAY, an email goes to a person too. Past ANSWERS_PER_ACCOUNT_PER_DAY,
   it gets NO_REPLY (limits.py).
7. Code finds the order the email is about: an order number in it that belongs to the sender, then
   the conversation's order, then the sender's only recent order (orders.py).
8. The pipeline runs. An email a person must handle (escalation.py) goes to the call centre, as an
   Amazon Connect email contact or a handover email (handover.py), and the customer gets an
   acknowledgement. An email whose order can't be found gets one question asking
   which order; asked again, it goes to a person. Otherwise the customer gets the answer, which
   reports any credit that code gave.
9. A failure, or running out of time, sends the customer an apology and the call centre the email.

A sender gets at most HANDOVERS_PER_SENDER_PER_DAY handovers a UTC day (limits.py). Past that, an
email that needs a person is stored, is not handed over, and gets NO_REPLY.
"""
from __future__ import annotations

import json
import logging
import os
import re
import sys
import time
import traceback
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from email import message_from_bytes, policy
from email.message import Message
from email.utils import getaddresses, parseaddr
from typing import Any

import escalation
from handover import CALL_CENTRE_ADDRESS, COMPANY_NAME, HANDOVER_FROM, Handover, from_environment, when
from limits import ANSWERS_PER_ACCOUNT_PER_DAY, ANSWERS_PER_SENDER_PER_DAY, HANDOVERS_PER_SENDER_PER_DAY
from pipeline import ComplaintResult, Pipeline
from store import ACCOUNT, ComplaintsStore
from tools import OrderContext

logger = logging.getLogger("complaints")
if not logger.handlers:
    # The runtime keeps what the engine writes to stdout in its log group. Log message IDs and
    # decisions only: addresses and email text stay out of the logs.
    _handler = logging.StreamHandler(sys.stdout)
    _handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
    logger.addHandler(_handler)
    logger.setLevel(logging.INFO)

REQUIRE_DMARC = os.environ.get("REQUIRE_DMARC", "true").lower() != "false"
# The engine has 930 seconds to answer (Amazon SES Developer Guide, How Autonomous Replies works,
# read 2026-12-10; its Rule actions page says 15 minutes). A customer is waiting for the answer, so
# the pipeline keeps its own budget and starts no model call once it is nearly spent.
DEADLINE_SECONDS = float(os.environ.get("DEADLINE_SECONDS", "50"))
# Every reply says an AI sent it. Article 50 of the EU AI Act (Regulation (EU) 2024/1689),
# which applies from 2 August 2026, requires an AI system that interacts with people to tell
# them so. Code adds it, so no prompt can drop it.
AI_NOTICE = f"Note: This message was generated and sent by an AI assistant on behalf of {COMPANY_NAME}."

# The Reply action rejects a body over 256 KB, and drops a context value that isn't 0 to 256
# printable ASCII characters (Amazon SES Developer Guide, The reply engine contract, read 2026-12-10).
MAX_BODY_BYTES = 256 * 1024
MAX_CONTEXT_VALUE_CHARS = 256
MAX_LATEST_CHARS = 4000
# The new text comes first, so only this much is searched for a quote, which keeps the search
# linear in time.
QUOTE_SEARCH_CHARS = 5000

# Where quoted earlier emails start: Gmail and Apple Mail ("On ... wrote:"), ">" lines,
# "-----Original Message-----", Outlook's line of underscores or its From:/Sent: block, and
# iCloud Mail on the web, which puts "On ... <address> wrote:" in the middle of a line.
# (?!\sOn\s) starts an attribution at the last "On" before "wrote:", so a customer's own line
# starting "On" isn't cut. Still cut wrongly: a customer's line starting "On" with " wrote:"
# within 300 characters.
QUOTE_MARKERS = re.compile(
    r"(?ms)^On\s(?:(?!\sOn\s).){0,300}?\swrote:|^>|^-{2,}\s*Original Message|^_{10,}[ \t\r]*$"
    r"|^From:[ \t][^\n]+\n(?:Sent|Date):[ \t]"
    r"|(?<=\s)On\s(?:(?!\sOn\s)[^\n]){0,300}?<[^<>\s@]{1,64}@[^<>\s@]{1,255}>\s*wrote:"
)
AUTOMATED_PRECEDENCE = frozenset({"bulk", "junk", "list", "auto_reply"})
# SES skips mail with X-SES-Auto-Reply, X-Auto-Response-Suppress, List-Id, List-Unsubscribe or
# List-Post (Amazon SES Developer Guide, How Autonomous Replies works, read 2026-12-10), and every
# answer carries X-SES-Auto-Reply (Rule actions, read 2026-12-10). The engine also checks
# X-Autoreply, X-Autorespond and the other List-* headers of RFC 2369 and RFC 2919, which SES
# doesn't list.
AUTOMATED_HEADERS = ("X-SES-Auto-Reply", "X-Auto-Response-Suppress", "X-Autoreply", "X-Autorespond", "List-Id",
                     "List-Unsubscribe", "List-Subscribe", "List-Post", "List-Help", "List-Owner", "List-Archive")
SYSTEM_SENDERS = frozenset({"mailer-daemon", "postmaster"})
NO_REPLY = {"disposition": "NO_REPLY"}
# A handover email comes from the support address. A call centre that ignores Reply-To, as Amazon
# Connect does, answers that address, and its answer would reach the engine.
NEVER_ANSWER = frozenset(a.strip().lower() for a in (CALL_CENTRE_ADDRESS, HANDOVER_FROM) if a.strip())

# A person answers from the call centre's address. Gmail put an Amazon Connect agent's answer in
# the customer's thread (2026-12-09), and no other mail app was tried, so this promises an email
# and not where it appears. A handover that fails still sends it: the alarm NAME-handover-failed
# tells the team to answer the email from the archive (scripts/setup_ses.py).
ACKNOWLEDGEMENT = ("Hello,\n\nThank you for writing to us. We have passed your message to our support team, and "
                   f"a member of the team will reply to you by email.\n\n{COMPANY_NAME}")
APOLOGY = ("Hello,\n\nSorry, we couldn't process your message just now. We have passed it to our support team, "
           f"and a member of the team will reply to you by email.\n\n{COMPANY_NAME}")
# Emails in these categories may describe an emergency, so the acknowledgement says where to get help.
URGENT_CATEGORIES = ("Safety or Health", "Courier Incident")
# What a handover returns when the sender has had the day's handovers.
CAPPED = object()


def log_failure(what: str, error: BaseException) -> None:
    """Logs a failure's class, its AWS error code if it has one, and the file, line and function of
    each frame it passed through. Not its message: an AWS error message can hold an email address."""
    response = getattr(error, "response", None)
    code = str(response.get("Error", {}).get("Code", "")) if isinstance(response, Mapping) else ""
    frames = ", ".join(f"{os.path.basename(frame.filename)}:{frame.lineno} {frame.name}"
                       for frame in traceback.extract_tb(error.__traceback__))
    logger.error("%s: %s%s (at %s)", what, error.__class__.__name__, f" {code}" if code else "", frames)


class CappedHandover:
    """The handover, at most `limit` times per sender per UTC day, counted in the messages table."""

    def __init__(self, handover, store, now: datetime, limit: int = HANDOVERS_PER_SENDER_PER_DAY):
        self.handover, self.store, self.limit = handover, store, limit
        self.day = now.astimezone(timezone.utc).strftime("%Y-%m-%d")

    def send(self, **email):
        if not self.store.reserve_handover(email["customer"], self.day, email["message_id"], self.limit,
                                           authenticated=email.get("authenticated", True)):
            return CAPPED
        return self.handover.send(**email)


def handle_safely(event: Any, **kwargs) -> dict[str, Any]:
    """handle(), but an event that can't be read gets NO_REPLY instead of an error."""
    try:
        return handle(event, **kwargs)
    except Exception as error:  # noqa: BLE001 - the runtime doesn't pass a 500's body back, so log it
        # The alarm NAME-email-not-handled counts this line (scripts/setup_ses.py): the customer
        # gets no answer, and SES doesn't retry a NO_REPLY.
        log_failure("Could not handle the event", error)
        return dict(NO_REPLY)


def handle(event: Any, *, pipeline: Pipeline | None = None, store: ComplaintsStore | None = None,
           handover: Handover | None = None, now: datetime | None = None, clock=time.monotonic,
           deadline_seconds: float = DEADLINE_SECONDS, never_answer=NEVER_ANSWER) -> dict[str, Any]:
    deadline = clock() + deadline_seconds
    ses = read_event(event)
    mail = ses.get("mail") or {}
    message = parse_message(ses.get("content", ""))
    message_id = message_identifier(mail, message)

    if is_automated(mail, message):
        # Two automatic responders must not keep answering each other.
        logger.info("NO_REPLY to %s: automated mail", message_id)
        return dict(NO_REPLY)
    sender = sender_address(mail, message)
    if sender in never_answer:
        # Before the DMARC check, which would hand the email to the call centre that sent it.
        logger.info("NO_REPLY to %s: mail from the call centre or the complaints address", message_id)
        return dict(NO_REPLY)

    store = store or ComplaintsStore()
    now = now or datetime.now(timezone.utc)
    handover = CappedHandover(handover or from_environment(), store, now)
    email = {"message_id": message_id, "subject": subject_of(mail, message), "text": latest_text(message),
             "received_at": now.isoformat(timespec="seconds"), "header_id": header_message_id(message),
             "refs": referenced_ids(message), "conversation_id": conversation_id(message)}

    if not sender or not sender_is_authenticated(ses):
        reason = ("The email doesn't have exactly one From address." if not sender else
                  "The sender's domain didn't pass DMARC.")
        logger.info("NO_REPLY to %s: %s", message_id, reason)
        hand_over(handover, email, customer=sender, reasons=[reason], sent="", authenticated=False)
        return dict(NO_REPLY)

    stored = store.get(sender, message_id)
    if stored and stored.get("Response"):
        logger.info("%s was answered before; sending the same response", message_id)
        return json.loads(stored["Response"])

    item = {"Sender": sender, "MessageId": message_id, "HeaderMessageId": email["header_id"],
            "ReceivedAt": email["received_at"], "Subject": email["subject"], "Text": email["text"],
            "ConversationId": email["conversation_id"] or None}
    if reply_to_addresses(message) not in ([], [sender]):
        # Outside the try below, so a failure here sends no apology.
        response = reply_to_elsewhere(email, sender, item, handover)
    else:
        try:
            response = answer(email, sender, item, store, pipeline or Pipeline(clock=clock), handover, deadline,
                              day=handover.day, dmarc_passed=dmarc_passed(ses))
        except Exception as error:  # noqa: BLE001 - the customer still gets a reply
            log_failure(f"Could not answer {message_id}", error)
            contact = hand_over(handover, email, customer=sender, sent=APOLOGY,
                                reasons=["The AI couldn't answer it in time, or failed."])
            item.update({"Kind": item.get("Kind", "complaint"), "Escalated": True})
            _record_contact(item, contact)
            if contact is CAPPED:
                # The apology says the support team has the email, and it doesn't.
                response = dict(NO_REPLY)
            else:
                item["Reply"] = APOLOGY
                response = reply_response(APOLOGY, route="person", kind=item["Kind"])

    item["Response"] = json.dumps(response)
    item["Disposition"] = response["disposition"]
    try:
        store.save(item)
    except Exception as error:  # noqa: BLE001 - the customer still gets the response
        log_failure(f"Could not store {message_id}", error)
    return response


def reply_to_elsewhere(email: dict, sender: str, item: dict, handover: Handover) -> dict[str, Any]:
    """An email whose Reply-To names another address: a person answers the From address, which SES
    authenticated, and the engine sends nothing."""
    logger.info("NO_REPLY to %s: the Reply-To names another address", email["message_id"])
    contact = hand_over(handover, email, customer=sender, sent="", reasons=[
        "The Reply-To names an address other than the From address, which may be where the customer wants the "
        "answer. The AI can't choose where its answer goes, so it sent nothing."])
    item.update({"Kind": "complaint", "Escalated": True})
    _record_contact(item, contact)
    return dict(NO_REPLY)


def answer(email: dict, sender: str, item: dict, store, pipeline: Pipeline, handover: Handover,
           deadline: float, *, day: str, dmarc_passed: bool) -> dict[str, Any]:
    history = store.history(sender)
    complaint = complaint_for(email, history)
    tools = pipeline.tools
    words = f"{email['subject']}\n{email['text']}"

    thread: list[Mapping] = []
    if complaint is not None:
        thread = [h for h in history if h.get("MessageId") == complaint["MessageId"]
                  or h.get("ComplaintId") == complaint["MessageId"]]
        # What a handover shows of the conversation, here or in handle() if answering fails.
        email["earlier"] = conversation_so_far(thread)
        item.update({"Kind": "follow-up", "ComplaintId": complaint["MessageId"],
                     "Category": complaint.get("Category"), "Subcategory": complaint.get("Subcategory")})
        if any(h.get("Escalated") for h in thread):
            logger.info("NO_REPLY to %s: a person is handling this email's conversation", email["message_id"])
            contact = hand_over(handover, email, customer=sender, follow_up=True, person_has_it=True, sent="",
                                reasons=["A person is already handling this conversation."],
                                category=complaint.get("Category", ""), subcategory=complaint.get("Subcategory", ""),
                                summary=complaint.get("Summary", ""),
                                order=_order_line(tools, sender, complaint.get("OrderId")),
                                related_contact_id=_latest_contact(thread), authenticated=dmarc_passed)
            item["Escalated"] = True
            _record_contact(item, contact)
            return dict(NO_REPLY)

    item.setdefault("Kind", "complaint")
    known = complaint or {}
    to_a_person = {"category": known.get("Category", ""), "subcategory": known.get("Subcategory", ""),
                   "summary": known.get("Summary", ""), "follow_up": complaint is not None,
                   "related_contact_id": _latest_contact(thread)}
    if not dmarc_passed:
        return escalate(email, sender, item, handover, [
            "The sender's domain didn't pass DMARC, so the AI may not use their orders."], **to_a_person,
            authenticated=False)
    if not store.reserve_answer(sender, day, email["message_id"], ANSWERS_PER_SENDER_PER_DAY):
        return escalate(email, sender, item, handover, [
            f"The AI has worked on {ANSWERS_PER_SENDER_PER_DAY} emails from this sender today."], **to_a_person)
    if not store.reserve_answer(ACCOUNT, day, email["message_id"], ANSWERS_PER_ACCOUNT_PER_DAY):
        # The alarm NAME-answer-limit counts this line (scripts/setup_ses.py).
        logger.warning("Daily answer limit: NO_REPLY to %s, the AI has worked on %d emails today",
                       email["message_id"], ANSWERS_PER_ACCOUNT_PER_DAY)
        item["AnswerCapped"] = True
        return dict(NO_REPLY)

    if complaint is not None:
        earlier_order = next((h["OrderId"] for h in reversed(thread) if h.get("OrderId")), "")
        context = OrderContext(sender, email["message_id"], tools.orders.identify(sender, words, earlier_order),
                               dmarc_passed=True)
        result = pipeline.follow_up(subject=email["subject"], text=email["text"], complaint=complaint,
                                    earlier=thread, deadline=deadline, context=context)
        _record_order(item, result)
        reasons = escalation.reasons_for_a_person(
            category=complaint.get("Category"), subcategory=complaint.get("Subcategory"), confidence=1.0,
            out_of_scope=False, content_flagged=True) if result.content_flagged else []
        reasons += escalation.reasons_from_orders(order_found=not result.needs_order,
                                                  asked_before=any(h.get("AskedForOrder") for h in thread),
                                                  credit=result.credit)
        if reasons:
            return escalate(email, sender, item, handover, reasons, complaint.get("Category", ""),
                            complaint.get("Subcategory", ""), complaint.get("Summary", ""), follow_up=True,
                            order=_order_line(tools, sender, result.order_id), credit=result.credit,
                            related_contact_id=_latest_contact(thread))
        if result.needs_order:
            return ask_for_order(email, item, context, tools)
        if not result.answer:
            return escalate(email, sender, item, handover, ["The AI wrote no answer."], complaint.get("Category", ""),
                            complaint.get("Subcategory", ""), complaint.get("Summary", ""), follow_up=True,
                            order=_order_line(tools, sender, result.order_id), credit=result.credit,
                            related_contact_id=_latest_contact(thread))
        item.update({"Escalated": False, "Reply": result.answer})
        logger.info("REPLY to %s: follow-up answered", email["message_id"])
        return reply_response(result.answer, route="automatic", kind="follow-up")

    context = OrderContext(sender, email["message_id"], tools.orders.identify(sender, words), dmarc_passed=True)
    result: ComplaintResult = pipeline.new_complaint(subject=email["subject"], text=email["text"], deadline=deadline,
                                                     context=context)
    c = result.classification
    item.update({"Kind": "complaint", "Category": c.category, "Subcategory": c.subcategory,
                 "Confidence": c.confidence, "OutOfScope": c.out_of_scope, "Summary": result.summary})
    _record_order(item, result)
    reasons = escalation.reasons_for_a_person(category=c.category, subcategory=c.subcategory,
                                              confidence=c.confidence, out_of_scope=c.out_of_scope,
                                              content_flagged=result.content_flagged)
    reasons += escalation.reasons_from_orders(order_found=not result.needs_order, asked_before=False,
                                              credit=result.credit)
    if reasons:
        return escalate(email, sender, item, handover, reasons, c.category, c.subcategory, result.summary,
                        order=_order_line(tools, sender, result.order_id), credit=result.credit)
    if result.needs_order:
        return ask_for_order(email, item, context, tools)
    if not result.answer:
        return escalate(email, sender, item, handover, ["The AI wrote no answer."], c.category, c.subcategory,
                        result.summary, order=_order_line(tools, sender, result.order_id), credit=result.credit)
    item.update({"Escalated": False, "Reply": result.answer})
    logger.info("REPLY to %s: %s / %s answered", email["message_id"], c.category, c.subcategory)
    return reply_response(result.answer, route="automatic", kind="complaint", category=c.category)


def _record_order(item: dict, result) -> None:
    """The order and what issue_credit returned, kept with the email for the conversation and an audit."""
    if result.order_id:
        item["OrderId"] = result.order_id
    if result.credit:
        item["Credit"] = {k: v for k, v in result.credit.items() if k != "customer_message"}
        if result.credit.get("result") == "granted":
            item["CreditItems"] = list(result.credit.get("item_ids", []))


def conversation_so_far(thread: Sequence[Mapping]) -> list[tuple[str, str]]:
    """The conversation's emails and what the customer was sent, oldest first, as (label, text)."""
    turns = []
    for h in thread:
        turns.append((f"The customer wrote, {when(str(h.get('ReceivedAt', '')))}", str(h.get("Text") or "")))
        if h.get("Reply"):
            # Code wrote the acknowledgements, the apology and the question asking which order.
            by_ai = not h.get("Escalated") and not h.get("AskedForOrder")
            turns.append(("The AI answered" if by_ai else "The customer was sent", str(h["Reply"])))
    return turns


def _latest_contact(thread: Sequence[Mapping]) -> str:
    """The conversation's latest Amazon Connect contact, so a new one joins its chain."""
    return next((h["ContactId"] for h in reversed(thread) if h.get("ContactId")), "")


def _record_contact(item: dict, contact) -> None:
    """Keeps the Amazon Connect contact's ID with the email, or that the daily handover limit
    stopped the handover. A handover email has no ID."""
    if contact is CAPPED:
        item["HandoverCapped"] = True
    elif isinstance(contact, str) and contact:
        item["ContactId"] = contact


def _order_line(tools, sender: str, order_id: str | None) -> str:
    order = tools.orders.get(sender, order_id) if order_id else None
    return f"{order.order_id} from {tools.orders.merchant(order)}" if order else ""


def ask_for_order(email: dict, item: dict, context: OrderContext, tools) -> dict[str, Any]:
    """Asks the customer which order the email is about, once. The text is written by code."""
    lookup = context.lookup
    first = f"We couldn't find order {lookup.not_theirs} for this email address. " if lookup.not_theirs else ""
    if lookup.candidates:
        recent = "\n".join(f"- {line}" for line in tools.recent(lookup.candidates))
        body = (f"{first}Which order is your email about? These are your orders from the last day:\n\n{recent}\n\n"
                "Please reply with the order number.")
    else:
        body = (f"{first}Which order is your email about? Please reply with the order number from your "
                "confirmation email. It starts with SD-.")
    text = f"Hello,\n\n{body}\n\n{COMPANY_NAME}"
    item.update({"Escalated": False, "AskedForOrder": True, "Reply": text})
    logger.info("REPLY to %s: asked which order", email["message_id"])
    return reply_response(text, route="automatic", kind=item.get("Kind", "complaint"))


def acknowledgement(category: str = "") -> str:
    """The fixed answer to an email a person will handle. Safety emails also say where to get help now."""
    urgent = ("If anyone is hurt or unwell, contact a doctor or the emergency services now.\n\n"
              if category in URGENT_CATEGORIES else "")
    return ACKNOWLEDGEMENT.replace("\n\n", f"\n\n{urgent}", 1) if urgent else ACKNOWLEDGEMENT


def escalate(email, sender, item, handover, reasons, category, subcategory, summary, follow_up=False, order="",
             credit=None, related_contact_id="", authenticated=True):
    sent = acknowledgement(category)
    contact = hand_over(handover, email, customer=sender, reasons=reasons, sent=sent, follow_up=follow_up,
                        category=category, subcategory=subcategory, summary=summary, order=order, credit=credit,
                        related_contact_id=related_contact_id, authenticated=authenticated)
    item.update({"Escalated": True, "Reasons": list(reasons)})
    _record_contact(item, contact)
    if contact is CAPPED:
        # The acknowledgement says a person will reply, and none was told.
        logger.info("NO_REPLY to %s: needs a person, past the daily handover limit", email["message_id"])
        return dict(NO_REPLY)
    item["Reply"] = sent
    logger.info("REPLY to %s: handed to a person (%s)", email["message_id"], "; ".join(reasons))
    return reply_response(sent, route="person", kind=item.get("Kind", "complaint"), category=category)


def hand_over(handover: Handover, email: dict, *, customer: str, reasons: Sequence[str], sent: str,
              follow_up: bool = False, category: str = "", subcategory: str = "", summary: str = "", order: str = "",
              credit: dict | None = None, authenticated: bool = True, related_contact_id: str = "",
              person_has_it: bool = False):
    """Hands the email to a person, and returns what the handover returned: the Amazon Connect
    contact's ID, True for an email, or CAPPED past the daily limit. A failure is logged and never
    stops the customer's response."""
    try:
        handed = handover.send(customer=customer, subject=email["subject"], reasons=reasons, text=email["text"],
                               message_id=email["message_id"], received_at=email["received_at"],
                               follow_up=follow_up, category=category, subcategory=subcategory,
                               summary=summary, sent_to_customer=sent, order=order, credit=_credit_line(credit),
                               authenticated=authenticated, related_contact_id=related_contact_id,
                               earlier=email.get("earlier", ()), header_message_id=email.get("header_id", ""),
                               person_has_it=person_has_it)
    except Exception as error:  # noqa: BLE001
        log_failure(f"Could not hand {email['message_id']} to a person", error)
        return None
    if handed is CAPPED:
        logger.warning("%s needs a person, but its sender has had %d handovers today", email["message_id"],
                       HANDOVERS_PER_SENDER_PER_DAY)
    elif not handed:
        logger.warning("%s needs a person, but no call centre is set", email["message_id"])
    elif isinstance(handed, str):
        logger.info("%s is Amazon Connect contact %s", email["message_id"], handed)
    return handed


def _credit_line(credit: dict | None) -> str:
    if not credit:
        return ""
    amount = f", {credit['amount_cents'] / 100:.2f}" if credit.get("amount_cents") is not None else ""
    return f"{credit.get('result')} ({credit.get('reason_code')}{amount})"


def complaint_for(email: dict, history: Sequence[Mapping]) -> Mapping | None:
    """The complaint a reply belongs to, or None for a new complaint.

    The complaint of the latest stored email with the same SES conversation ID wins. Otherwise a
    reply names the emails it answers in In-Reply-To and References, and the complaint whose
    Message-ID is among them wins; otherwise the sender's latest complaint. The first email through
    the ingress point carries the conversation ID its replies do (seen by email, 2026-12-11).
    """
    complaints = [h for h in history if h.get("Kind") == "complaint"]
    if email.get("conversation_id"):
        for item in reversed(history):
            if item.get("ConversationId") == email["conversation_id"]:
                wanted = item.get("ComplaintId") or item.get("MessageId")
                found = next((c for c in complaints if c.get("MessageId") == wanted), None)
                if found is not None:
                    return found
    if not email["refs"]:
        return None
    for item in reversed(complaints):
        if item.get("HeaderMessageId") and item["HeaderMessageId"] in email["refs"]:
            return item
    return complaints[-1] if complaints else None


def reply_response(text: str, *, route: str, kind: str, category: str = "") -> dict[str, Any]:
    """A REPLY in the Reply action's format, inside its limits, ending with the AI notice."""
    ending = f"\n\n{AI_NOTICE}"
    # A reply over the size limit is cut before the ending, so the notice always arrives.
    room = MAX_BODY_BYTES - len(ending.encode("utf-8"))
    body = text.strip().encode("utf-8")[:room].decode("utf-8", errors="ignore") + ending
    context = {"route": route, "kind": kind}
    label = re.sub(r"[^\x20-\x7E]", "", category)[:MAX_CONTEXT_VALUE_CHARS]
    if label:
        context["category"] = label
    return {"disposition": "REPLY", "body": {"text": body}, "context": context}


# -- Reading the event ------------------------------------------------------------------------

def read_event(event: Any) -> Mapping[str, Any]:
    records = event.get("Records") if isinstance(event, Mapping) else None
    if not isinstance(records, Sequence) or not records or not isinstance(records[0], Mapping):
        raise ValueError("Records must contain one SES event")
    return records[0].get("ses") or {}


def parse_message(content: Any) -> Message:
    if not isinstance(content, str):
        raise TypeError("SES content must be a string")
    # Parsed as bytes: parsed from a str, an 8-bit body's non-ASCII text reaches the model as
    # escape sequences.
    return message_from_bytes(content.encode("utf-8", errors="replace"), policy=policy.default)


def message_identifier(mail: Mapping[str, Any], message: Message) -> str:
    identifier = str(mail.get("messageId") or message.get("Message-ID", "")).strip()
    if not identifier:
        raise ValueError("The SES event has no message ID")
    return identifier


def header_message_id(message: Message) -> str:
    return str(message.get("Message-ID", "")).strip()


def conversation_id(message: Message) -> str:
    """SES's ID for the conversation. SES removes an X-SES-CONVERSATION-ID header that a sender
    writes (Amazon SES Developer Guide, How Autonomous Replies works, read 2026-12-10)."""
    return str(message.get("X-SES-CONVERSATION-ID", "")).strip()[:256]


def referenced_ids(message: Message) -> list[str]:
    return re.findall(r"<[^<>\s]+>", f"{message.get('In-Reply-To', '')} {message.get('References', '')}")


def is_automated(mail: Mapping[str, Any], message: Message) -> bool:
    """True for mail no person wrote: auto-replies, bounces and list mail (RFC 3834)."""
    if str(message.get("Auto-Submitted", "no")).strip().lower() != "no":
        return True
    if any(message.get(header) is not None for header in AUTOMATED_HEADERS):
        return True
    if str(message.get("Precedence", "")).strip().lower() in AUTOMATED_PRECEDENCE:
        return True
    if message.get_content_type() == "multipart/report":
        return True
    source = mail.get("source")
    if isinstance(source, str) and source.strip() in {"", "<>"}:
        return True
    senders = [str(source or ""), str(message.get("From", ""))]
    return any(parseaddr(sender)[1].split("@")[0].lower() in SYSTEM_SENDERS for sender in senders)


def sender_address(mail: Mapping[str, Any], message: Message) -> str:
    """The single From address, lowercase, or "" if there isn't exactly one.

    The From header is the address DMARC authenticates. The envelope sender isn't.
    """
    headers = (mail.get("commonHeaders") or {}).get("from")
    if not isinstance(headers, Sequence) or isinstance(headers, str):
        headers = message.get_all("From", [])
    addresses = [address.strip().lower() for _name, address in getaddresses([str(h) for h in headers])
                 if address.strip()]
    return addresses[0] if len(addresses) == 1 else ""


def dmarc_passed(ses: Mapping[str, Any]) -> bool:
    """True when DMARC passed for the From domain."""
    return str(((ses.get("receipt") or {}).get("dmarcVerdict") or {}).get("status", "")).upper() == "PASS"


def sender_is_authenticated(ses: Mapping[str, Any]) -> bool:
    """True when DMARC passed for the From domain, or REQUIRE_DMARC is false."""
    return dmarc_passed(ses) or not REQUIRE_DMARC


def reply_to_addresses(message: Message) -> list[str]:
    """The Reply-To header's addresses, lowercase."""
    headers = [str(h) for h in message.get_all("Reply-To", [])]
    return [address.strip().lower() for _name, address in getaddresses(headers) if address.strip()]


def subject_of(mail: Mapping[str, Any], message: Message) -> str:
    return str((mail.get("commonHeaders") or {}).get("subject") or message.get("Subject", ""))[:250]


def latest_text(message: Message) -> str:
    """The new text of an email, without the quoted earlier messages below it."""
    try:
        part = message.get_body(preferencelist=("plain", "html"))
        if part is None:
            return ""
        text = str(part.get_content())
    except (KeyError, LookupError, ValueError):
        return ""
    if part.get_content_type() == "text/html":
        text = re.sub(r"<[^>]+>", " ", text[:100_000])
    head = text[:QUOTE_SEARCH_CHARS]
    marker = QUOTE_MARKERS.search(head)
    latest = head[: marker.start() if marker else None].strip()[:MAX_LATEST_CHARS]
    # A cut that leaves nothing passes the text uncut, rather than an empty message.
    return latest or head.strip()[:MAX_LATEST_CHARS]
