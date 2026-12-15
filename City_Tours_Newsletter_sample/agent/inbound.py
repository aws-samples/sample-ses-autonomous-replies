# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""The front door of the City Tours agent: the code around the model for each email.

The Reply action posts each email to this AgentCore runtime as an SES event, Records[0].ses
with mail (metadata and headers), receipt (recipients and verdicts) and content (the raw
MIME), and takes back the Reply action's response:

    {"disposition": "REPLY", "body": {"text": "..."},
     "context": {"route": "automatic", "request": "booking", "tier": "member", "bookingIds": "BK-..."}}
    {"disposition": "NO_REPLY"}

The comments cite the SES Developer Guide's pages on Autonomous Replies, the Reply action and
message threading:
    https://docs.aws.amazon.com/ses/latest/dg/autonomous-replies-how-it-works.html
    https://docs.aws.amazon.com/ses/latest/dg/autonomous-replies-reply-engine.html
    https://docs.aws.amazon.com/ses/latest/dg/eb-rules-actions.html#eb-rules-actions-reply
    https://docs.aws.amazon.com/ses/latest/dg/message-threading.html

The code here decides who is writing and what the model may see. The model, in main.answer, decides
what to say and which tools to call. The Reply action doesn't invoke the engine for an empty MAIL
FROM, an Auto-Submitted value other than no, a List-Id, List-Unsubscribe or List-Post header,
X-Auto-Response-Suppress, X-SES-Auto-Reply, Precedence bulk, list or junk, or an SES automatic
reply ("Safeguards" in How Autonomous Replies works), and answers only an email with exactly one
From mailbox (the Reply action's page). Steps 1 and 3 repeat some of those checks, and step 1 adds
X-Autoreply, X-Autorespond, Precedence auto_reply, multipart/report and system sender names. For
each email:

1. Mail no person wrote, such as an out-of-office reply or a bounce, gets NO_REPLY.
2. An email whose Reply-To names an address other than the From gets NO_REPLY. Everything here
   acts for the From address, so the agent answers only mail whose reply address is the reader's.
3. Only a single From address whose domain passed DMARC is answered. Any other gets a fixed
   reply and never reaches the model. With REQUIRE_SENDER_AUTH off, a sender who failed DMARC is
   answered too, but no tool books, cancels, emails them or changes their record, and their email
   isn't added to the reader's conversation.
4. The reader's record comes from the readers table, by that address: their id, tier, first
   name and history. An address the table doesn't know is added as a guest. The email can't
   set the tier. Only the subscribe and join_club tools change it (agent/tours.py).
5. A repeat delivery of the last message from an address whose answer was stored gets that
   answer. Any other repeat is answered again, and one booking per reader per departure
   (agent/tours.py) keeps it from booking twice.
6. Only the subject and the reader's new text reach the model, with the last exchanges from the
   table.
7. An Amazon Bedrock guardrail checks that text before the model reads it, and the answer
   before it is sent (agent/guardrail.py). A prompt attack gets no reply, any other email it
   stops gets a fixed reply, and an answer it stops is replaced by an apology and handed to a
   person.
8. The model loop has a deadline, so the reader gets an answer within a minute. A failure while
   answering gets an apology rather than an error.
9. When the answer needs a person, such as a private quote or a failure, a person gets an
   email with what the reader asked and what the agent answered: the concierge for club
   members, the team for everyone else. Its Reply-To is the reader.
10. A newsletter issue the reader asks for goes to their own address as an email of its own
   (agent/issue_sender.py). The model chooses the issue, never the address.
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import sys
import time
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from email import message_from_bytes, policy
from email.message import Message
from email.utils import getaddresses, parseaddr
from html.parser import HTMLParser
from typing import Any

from guardrail import PROMPT_ATTACK, Guardrail, Verdict
from throttling import retry_if_throttled

logger = logging.getLogger("city-tours")
logger.setLevel(logging.INFO)
# The runtime keeps what the agent writes to stdout in its log group. In the harness's Lambda
# functions the root logger's handler already writes there, and a second handler would print each
# line twice.
if not logger.handlers and not os.environ.get("AWS_LAMBDA_FUNCTION_NAME"):
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
    logger.addHandler(handler)

READERS_TABLE = os.environ.get("READERS_TABLE", "")
MEMBERS_ADDRESS_LIST_ID = os.environ.get("MEMBERS_ADDRESS_LIST_ID", "")
REQUIRE_SENDER_AUTH = os.environ.get("REQUIRE_SENDER_AUTH", "true").lower() != "false"
CONTACT_EMAIL = os.environ.get("CONTACT_EMAIL", "hello@example.com")
# Where a reader who needs a person is handed over. With no From address, or no address for
# the reader's tier, no handover email is sent. The stack sets HANDOVER_FROM from handoverFrom,
# or from fromAddress when that isn't set.
HANDOVER_FROM = os.environ.get("HANDOVER_FROM", "")
CONCIERGE_EMAIL = os.environ.get("CONCIERGE_EMAIL", "")
TEAM_EMAIL = os.environ.get("TEAM_EMAIL", "")
SIGNATURE = os.environ.get("SIGNATURE", "The AnyCompany City Tours team")
# Every reply says an AI wrote it. Article 50 of the EU AI Act (Regulation (EU) 2024/1689)
# requires an AI system that interacts with people to tell them so, unless that is obvious.
# Code adds it, so no prompt can drop it.
AI_NOTICE = "Note: This message was generated and sent by an AI assistant on behalf of AnyCompany"
# The engine never returns CLOSE_CONVERSATION: the Reply action sends nothing for it, so a booking
# confirmation in its body would never arrive.
# The deadline is the sample's own, so a reader gets an answer within a minute. The Reply action
# waits approximately 15 minutes for an engine ("Limits" in How Autonomous Replies works), and retries a timeout or a throttled engine until its
# RetryTimeMinutes runs out (the Reply action's page). The model loop stops starting new calls well
# before the deadline.
DEADLINE_SECONDS = float(os.environ.get("DEADLINE_SECONDS", "50"))
# A requested issue is sent only with this long left before the deadline: the connect and read
# timeouts of issue_sender.SES_CLIENT_CONFIG, then one model call to write the reply
# (main.MODEL_CALL_SECONDS), as tests/test_agent.py checks. Each of those timeouts limits one part
# of the send, as the comment there says, so a slow send can leave less than one model call's time,
# and the reader then gets the issue with main.FALLBACK_REPLY. It is checked before any work, then
# again after the reader's claim and the day's count, just before SES gets the email, and before a
# second try of a send SES refused as throttled. Not handled: when a check after the claim refuses
# the send, or the send fails, the claim is given back on the readers table's client, which has
# botocore's defaults (in botocore 1.44.12, up to 4 attempts with 60-second timeouts).
ISSUE_SECONDS = 30
NO_TIME_FOR_ISSUE = {"notSent": True, "reason": "There wasn't time to send the issue with this answer. Tell the "
                                                "reader to reply to this email to ask for it again."}

# A conversation idle this long starts again, with a new agent session and no history.
CONVERSATION_IDLE_HOURS = 72
MAX_HISTORY_ENTRIES = 12
MAX_HISTORY_CHARS = 2000
MAX_LATEST_CHARS = 4000

# The Reply action's limits on a response: "up to 256 KB of UTF-8 data" in each body, taken here as
# 256,000 bytes, and a context value of "up to 256 printable US-ASCII characters" (the Reply
# action's page, "Reply engine response").
MAX_BODY_BYTES = 256_000
MAX_CONTEXT_VALUE_CHARS = 256

TIERS = ("member", "subscriber", "guest")
REQUEST_TYPES = ("question", "booking", "cancellation", "private_quote", "join", "newsletter", "unsubscribe", "other")
# Requests the agent can finish itself. The others need a person: the agent hands them over, and
# returns the route human-review, which a rule after the Reply action can match too.
AUTOMATIC_REQUESTS = ("question", "booking", "cancellation", "join", "newsletter", "unsubscribe")

# Where quoted earlier emails start: Gmail and Apple Mail ("On ... wrote:" ending a line), ">" lines,
# "-----Original Message-----", and Outlook's line of underscores or its From:/Sent: block.
# Cutting them also keeps an archive check code quoted from an earlier answer away from the agent.
# iCloud Mail on the web sends a plain-text part of one line, with "On ... <address> wrote:" after
# the reader's text: the last pattern, which needs the address
# because it can start in the middle of a line. The first pattern can't run past a later line that
# starts with "On" or "> On", and the last past a later "On" and a date, as in "On 30/11", "On Nov 30"
# or "On Mon, Nov. 30", so the reader's lines and sentences that start with "On" are kept when the
# attribution starts with "On" too, as Gmail's, Apple Mail's and iCloud Mail's do. A sender name such
# as "Hop On Tours" stops neither. A name with a digit after its "On", such as "Tours On 5th Avenue",
# stops the last, and a name whose "On" a wrapped attribution puts at the start of a line stops the
# first: the quote is still cut, but the attribution up to the name's "On" stays in the text.
# Unverified: whether a mail app wraps an attribution there.
# Not handled: a line that starts with "On" and ends in such an attribution is cut whole.
# Not handled: an attribution with no address, with the quote after "wrote:" on the same line, as in
# "On 30/11/2026 09:00, AnyCompany City Tours wrote: Hello Ann", isn't cut, so the quote reaches the
# model. Unverified: which mail app, if any, writes one.
# Not handled: a date with a period after its first word, as in "On Nov. 30" or "On Mon., Nov. 30",
# doesn't stop the last pattern, so a sentence of the reader's that starts with "On" before such an
# attribution is cut with the quote. Unverified: whether a mail app writes one.
# Neither side of the address may contain "@", so a long run of "@" can't make the search try every
# way of splitting it.
# Semgrep's regex_dos rule is suppressed here: the search covers only QUOTE_SEARCH_CHARS characters,
# the two "On ... wrote:" patterns cap their repeats at 300, and QuoteSearchTimeTest times the
# slowest inputs found.
QUOTE_MARKERS = re.compile(  # nosemgrep: python.lang.security.audit.regex_dos
    r"(?ms)^On\s(?:(?!\n[ \t>]*On\s).){0,300}?\swrote:[^\S\n]*$"
    r"|^>|^-{2,}\s*Original Message|^_{10,}[ \t\r]*$"
    r"|^From:[ \t][^\n]+\n(?:Sent|Date):[ \t]"
    r"|(?<!\S)On\s(?:(?!\sOn\s+(?:\d|\w+,?\s+\d|\w+,\s+\w+\.?\s+\d))[^\n]){0,300}?"
    r"<[^<>\s@]{1,64}@[^<>\s@]{1,255}>\s*wrote:"
)
# Only the start of a part is searched: the new text comes first, and only MAX_LATEST_CHARS of it
# are kept. The extra characters let a marker that starts before that point match in full. This
# also bounds the search's time, as some repeats in QUOTE_MARKERS have no cap: the slowest known
# input, "On " repeated, takes about 30 ms.
QUOTE_SEARCH_CHARS = MAX_LATEST_CHARS + 1000
# Where mail apps start the quoted earlier email in an HTML reply: a blockquote with type="cite", as
# Apple Mail, Thunderbird and Proton Mail write it, or straight after "... wrote:", or an element
# with one of these classes or ids, from Gmail, Yahoo Mail, Proton Mail, Thunderbird and Outlook.
# They match as substrings, because Yahoo Mail prefixes its names (ydp4e1f7b2ayahoo_quoted) and
# Outlook prefixes the ids of a quoted email (x_divRplyFwdMsg). Any other blockquote, such as the
# indent Gmail's and Apple Mail's editors make, is read as the reader's text. Unverified: that
# Gmail's and Apple Mail's editors indent with the markup the tests use.
# Not handled: a quote in a blockquote with none of these marks, after an attribution that doesn't
# end in "wrote:", such as "a écrit :", is read as the reader's text.
HTML_QUOTE_CLASSES = ("gmail_quote", "yahoo_quoted", "protonmail_quote", "moz-cite-prefix", "outlookmessageheader")
HTML_QUOTE_IDS = ("divrplyfwdmsg", "appendonsend", "yahoo_quoted", "mail-editor-reference-message-container")
# Elements whose text a reader never sees, such as Outlook's style sheet.
HTML_HIDDEN = frozenset({"script", "style", "template", "title"})
HTML_BLOCKS = frozenset({
    "address", "article", "blockquote", "dd", "div", "dl", "dt", "footer", "h1", "h2", "h3", "h4", "h5", "h6",
    "header", "hr", "li", "p", "pre", "section", "table", "tr",
})
# The new text comes first, so the start of a long HTML part is enough.
MAX_HTML_CHARS = 100_000
# A "<" that starts no complete tag, as in "<a <a <a", makes HTMLParser rescan the rest of the part
# for each one: 82 seconds for 100,000 characters on Python 3.12.11. A "<!--" that no
# end of a comment follows does the same: 1.5 seconds for "<!--x>" repeated. Both are escaped first,
# so the parse takes time in proportion to the part's length. Every other "<!--" is left alone,
# including one with a tag before its end, as in a mail template's "<!--<![endif]-->", which stays a
# hidden comment. Not handled: a "<" inside an attribute value, which leaves the start of that tag
# in the text.
BARE_LESS_THAN = re.compile(r"<(?!!--)(?![^<>]*>)")
# The end of a comment as Python 3.12.11's parser finds it: "-->", or "-- >", which HTML doesn't allow.
COMMENT_END = re.compile(r"--\s*>")
AUTOMATED_PRECEDENCE = frozenset({"bulk", "junk", "list", "auto_reply"})
SYSTEM_SENDERS = frozenset({"mailer-daemon", "postmaster"})


# -- The readers table ----------------------------------------------------------------------

def utc(moment: datetime) -> str:
    """A time as ISO 8601 text in UTC, which sorts in time order."""
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


class ReadersStore:
    """The readers table: one item per reader, keyed by lowercase email address.

    tier is member, subscriber or guest. newsletter is true for the readers the newsletter
    goes to, members and subscribers, until they opt out.
    """

    def __init__(self, table=None):
        if table is None:
            import boto3

            table = boto3.resource("dynamodb").Table(READERS_TABLE)
        self.table = table

    def get(self, email_address: str) -> dict | None:
        return self.table.get_item(Key={"email": email_address}, ConsistentRead=True).get("Item")

    def get_or_create_guest(self, email_address: str, now: datetime) -> dict:
        """The reader with this address, added as a guest the first time they write."""
        from botocore.exceptions import ClientError

        item = {"email": email_address, "readerId": f"rd-{secrets.token_hex(8)}", "tier": "guest",
                "firstName": "", "newsletter": False, "optedOut": False,
                "createdAt": now.isoformat(timespec="seconds"), "source": "email"}
        try:
            self.table.put_item(Item=item, ConditionExpression="attribute_not_exists(#email)",
                                ExpressionAttributeNames={"#email": "email"})
            logger.info("Added a guest reader for a new address")
            return item
        except ClientError as error:
            if error.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise
        return self.get(email_address) or item

    def save_turn(self, email_address: str, expected_version: int, fields: dict) -> bool:
        """Writes the turn unless another invocation wrote first. False when it did."""
        from botocore.exceptions import ClientError

        names = {f"#{index}": key for index, key in enumerate(fields)}
        values = {f":{index}": value for index, value in enumerate(fields.values())}
        assignments = [f"#{index} = :{index}" for index in range(len(fields))]
        names.update({"#version": "stateVersion", "#email": "email"})
        values.update({":expected": expected_version, ":next": expected_version + 1})
        try:
            self.table.update_item(
                Key={"email": email_address},
                UpdateExpression="SET " + ", ".join(assignments + ["#version = :next"]),
                ConditionExpression="attribute_exists(#email) AND "
                                    "(attribute_not_exists(#version) OR #version = :expected)",
                ExpressionAttributeNames=names,
                ExpressionAttributeValues=values,
            )
        except ClientError as error:
            if error.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return False
            raise
        return True

    def set_opted_out(self, email_address: str) -> None:
        self.table.update_item(
            Key={"email": email_address},
            UpdateExpression="SET optedOut = :yes",
            ConditionExpression="attribute_exists(#email)",
            ExpressionAttributeNames={"#email": "email"},
            ExpressionAttributeValues={":yes": True},
        )

    def subscribe(self, email_address: str, tier: str, now: datetime) -> None:
        """Signs the reader up for the newsletter and ends an opt-out. A guest becomes a subscriber.

        tier, which the caller read at the start of the answer, isn't written: another email from the
        reader can have made them a club member since. Only a guest's stored tier is changed, in the
        same write as the rest, so a failed write leaves a guest as they were.
        """
        from botocore.exceptions import ClientError

        values = {":yes": True, ":no": False, ":now": utc(now)}
        try:
            self.table.update_item(
                Key={"email": email_address},
                UpdateExpression="SET tier = :subscriber, newsletter = :yes, optedOut = :no, subscribedAt = :now",
                ConditionExpression="tier = :guest",
                ExpressionAttributeValues={**values, ":subscriber": "subscriber", ":guest": "guest"},
            )
            return
        except ClientError as error:
            if error.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise
        # Not a guest, so the tier stays. With no record, this condition fails too.
        self.table.update_item(
            Key={"email": email_address},
            UpdateExpression="SET newsletter = :yes, optedOut = :no, subscribedAt = :now",
            ConditionExpression="attribute_exists(#email)",
            ExpressionAttributeNames={"#email": "email"},
            ExpressionAttributeValues=values,
        )

    def claim_issue(self, email_address: str, issue_id: str, message_id: str, now: datetime,
                    since: datetime) -> tuple[str, str]:
        """Records an issue about to be sent to this reader.

        Returns the outcome and when the reader's last issue was recorded. The outcome is
        "claimed", or "same_message" when this message already claimed this issue, or "too_soon"
        when an issue was sent after since, including another issue for this message.
        """
        from botocore.exceptions import ClientError

        try:
            self.table.update_item(
                Key={"email": email_address},
                UpdateExpression="SET lastIssueSentAt = :now, lastIssueId = :issue, lastIssueMessageId = :message",
                ConditionExpression="attribute_exists(#email) AND "
                                    "(attribute_not_exists(lastIssueSentAt) OR lastIssueSentAt < :since)",
                ExpressionAttributeNames={"#email": "email"},
                ExpressionAttributeValues={":now": utc(now), ":issue": issue_id, ":message": message_id,
                                           ":since": utc(since)},
            )
            return "claimed", utc(now)
        except ClientError as error:
            if error.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise
        current = self.get(email_address) or {}
        same = current.get("lastIssueMessageId") == message_id and current.get("lastIssueId") == issue_id
        return ("same_message" if same else "too_soon"), str(current.get("lastIssueSentAt") or "")

    def release_issue(self, email_address: str, message_id: str) -> None:
        """Removes this message's record of an issue that was not sent."""
        from botocore.exceptions import ClientError

        try:
            self.table.update_item(
                Key={"email": email_address},
                UpdateExpression="REMOVE lastIssueSentAt, lastIssueId, lastIssueMessageId",
                ConditionExpression="lastIssueMessageId = :message",
                ExpressionAttributeValues={":message": message_id},
            )
        except ClientError as error:
            if error.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise

    def make_member(self, email_address: str, profile: dict, now: datetime) -> None:
        """Upgrades the reader to a club member, with the profile they gave, and the newsletter."""
        self.table.update_item(
            Key={"email": email_address},
            UpdateExpression="SET tier = :member, firstName = :name, homeCity = :city, interests = :interests, "
                             "joinedAt = :now, newsletter = :yes",
            ConditionExpression="attribute_exists(#email)",
            ExpressionAttributeNames={"#email": "email"},
            ExpressionAttributeValues={":member": "member", ":name": profile["firstName"], ":city": profile["homeCity"],
                                       ":interests": profile["interests"], ":now": now.isoformat(timespec="seconds"),
                                       ":yes": True},
        )


class MembersAddressList:
    """The Mail Manager address list of club members. No rule that scripts/setup_ses.py writes reads
    it: Handover picks the concierge for a member by tier."""

    def __init__(self, address_list_id: str = MEMBERS_ADDRESS_LIST_ID, client=None):
        self.address_list_id = address_list_id
        self._client = client

    def add(self, email_address: str) -> None:
        if not self.address_list_id:
            return
        if self._client is None:
            import boto3

            self._client = boto3.client("mailmanager")
        self._client.register_member_to_address_list(AddressListId=self.address_list_id, Address=email_address)


class Handover:
    """Emails a person when the agent hands a reader over.

    Club members go to the concierge, everyone else to the team. The email has what the reader
    wrote and what the agent answered, and its Reply-To is the reader, so the person answers
    them directly. Some mail apps reply to the From address instead, so the body names the
    reader's address for the person to check.

    The IAM statement for handovers allows only HANDOVER_FROM and the two addresses. When
    HANDOVER_FROM is the agent's own address, the statement for requested issues lets the role
    send from it to anyone, and only this code limits who gets a handover.
    """

    TIER_LABELS = {"member": "club member", "subscriber": "newsletter subscriber", "guest": "guest"}
    REQUEST_LABELS = {"private_quote": "a private quote", "error": "an email the agent couldn't answer",
                      "guardrail": "an answer the guardrail stopped"}

    def __init__(self, from_address: str = HANDOVER_FROM, concierge: str = CONCIERGE_EMAIL,
                 team: str = TEAM_EMAIL, client=None):
        self.from_address = from_address
        self.concierge = concierge
        self.team = team
        self._client = client

    def address_for(self, tier: str) -> str:
        return (self.concierge or self.team) if tier == "member" else self.team

    def send(self, *, reader: Mapping[str, Any], tier: str, request: str, subject: str, latest: str,
             answer: str, booking_ids: Sequence[str], message_id: str, now: datetime, note: str = "") -> str:
        """Sends the handover email and returns the address it went to, or "" when none is set."""
        to = self.address_for(tier)
        if not self.from_address or not to:
            return ""
        who = reader.get("firstName") or reader["email"]
        label = self.REQUEST_LABELS.get(request, "a request the agent can't handle")
        title = f"Needs a person: {label} from {who} ({self.TIER_LABELS.get(tier, tier)})"
        lines = [
            "A reader needs a person. The agent has already sent them the answer below.",
            "",
            f"Reader: {reader.get('firstName') or '(no first name)'} <{reader['email']}>, {self.TIER_LABELS.get(tier, tier)}",
            f"Request: {request.replace('_', ' ')}",
            f"Subject: {subject}",
            f"Received: {now.strftime('%Y-%m-%d %H:%M')} UTC",
        ]
        if booking_ids:
            lines.append(f"Bookings: {', '.join(sorted(set(booking_ids)))}")
        if note:
            lines.append(note)
        lines += ["", "What they wrote:", *[f"> {line}" for line in (latest or "(no text)").splitlines()],
                  "", "What the agent answered:", *[f"> {line}" for line in answer.splitlines()],
                  "", "Reply to this email to answer the reader directly, outside the agent's conversation. "
                      f"Before you send, check that your reply is addressed to {reader['email']}. Some mail "
                      "apps reply to the From address instead, and the reader doesn't get that reply.",
                  "", f"Message ID: {message_id}"]
        if self._client is None:
            import boto3
            from botocore.config import Config

            # As agent/issue_sender.py's SES client: one attempt, 5 seconds to connect and 10 for a
            # response. botocore's defaults (1.44.12: 60-second timeouts, 3 attempts) can outlast the
            # Reply action's wait, and SendEmail takes no idempotency token, so a retry after a
            # timeout could send the person a second copy. A send SES refused as throttled wasn't
            # sent, and is tried once more (agent/throttling.py).
            self._client = boto3.client("sesv2", config=Config(connect_timeout=5, read_timeout=10,
                                                               retries={"total_max_attempts": 1}))
        retry_if_throttled(lambda: self._client.send_email(
            FromEmailAddress=f"AnyCompany City Tours agent <{self.from_address}>",
            Destination={"ToAddresses": [to]},
            ReplyToAddresses=[reader["email"]],
            Content={"Simple": {
                # A subject is one line: a name from the table never adds a header.
                "Subject": {"Data": re.sub(r"[\r\n]+", " ", title)[:200], "Charset": "UTF-8"},
                "Body": {"Text": {"Data": "\n".join(lines), "Charset": "UTF-8"}},
            }},
        ))
        return to


class IssuesUnavailable:
    """Stands in for the issue sender when agent/issue_sender.py can't be loaded, so only an email
    that asks for an issue is affected."""

    def send(self, *_details, **_options) -> dict:
        return {"error": "Sending an issue by email isn't available right now. A member of the team can help."}


def load_issue_sender(readers):
    """An issue_sender.IssueSender, or IssuesUnavailable when it can't be loaded or built."""
    try:
        from issue_sender import IssueSender

        return IssueSender(readers)
    except Exception:  # noqa: BLE001 - only an email that asks for an issue needs it
        logger.exception("Could not load the issue sender, so no issue can be sent by email")
        return IssuesUnavailable()


# -- The handler ----------------------------------------------------------------------------

def handle(event: Mapping[str, Any], *, answer, readers=None, members=None, handover=None, guardrail=None,
           issues=None, now: datetime | None = None, clock=time.monotonic) -> dict[str, Any]:
    """The Reply action's response to one SES event. answer is main.answer, the model loop.

    issues sends a newsletter issue the reader asks for: an issue_sender.IssueSender.
    """
    started = clock()
    ses = read_event(event)
    mail = ses.get("mail") or {}
    message = parse_message(ses.get("content", ""))
    message_id = message_identifier(mail, message)

    log_previous_replies(ses, message_id)

    if is_automated(mail, message):
        # Two automatic responders must not keep answering each other.
        logger.info("Not answering automated message %s", message_id)
        return {"disposition": "NO_REPLY"}

    sender = sender_address(mail, message)
    # Before the fixed reply below, so such an email gets no reply at all.
    if replies_elsewhere(mail, message, sender):
        logger.info("No reply to message %s: its Reply-To names an address other than the From", message_id)
        return {"disposition": "NO_REPLY"}
    if not sender or not sender_may_be_answered(ses):
        logger.info("Fixed reply to message %s: the sender is not authenticated", message_id)
        return reply_response(unauthenticated_body(), "other", [], "unknown")

    now = now or datetime.now(timezone.utc)
    readers = readers or ReadersStore()
    reader = readers.get_or_create_guest(sender, now)
    tier = reader.get("tier") if reader.get("tier") in TIERS else "guest"

    if reader.get("lastMessageId") == message_id and reader.get("lastResponse"):
        logger.info("Message %s was answered before; sending the same response", message_id)
        return json.loads(reader["lastResponse"])

    handover = handover or Handover()
    if issues is None:
        issues = load_issue_sender(readers)
    try:
        return answer_reader(reader, tier, mail, message, message_id, now, readers,
                             members or MembersAddressList(), handover, answer, guardrail or Guardrail(),
                             issues, deadline=started + DEADLINE_SECONDS, clock=clock,
                             sender_authenticated=sender_is_authenticated(ses))
    # A guardrail that can't be reached ends here too, so nothing unchecked is sent.
    except Exception:  # noqa: BLE001 - the reader still gets a reply
        logger.exception("Could not answer message %s", message_id)
        apology = processing_error_body()
        hand_over(handover, reader=reader, tier=tier, request="error", subject=subject_of(mail, message),
                  latest=latest_text(message), answer=apology, booking_ids=[], message_id=message_id, now=now,
                  note="" if sender_is_authenticated(ses) else UNVERIFIED_NOTE)
        return reply_response(apology, "other", [], tier)


def hand_over(handover: Handover, **email) -> None:
    """Sends the handover email. A failure is logged and never stops the reader's reply.

    A failure that reaches here isn't tried again, so, unlike issue_sender.IssueSender.failed, this
    doesn't ask whether SES may have the email. After a read timeout, a dropped connection
    (ConnectionClosedError) or a TLS error while SES's response is read, the email may still arrive,
    though the log says it couldn't be handed over.
    """
    try:
        to = handover.send(**email)
    except Exception:  # noqa: BLE001 - the reader still gets their answer
        logger.exception("Could not hand message %s to a person", email["message_id"])
        return
    if to:
        logger.info("Handed message %s to %s", email["message_id"],
                    "the concierge" if to == handover.concierge else "the team")
    else:
        logger.warning("Message %s needs a person, but no handover address is set", email["message_id"])


def answer_reader(reader: Mapping[str, Any], tier: str, mail: Mapping[str, Any], message: Message,
                  message_id: str, now: datetime, readers, members, handover, answer, guardrail, issues,
                  deadline: float, clock, sender_authenticated: bool = False) -> dict[str, Any]:
    history, session_id = conversation(reader, now)
    subject, latest = subject_of(mail, message), latest_text(message)
    # The subject and the new text are what the model reads from this email. The history was
    # checked when each earlier email and answer went through here.
    checked = guardrail.check_input(f"{subject}\n\n{latest}")
    if checked.blocked:
        return blocked_email(checked, message_id, tier)

    def join(profile: dict) -> None:
        # Code, not the model, decides whose record this is: the sender that passed DMARC.
        readers.make_member(reader["email"], profile, now)
        try:
            members.add(reader["email"])
        except Exception:  # noqa: BLE001 - the member keeps the perks; only the address list waits
            logger.exception("Could not add a new member to the members address list")

    def out_of_time() -> dict | None:
        """NO_TIME_FOR_ISSUE when less than ISSUE_SECONDS is left before the deadline: the SES
        client's two timeouts and one model call. Otherwise None."""
        return dict(NO_TIME_FOR_ISSUE) if deadline - clock() < ISSUE_SECONDS else None

    def send_issue(issue_id: str, tier_now: str, tour_items: list[dict]) -> dict:
        refusal = out_of_time()
        if refusal:
            # A send started now could leave too little time for the model call that writes the
            # reply. The reader would then get the issue and the fallback reply, which says the
            # agent couldn't answer.
            logger.warning("Issue %s for message %s not sent: too little time left to answer", issue_id, message_id)
            return refusal
        # Code, not the model, decides where the issue goes: the sender that passed DMARC. The
        # record is read again for an opt-out or a tier changed during this answer. The sender asks
        # out_of_time again after the claim and the count, which can be slow, just before SES.
        return issues.send(readers.get(reader["email"]) or reader, tier_now, issue_id, tour_items, message_id, now,
                           out_of_time=out_of_time)

    def subscribe(tier_now: str) -> None:
        readers.subscribe(reader["email"], "subscriber" if tier_now == "guest" else tier_now, now)

    def unsubscribe() -> None:
        readers.set_opted_out(reader["email"])

    # A sender answered only because REQUIRE_SENDER_AUTH is off gets no callbacks, and the tools that
    # act for a reader refuse them, so no tool books, cancels, emails them or changes their record.
    # complete_turn keeps their email out of the reader's conversation.
    callbacks = {"membership": join, "send_issue": send_issue, "subscription": subscribe,
                 "unsubscription": unsubscribe} if sender_authenticated else {}
    result = answer({
        "reader": {"id": reader["readerId"], "firstName": reader.get("firstName", ""), "tier": tier},
        "message": {"id": message_id, "subject": subject, "text": latest},
        "history": history,
        "now": now.isoformat(timespec="seconds"),
    }, **callbacks, sender_authenticated=sender_authenticated, deadline=deadline, clock=clock)

    request = result["request"] if result.get("request") in REQUEST_TYPES else "other"
    # A reader who joined during this answer is a member from now on.
    tier_after = result["tier"] if result.get("tier") in TIERS else tier
    logger.info("Answered %s (%s, %s) from: %s", message_id, request, tier_after,
                ", ".join(result.get("consulted") or []) or "no tools")
    return complete_turn(reader, tier_after, request, result["reply"], result.get("bookingIds") or [],
                         subject, latest, message_id, now, history, session_id, readers, handover, guardrail,
                         sender_authenticated=sender_authenticated,
                         unsubscribe_refused=unsubscribe_was_refused(result.get("consulted")))


def blocked_email(checked: Verdict, message_id: str, tier: str) -> dict[str, Any]:
    """The response to an email the guardrail stopped before the model. Neither outcome sends the
    email to a person: anyone whose domain passes DMARC could send as many as they like."""
    if checked.kind == PROMPT_ATTACK:
        logger.info("No reply to message %s: the guardrail found a prompt attack (%s)", message_id, checked.summary())
        return {"disposition": "NO_REPLY"}
    logger.info("Fixed reply to message %s: the guardrail stopped it (%s)", message_id, checked.summary())
    return reply_response(not_answered_body(), "other", [], tier)


# Added to the handover of an email whose From domain didn't pass DMARC, which REQUIRE_SENDER_AUTH off
# lets the agent answer. The handover's Reply-To is still the From address.
UNVERIFIED_NOTE = ("DMARC didn't pass for this email, so it may not be from this address, and the agent acted on "
                   "nothing in it. Check with the reader before you do.")
UNSUBSCRIBE_NOTE = "The reader also asked to unsubscribe, and nothing opted them out."

# A call to unsubscribe that tours.TourTools.run refused, as main.answer's consulted lists it: the tool's
# name, ":" and an argument if the model gave one, then tours.REFUSED. Repeated here so that tests can
# load this module without tours.py; tests/test_sender_checks.py checks it against what the tools write.
REFUSED_UNSUBSCRIBE = re.compile(r"unsubscribe(?::.*)? \(refused: no DMARC pass\)", re.DOTALL)


def unsubscribe_was_refused(consulted: Sequence[str] | None) -> bool:
    """True when main.answer's consulted list has a call to unsubscribe that the tool refused."""
    return any(REFUSED_UNSUBSCRIBE.fullmatch(entry) for entry in consulted or [])


def complete_turn(reader: Mapping[str, Any], tier: str, request: str, reply: str, booking_ids: Sequence[str],
                  subject: str, latest: str, message_id: str, now: datetime, history: list[dict], session_id: str,
                  readers, handover, guardrail=None, sender_authenticated: bool = False,
                  unsubscribe_refused: bool = False) -> dict[str, Any]:
    """What follows an answer, for either engine: the guardrail's check of the answer, the response
    with the AI notice, the opt-out, the handover to a person and the stored turn.

    unsubscribe_refused is True when the unsubscribe tool refused this email because DMARC didn't
    pass: main.answer's consulted list shows it in the runtime, and the before_tool_call hook records
    it in the harness."""
    # The unsubscribe tool opts the reader out at once. This catches an answer that only sets the
    # label, and, like the tool, acts only for a sender whose domain passed DMARC.
    if request == "unsubscribe" and sender_authenticated:
        readers.set_opted_out(reader["email"])

    handover_request, note = (request if request not in AUTOMATIC_REQUESTS else ""), ""
    # Nothing here opts out a sender whose domain didn't pass DMARC, so a person does it, whatever the
    # label: an email that also asks for an issue is labelled newsletter. A handover for another
    # reason, such as a private quote or an answer the guardrail stopped, keeps its name and notes
    # the unsubscribe.
    unsubscribe_unmade = not sender_authenticated and (request == "unsubscribe" or unsubscribe_refused)
    if unsubscribe_unmade and not handover_request:
        handover_request, request = "unsubscribe", "other"
    checked = (guardrail or Guardrail()).check_output(reply)
    if checked.blocked:
        # The reader asked something real, so a person answers instead. The handover names what
        # stopped the answer, not the answer, which may hold what the guardrail caught.
        logger.warning("The guardrail stopped the answer to message %s (%s)", message_id, checked.summary())
        reply, request = processing_error_body(), "other"
        handover_request, note = "guardrail", f"Stopped by: {checked.summary()}"

    response = reply_response(reply, request, booking_ids, tier)
    if handover_request:
        if unsubscribe_unmade and handover_request != "unsubscribe":
            note = f"{note}\n{UNSUBSCRIBE_NOTE}" if note else UNSUBSCRIBE_NOTE
        if not sender_authenticated:
            note = f"{note}\n{UNVERIFIED_NOTE}" if note else UNVERIFIED_NOTE
        hand_over(handover, reader=reader, tier=tier, request=handover_request, subject=subject, latest=latest,
                  answer=reply, booking_ids=booking_ids, message_id=message_id, now=now, note=note)

    turn = {"lastMessageId": message_id, "lastResponse": json.dumps(response)}
    # An email whose domain didn't pass DMARC may not be from this reader, so it isn't added to their
    # conversation: on their next email that passes, the model would read it as their own words, with
    # every tool allowed. Only what a repeat delivery of it needs is stored.
    if sender_authenticated:
        history = (history + [
            {"role": "reader", "text": latest[:MAX_HISTORY_CHARS]},
            {"role": "agent", "text": reply[:MAX_HISTORY_CHARS]},
        ])[-MAX_HISTORY_ENTRIES:]
        turn = {"history": history, "sessionId": session_id, **turn, "lastTurnAt": now.isoformat(timespec="seconds")}

    saved = readers.save_turn(reader["email"], int(reader.get("stateVersion", 0)), turn)
    if not saved:
        # Another invocation for this reader wrote first. The agent has already acted on this
        # message, so its answer is still sent; this turn's history and stored response are lost.
        logger.warning("State for message %s was not saved: another invocation wrote first", message_id)
    return response


def conversation(reader: Mapping[str, Any], now: datetime) -> tuple[list[dict], str]:
    """The stored history and session id, or a fresh start after a long gap."""
    history = list(reader.get("history") or [])
    session_id = reader.get("sessionId") or ""
    last = reader.get("lastTurnAt")
    idle = last and now - datetime.fromisoformat(last) > timedelta(hours=CONVERSATION_IDLE_HOURS)
    if not session_id or idle:
        session_id = f"city-tours-{reader['readerId']}-{uuid.uuid4().hex}"
        history = []
    return history, session_id


def reply_response(reply: str, request: str, booking_ids: Sequence[str], tier: str) -> dict[str, Any]:
    """A REPLY in the Reply action's format, inside its limits, ending with the AI notice."""
    ending = f"\n\n{SIGNATURE}\n\n{AI_NOTICE}"
    # A reply over the size limit is cut before the ending, so the notice always arrives.
    room = MAX_BODY_BYTES - len(ending.encode("utf-8"))
    body = reply.encode("utf-8")[:room].decode("utf-8", errors="ignore") + ending

    # Later rules in the same rule-set run can match these as X-SES-CONTEXT-* headers (the message
    # threading page, "Using conditions and alternate actions"). The Reply action ignores an entry
    # whose value isn't printable ASCII of at most 256 characters (the Reply action's page).
    context = {
        "route": "automatic" if request in AUTOMATIC_REQUESTS else "human-review",
        "request": request,
        "tier": tier,
    }
    references = ",".join(sorted(set(booking_ids)))
    if references and len(references) <= MAX_CONTEXT_VALUE_CHARS:
        context["bookingIds"] = references

    return {"disposition": "REPLY", "body": {"text": body}, "context": context}


def unauthenticated_body() -> str:
    return (
        "Hello,\n\n"
        "Thank you for your email. We couldn't confirm it came from the address it shows, so we can't "
        f"answer it automatically. To ask about a tour or to book, write to {CONTACT_EMAIL} and the team "
        "will help you."
    )


def not_answered_body() -> str:
    """The fixed reply to an email the guardrail stopped for its topic or content."""
    return (
        "Hello,\n\n"
        "Thank you for your email. We answer questions about our tours, bookings, the newsletter and the club "
        f"by email, but we can't answer this one automatically. To reach the team, write to {CONTACT_EMAIL}."
    )


def processing_error_body() -> str:
    return (
        "Hello,\n\n"
        "Sorry, we could not answer your email just now. If you asked to book or cancel, reply "
        f"\"my bookings\" in a few minutes to check, or write to {CONTACT_EMAIL}."
    )


# -- Reading the event ------------------------------------------------------------------------

def read_event(event: Mapping[str, Any]) -> Mapping[str, Any]:
    records = event.get("Records") if isinstance(event, Mapping) else None
    if not isinstance(records, Sequence) or not records or not isinstance(records[0], Mapping):
        raise ValueError("Records must contain one SES event")
    return records[0].get("ses") or {}


def parse_message(content: Any) -> Message:
    if not isinstance(content, str):
        raise TypeError("SES content must be a string")
    # Parsed as bytes: parsed from a str, an 8-bit body's non-ASCII text reaches the model
    # as escape sequences.
    return message_from_bytes(content.encode("utf-8", errors="replace"), policy=policy.default)


def message_identifier(mail: Mapping[str, Any], message: Message) -> str:
    identifier = str(mail.get("messageId") or message.get("Message-ID", "")).strip()
    if not identifier:
        raise ValueError("The SES event does not contain a message ID")
    return identifier


def is_automated(mail: Mapping[str, Any], message: Message) -> bool:
    """True for mail no person wrote: auto-replies, bounces and list mail (RFC 3834)."""
    if str(message.get("Auto-Submitted", "no")).strip().lower() != "no":
        return True
    if message.get("X-Autoreply") or message.get("X-Autorespond"):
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
    """The single From address, lowercase, or "" if there is not exactly one.

    The From header is the address DMARC authenticates. The envelope sender is not.
    """
    headers = (mail.get("commonHeaders") or {}).get("from")
    if not isinstance(headers, Sequence) or isinstance(headers, str):
        headers = message.get_all("From", [])
    addresses = [address.strip().lower() for _name, address in getaddresses([str(h) for h in headers])
                 if address.strip()]
    return addresses[0] if len(addresses) == 1 else ""


def replies_elsewhere(mail: Mapping[str, Any], message: Message, sender: str) -> bool:
    """True when the email has a Reply-To that isn't the single From address.

    The agent acts for the From address, so it answers only mail whose reply address is the
    reader's. The Reply action sends the answer to the From address, or to a Reply-To address that
    was a recipient of the email the reader replied to ("Safeguards" in How Autonomous Replies
    works). SES adds no context and no previousReplies to the event of such an email (the reply
    engine contract).
    """
    headers = (mail.get("commonHeaders") or {}).get("replyTo")
    if not isinstance(headers, Sequence) or isinstance(headers, str):
        headers = message.get_all("Reply-To", [])
    addresses = {address.strip().lower() for _name, address in getaddresses([str(h) for h in headers])
                 if address.strip()}
    return bool(addresses) and addresses != {sender}


def log_previous_replies(ses: Mapping[str, Any], message_id: str, prefix: str = "") -> None:
    """Logs how many earlier answers the event carries in previousReplies, never their text.

    The event carries previousReplies, the plain text of the five most recent emails SES sent to the
    sender in the conversation, up to 2 MB, when the email is a threaded reply whose Reply-To equals
    its From and the Reply action names a configuration set that archives to an active archive (the
    reply engine contract). Neither engine reads them: the
    conversation is kept in the readers table.
    """
    previous = ses.get("previousReplies")
    count = len(previous) if isinstance(previous, Sequence) and not isinstance(previous, str) else None
    logger.info("%sMessage %s: previousReplies %s", prefix, message_id,
                "absent" if previous is None else f"{count} entries" if count is not None else "not a list")


def sender_is_authenticated(ses: Mapping[str, Any]) -> bool:
    """True when DMARC passed for the From domain, the check that ties it to SPF or DKIM. Only then
    does a tool act for the sender, in either engine, whatever REQUIRE_SENDER_AUTH says."""
    receipt = ses.get("receipt") or {}
    verdict = str((receipt.get("dmarcVerdict") or {}).get("status", "")).upper()
    return verdict == "PASS"


def sender_may_be_answered(ses: Mapping[str, Any]) -> bool:
    """True when the model may answer the sender: DMARC passed, or REQUIRE_SENDER_AUTH is off."""
    return sender_is_authenticated(ses) or not REQUIRE_SENDER_AUTH


def subject_of(mail: Mapping[str, Any], message: Message) -> str:
    return str((mail.get("commonHeaders") or {}).get("subject") or message.get("Subject", ""))[:250]


def latest_text(message: Message) -> str:
    """The new text of a reply, without the quoted earlier messages below it.

    Not handled: text written below or between quoted lines. It is cut with the quote.
    """
    try:
        part = message.get_body(preferencelist=("plain", "html"))
        if part is None:
            return ""
        text = str(part.get_content())
    except (KeyError, LookupError, ValueError):
        return ""
    if part.get_content_type() == "text/html":
        text = html_text(text)
    text = text.strip()[:QUOTE_SEARCH_CHARS]
    marker = QUOTE_MARKERS.search(text)
    latest = text[: marker.start()] if marker else text
    return latest.strip()[:MAX_LATEST_CHARS]


def html_text(markup: str) -> str:
    """An HTML part as lines of text, up to where its quoted earlier email starts, with entities
    decoded and style sheets and scripts left out."""
    reader = _HtmlReply()
    try:
        reader.feed(BARE_LESS_THAN.sub("&lt;", unclosed_comments_escaped(markup[:MAX_HTML_CHARS])))
        # The parser stops at markup it can't finish, such as a tag whose only ">" is in quotes or whose
        # quote never ends. Under HTML's parsing rules nothing from there to the end of the part is
        # shown, and close() would rescan the rest from each "<" in it: 27 seconds for '<a b=">"'
        # repeated, on Python 3.12.11. So the rest is dropped.
        if reader.rawdata.startswith("<"):
            reader.rawdata = ""
        reader.close()
    # Suppressed for the scanners: a malformed part still gives the text read before the error.
    except Exception:  # noqa: BLE001  # nosec B110
        pass
    lines = (" ".join(line.split()) for line in "".join(reader.parts).split("\n"))
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def unclosed_comments_escaped(markup: str) -> str:
    """The markup with each "<!--" that no end of a comment follows escaped, so the parser reads it as text."""
    last_end = -1
    for match in COMMENT_END.finditer(markup):
        last_end = match.start()
    # A "<!--" that starts three characters or fewer before the last end, as in "<!-->", overlaps it
    # and isn't closed by it.
    start = max(last_end - 3, 0)
    return markup[:start] + markup[start:].replace("<!--", "&lt;!--")


class _HtmlReply(HTMLParser):
    """Collects the text of an HTML part until the first element that holds a quoted email."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.hidden = 0
        self.quoted = False
        self.line_start = True
        self.last_text = ""
        # For each open list, the number of its last item, or None in a bulleted list. A reader
        # who answers numbered questions with a numbered list keeps the numbers.
        self.lists: list[int | None] = []

    def handle_starttag(self, tag, attrs):
        if self.quoted:
            return
        if holds_quote(attrs) or (tag == "blockquote" and self.follows_attribution()):
            self.quoted = True
        elif tag in HTML_HIDDEN:
            self.hidden += 1
        elif tag == "br":
            self.parts.append("\n")
            self.line_start = True
        elif tag in ("ol", "ul"):
            self.end_line()
            self.lists.append(list_start(attrs) if tag == "ol" else None)
        elif tag == "li":
            self.end_line()
            number = self.lists[-1] if self.lists else None
            if number is None:
                self.parts.append("- ")
            else:
                self.lists[-1] = number + 1
                self.parts.append(f"{number + 1}. ")
            self.line_start = False
        elif tag in HTML_BLOCKS:
            self.end_line()
        elif tag in ("td", "th") and not self.line_start:
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if self.quoted:
            return
        if tag in HTML_HIDDEN:
            self.hidden = max(0, self.hidden - 1)
        elif tag in ("ol", "ul"):
            if self.lists:
                self.lists.pop()
            self.end_line()
        elif tag in HTML_BLOCKS:
            self.end_line()

    def handle_data(self, data):
        if self.quoted or self.hidden:
            return
        # Line breaks in HTML source are spaces: the lines come from the elements.
        text = re.sub(r"\s+", " ", data)
        text = text.lstrip() if self.line_start else text
        if text:
            self.parts.append(text)
            self.line_start = False
            if text.strip():
                self.last_text = text

    def end_line(self):
        if not self.line_start:
            self.parts.append("\n")
            self.line_start = True

    def follows_attribution(self) -> bool:
        """True when the last text read ends with "wrote:", as "On ... wrote:" does."""
        # Only its end is read, so each blockquote after a long text is quick. handle_data has already
        # made any spaces after "wrote:" one space.
        return self.last_text[-20:].rstrip().lower().endswith("wrote:")

    def parse_html_declaration(self, i):
        # Under HTML's parsing rules, "<![", as in Outlook's "<![if !supportLists]>", starts a comment
        # that ends at the next ">". Python 3.12.11's parser looks further, for "]>" or "]]>", and raises
        # an error on a keyword it doesn't know, such as "<![foo]>": either way the reader's text after
        # it could be lost.
        if self.rawdata.startswith("<![", i):
            end = self.rawdata.find(">", i + 3)
            return end + 1 if end >= 0 else -1
        return super().parse_html_declaration(i)


def list_start(attrs) -> int:
    """The number before the first item of an <ol>: its start attribute, less one."""
    try:
        start = int(dict(attrs).get("start") or 1)
    except ValueError:
        return 0
    # Each item's number is written out, so a start of 4,299 digits would make 100,000 characters of
    # "<li>" into 100 MB of text, in 4.4 seconds on Python 3.12.11. Beyond a million either way,
    # the list counts from 1.
    return start - 1 if abs(start) < 1_000_000 else 0


def holds_quote(attrs) -> bool:
    """True for an element's attributes that mark it as a mail app's quoted email."""
    values = {name: (value or "").lower() for name, value in attrs}
    return (values.get("type") == "cite"
            or any(name in values.get("class", "") for name in HTML_QUOTE_CLASSES)
            or any(name in values.get("id", "") for name in HTML_QUOTE_IDS))
