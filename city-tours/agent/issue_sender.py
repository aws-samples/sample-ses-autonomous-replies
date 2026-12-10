# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Sends a newsletter issue to the reader who asked for it, as an email of its own.

A reader asks in an email, such as "please send me the Boston issue", and the send_issue tool in
agent/tours.py calls IssueSender.send. The model chooses only the issue. Code chooses the
recipient: IssueSender.send sends only to the address of the reader it is given, and both engines
give it the sender of the email. Nothing sends an issue to an address written in an email, so a
reader who wants one sent to a friend is told how the friend can ask for it (agent/system_prompt.md).

Only a sender whose From domain passed DMARC can have an issue sent, and that isn't checked here:
tours.ACTING_TOOLS, the callbacks inbound.answer_reader gives the model loop and the harness's
before_tool_call hook (agent/harness_hooks.py) check it.

Each issue:
- goes through the threading configuration set, so a reply to it comes back to the agent;
- is refused to a reader who opted out, until they reply "subscribe";
- is limited to one in 24 hours for each address. The readers table records it before the email
  goes out, so a message delivered twice sends one issue;
- counts toward ISSUE_REQUESTS_PER_DAY, a limit for all readers together in each UTC day. A sender
  whose domain passes DMARC can write from any number of addresses, and each address is new to the
  readers table, so only a count across addresses limits what they can have sent.

The recipient is whoever asked, so the IAM roles of the runtime and of the harness tools function
can send from the agent's address to any recipient (lib/city-tours-stack.ts). Only code limits who
gets an issue: the DMARC check, and here the opt-out, the 24 hours and the day's count.
"""

from __future__ import annotations

import copy
import logging
import math
import os
import pathlib
import sys
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta, timezone
from typing import Any

HERE = pathlib.Path(__file__).resolve().parent
# The stack packages scripts/newsletter.py and the issue folders beside this file. From the
# repository, as in the tests, they are in scripts/ and newsletter/.
SCRIPTS = str(HERE.parent / "scripts")
if not (HERE / "newsletter.py").is_file() and SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

import newsletter  # noqa: E402
from throttling import error_code, retry_if_throttled  # noqa: E402

logger = logging.getLogger("city-tours")

FROM_ADDRESS = os.environ.get("FROM_ADDRESS", "")
CONFIGURATION_SET = os.environ.get("CONFIGURATION_SET", "")
# The table that counts requested issues by UTC day, and how many it lets through in a day. With no
# table, as in the offline tests, issues are not counted.
ISSUE_REQUESTS_TABLE = os.environ.get("ISSUE_REQUESTS_TABLE", "")
ISSUE_REQUESTS_PER_DAY = int(os.environ.get("ISSUE_REQUESTS_PER_DAY") or "50")
HOURS_BETWEEN_ISSUES = 24
# Each day's count expires this long after the day starts. DynamoDB's time to live deletes an
# expired item within a few days after that ("Using time to live (TTL) in DynamoDB", DynamoDB
# Developer Guide). Only the current day's count is ever updated.
DAYS_UNTIL_A_COUNT_EXPIRES = 2
# One attempt. SendEmail takes no idempotency token (the sesv2 model in botocore 1.44.12), so the
# SDK's retry after a timeout could send the reader a second copy. A send SES refused as throttled
# wasn't sent, and is tried once more (agent/throttling.py).
# total_max_attempts counts the first request; max_attempts counts only retries (botocore/config.py).
# Each timeout limits one part of a send: the connect timeout applies to each address DNS returns in
# turn, again to the TLS handshake and to each write of the request, and the read timeout to SES's
# response after that (urllib3 2.8.0, util/connection.py and connectionpool.py). So a send can take
# longer than the two together. inbound.Handover uses the same
# settings. On the runtime, a send and a second try start only with inbound.ISSUE_SECONDS left
# before the answer's deadline. Not handled: the harness tools function can't see how long the
# harness has left, so it doesn't check.
SES_CLIENT_CONFIG = {"connect_timeout": 5, "read_timeout": 10, "retries": {"total_max_attempts": 1}}
# Short timeouts for the count too. A retry after a lost response can count one send twice, which
# only makes the limit stricter.
COUNT_CLIENT_CONFIG = {"connect_timeout": 5, "read_timeout": 5, "retries": {"total_max_attempts": 2}}

CLAIMED, SAME_MESSAGE, TOO_SOON = "claimed", "same_message", "too_soon"
NOT_SENT = {"error": "The issue couldn't be sent just now. Tell the reader to ask again later."}


def intro(city: str, tier: str) -> list[str]:
    """The paragraphs after the greeting of an issue a reader asked for."""
    paragraphs = [f"Here is the newsletter you requested. We look forward to seeing you on one of these "
                  f"popular {city} tours."]
    if tier == "guest":
        paragraphs.append('To get every issue, reply "subscribe".')
    return paragraphs


def utc_text(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


def wait_text(wait: timedelta) -> str:
    """A wait in words, rounded up to the hour, so a reader who asks again then isn't refused again."""
    if wait < timedelta(hours=1):
        return "in less than an hour"
    hours = math.ceil(wait.total_seconds() / 3600)
    return "in an hour" if hours == 1 else f"in {hours} hours"


def too_soon(last_sent: str, now: datetime) -> dict:
    """The refusal for an address that had an issue in the last 24 hours, with when it can ask again.

    It names no day: the code doesn't know the reader's time zone, and 24 hours after an issue sent
    in the evening is the next evening, not the next morning.
    """
    try:
        last = datetime.fromisoformat(last_sent)
        last = last if last.tzinfo else last.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        last = now
    allowed = max(last + timedelta(hours=HOURS_BETWEEN_ISSUES), now)
    return {"notSent": True, "askAgainAfter": utc_text(allowed),
            "reason": "We send each address at most one issue a day: none until 24 hours after the last one. "
                      f"This reader can ask again {wait_text(allowed - now)}."}


def day_limit(now: datetime) -> dict:
    """The refusal when the day's requested issues, for all readers together, have all gone out.

    It names no day: the code doesn't know the reader's time zone, and 00:00 UTC is the evening before
    in Boston.
    """
    day = now.astimezone(timezone.utc).date() + timedelta(days=1)
    starts_again = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
    return {"notSent": True, "askAgainAfter": utc_text(starts_again),
            "reason": "We send only so many requested issues a day, to all readers together, and they have all "
                      f"gone out. This reader can ask again {wait_text(starts_again - now)}, when the count starts "
                      "again at 00:00 UTC."}


def may_have_been_sent(error: Exception) -> bool:
    """True when the request may have reached SES with no response, so the email may have gone out.

    botocore can raise an HTTPClientError, such as ReadTimeoutError, after it sends a request. It
    raises an SSLError for a TLS error before the request leaves, and also for one while it reads
    the response (urllib3 2.8.0, connectionpool.py and response.py), so an SSLError
    counts too, as in scripts/send_newsletter.py. A TLS handshake that stalls past connect_timeout is
    reported as a ReadTimeoutError too, before the request leaves (connectionpool.py,
    _make_request), so it counts though SES has nothing. Another ConnectionError, such as
    ConnectTimeoutError, means the request never left.
    """
    try:
        from botocore.exceptions import HTTPClientError, SSLError
    except ImportError:  # the offline tests also run without botocore
        return False
    return isinstance(error, (HTTPClientError, SSLError))


def client_config(settings: Mapping[str, Any]):
    """A botocore Config of these settings. botocore adds the retry mode to the retries dict it is
    given, so it gets a copy, and the settings above stay as written."""
    from botocore.config import Config

    return Config(**copy.deepcopy(dict(settings)))


class DailyCount:
    """The issues readers asked for in each UTC day, all readers together: one item a day, by date.

    Each send is counted before it goes out. The count has a table of its own because the other
    tables are read whole: the console and send_newsletter.py scan the readers table for
    recipients, and read_newsletter scans the issues table.
    """

    def __init__(self, table_name: str = ISSUE_REQUESTS_TABLE, per_day: int = ISSUE_REQUESTS_PER_DAY, table=None):
        self.table_name = table_name
        self.per_day = per_day
        self._table = table

    def take(self, now: datetime) -> bool:
        """Counts one issue for now's UTC day. False, counting nothing, when the day has had per_day."""
        if self.per_day < 1:
            return False
        if self._table is None:
            if not self.table_name:
                logger.warning("No issue requests table is set, so requested issues aren't counted")
                return True
            import boto3

            self._table = boto3.resource("dynamodb", config=client_config(COUNT_CLIENT_CONFIG)).Table(self.table_name)
        from botocore.exceptions import ClientError

        day = now.astimezone(timezone.utc).date()
        expires = (datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
                   + timedelta(days=DAYS_UNTIL_A_COUNT_EXPIRES))
        try:
            # One conditional update, so two answers at the same moment can't both take the last one.
            self._table.update_item(
                Key={"day": day.isoformat()},
                UpdateExpression="ADD #sent :one SET #expires = :expires",
                ConditionExpression="attribute_not_exists(#sent) OR #sent < :limit",
                ExpressionAttributeNames={"#sent": "issuesSent", "#expires": "expiresAt"},
                ExpressionAttributeValues={":one": 1, ":limit": self.per_day, ":expires": int(expires.timestamp())},
            )
        except ClientError as error:
            if error.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return False
            raise
        return True


class IssueSender:
    """Renders an issue for one reader and sends it to their own address."""

    def __init__(self, readers, from_address: str = FROM_ADDRESS, configuration_set: str = CONFIGURATION_SET,
                 client=None, issues_dir: pathlib.Path | None = None, counts: DailyCount | None = None):
        self.readers = readers
        self.from_address = from_address
        self.configuration_set = configuration_set
        self.issues_dir = issues_dir or newsletter.ISSUES_DIR
        self.counts = counts or DailyCount()
        self._client = client

    def packaged(self) -> set[str]:
        """The issues whose folders are packaged with the agent."""
        if not self.issues_dir.is_dir():
            return set()
        return {path.name for path in self.issues_dir.iterdir() if (path / "issue.json").is_file()}

    def send(self, reader: Mapping[str, Any], tier: str, issue_id: str, tour_items: list[dict],
             message_id: str, now: datetime, *, out_of_time: Callable[[], dict | None] | None = None) -> dict:
        """Sends the issue to reader["email"]. The result is what the model reads.

        out_of_time, when given, returns None, or the result to give the model when less than
        inbound.ISSUE_SECONDS is left before the answer's deadline. It is called just before SES
        gets the email: a result then is returned as it is. It is called again before a second try
        of a send SES refused as throttled: a result then ends the send with NOT_SENT. Either way
        the claim is given back. The harness tools function passes none.
        """
        if not self.from_address or not self.configuration_set:
            return {"error": "Sending an issue by email isn't set up. Tell the reader a member of the team can help."}
        if reader.get("optedOut"):
            return {"notSent": True, "reason": "This reader asked for no more newsletters. They can reply "
                                               "\"subscribe\" to get them again."}
        # The model's issueId names a folder only if it is one of the packaged issues.
        if issue_id not in self.packaged():
            return {"error": f"Issue {issue_id!r} can't be sent by email. Call read_newsletter to list the issues."}

        address = reader["email"]
        claim, last_sent = self.readers.claim_issue(address, issue_id, message_id, now,
                                                    since=now - timedelta(hours=HOURS_BETWEEN_ISSUES))
        if claim == SAME_MESSAGE:
            # Either a second call in one answer, or an email delivered twice. The first send may have
            # had no response from SES, so this one doesn't say the issue was sent.
            return {"alreadyRequested": True, "issueId": issue_id,
                    "reason": "This issue was already requested in this email, so it isn't sent again. It may be "
                              "on its way: tell the reader it should arrive soon, and that if it doesn't, they can "
                              "ask again in 24 hours."}
        if claim == TOO_SOON:
            return too_soon(last_sent, now)
        # From here the reader's 24 hours have started. Each way out that sends nothing gives them back.
        try:
            issue = newsletter.load_issue(issue_id, self.issues_dir)
            email = newsletter.render(issue, reader.get("firstName") or "there", tour_items,
                                      tier="member" if tier == "member" else "subscriber",
                                      intro=intro(issue["city"], tier))
            if len(email["html"].encode("utf-8")) > newsletter.MAX_HTML_BYTES:
                raise ValueError(f"Issue {issue_id} is over {newsletter.MAX_HTML_BYTES} bytes of HTML.")
            request = newsletter.email_request(email, address, f"{newsletter.COMPANY} <{self.from_address}>",
                                               self.configuration_set)
            # Counted after the claim, so a request refused as too soon never uses up the day's limit. A
            # send not made after this, for lack of time, because SES refused it or because its request
            # never left (IssueSender.failed), still uses the day's count, which only makes the limit
            # stricter.
            counted = self.counts.take(now)
        except Exception:  # noqa: BLE001 - the reader still gets an answer
            logger.exception("Could not prepare issue %s for message %s", issue_id, message_id)
            self.readers.release_issue(address, message_id)
            return dict(NOT_SENT)
        if not counted:
            logger.warning("Issue %s for message %s not sent: the day's %s requested issues have gone out",
                           issue_id, message_id, self.counts.per_day)
            self.readers.release_issue(address, message_id)
            return day_limit(now)
        # The claim and the count can be slow, so the time left is checked again here.
        refusal = out_of_time() if out_of_time else None
        if refusal:
            logger.warning("Issue %s for message %s not sent: too little time left to answer", issue_id, message_id)
            self.readers.release_issue(address, message_id)
            return refusal

        failure = None
        try:
            retry_if_throttled(lambda: self.ses().send_email(**request),
                               may_retry=(lambda: not out_of_time()) if out_of_time else None)
        except Exception as error:  # noqa: BLE001 - the reader still gets an answer
            failure = error
        # Handled outside the except clause, so an error from release_issue doesn't carry SES's
        # message into the traceback inbound.handle logs.
        if failure is not None:
            return self.failed(failure, address, issue_id, message_id)
        logger.info("Sent issue %s for message %s (%s)", issue_id, message_id, tier)
        return {"sent": True, "issueId": issue_id, "title": issue["title"], "city": issue["city"],
                "to": "the reader's own address, as a separate email"}

    def ses(self):
        if self._client is None:
            import boto3

            self._client = boto3.client("sesv2", config=client_config(SES_CLIENT_CONFIG))
        return self._client

    def failed(self, error: Exception, address: str, issue_id: str, message_id: str) -> dict:
        """The result of a send that raised. Only the error's code or type is logged, because SES's
        message can name the recipient: "Email address is not verified. The following identities
        failed the check in region AP-SOUTHEAST-1: user@example.com." (AWS re:Post, "How do I
        integrate Amazon SES with an Amazon Cognito user pool?")."""
        if may_have_been_sent(error):
            # The claim stays, so a second copy can't go out within the 24 hours.
            logger.error("Issue %s for message %s may have been sent: SES gave no response (%s)",
                         issue_id, message_id, type(error).__name__)
            return {"notConfirmed": True, "issueId": issue_id,
                    "reason": "SES didn't confirm the send, so the issue may be on its way. Tell the reader it "
                              "should arrive soon, and that if it doesn't, they can ask again in 24 hours."}
        logger.error("Could not send issue %s for message %s: %s", issue_id, message_id,
                     error_code(error) or type(error).__name__)
        # SES refused it or it never left, so the reader can ask again at once.
        self.readers.release_issue(address, message_id)
        return dict(NOT_SENT)
