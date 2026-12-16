# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""The messages table: one item per email, keyed by the sender's address and the message ID.

An email is a complaint or a follow-up to one. A follow-up's ComplaintId is the MessageId of the
complaint it belongs to. Response is the JSON the Reply action got, returned again if the same
email is delivered twice.

A sender's handovers and answers for a day are counted in items of their own, whose MessageId
starts with "#" and holds the message IDs it counted. history() leaves those items out. The
account's answers are counted under the Sender ACCOUNT.
"""
from __future__ import annotations

import os
import time
from decimal import Decimal

MESSAGES_TABLE = os.environ.get("MESSAGES_TABLE", "")
TTL_DAYS = int(os.environ.get("TTL_DAYS", "180"))
MAX_HISTORY_ITEMS = 200
# Unverified: that no message ID starts with "#". No public page gives the format of SES's.
COUNTER_PREFIX = "#"
COUNTER_TTL_SECONDS = 2 * 24 * 3600
NO_SENDER = "<no single sender>"
# Not an email address, so no sender's history includes it.
ACCOUNT = "#account"


def handover_counter_key(sender: str, day: str, authenticated: bool = True) -> dict:
    """The key of the item that counts a sender's handovers on a UTC day (YYYY-MM-DD)."""
    kind = "handovers" if authenticated else "handovers-unauthenticated"
    return {"Sender": sender or NO_SENDER, "MessageId": f"{COUNTER_PREFIX}{kind}#{day}"}


def answer_counter_key(sender: str, day: str) -> dict:
    """The key of the item that counts the emails the AI worked on for a sender, or for ACCOUNT, on a
    UTC day."""
    return {"Sender": sender or NO_SENDER, "MessageId": f"{COUNTER_PREFIX}answers#{day}"}


class ComplaintsStore:
    def __init__(self, table=None):
        self._table = table

    @property
    def table(self):
        if self._table is None:
            import boto3

            self._table = boto3.resource("dynamodb").Table(MESSAGES_TABLE)
        return self._table

    def get(self, sender: str, message_id: str) -> dict | None:
        return self.table.get_item(Key={"Sender": sender, "MessageId": message_id}).get("Item")

    def history(self, sender: str) -> list[dict]:
        """Every stored email from this sender, oldest first."""
        from boto3.dynamodb.conditions import Key

        items, start = [], None
        while len(items) < MAX_HISTORY_ITEMS:
            page = self.table.query(KeyConditionExpression=Key("Sender").eq(sender),
                                    **({"ExclusiveStartKey": start} if start else {}))
            items += page.get("Items", [])
            start = page.get("LastEvaluatedKey")
            if not start:
                break
        emails = [item for item in items if not str(item.get("MessageId", "")).startswith(COUNTER_PREFIX)]
        return sorted(emails, key=lambda item: item.get("ReceivedAt", ""))

    def save(self, item: dict) -> None:
        item = {key: _storable(value) for key, value in item.items() if value is not None}
        item["ExpiresAt"] = int(time.time()) + TTL_DAYS * 24 * 3600
        self.table.put_item(Item=item)

    def reserve_handover(self, sender: str, day: str, message_id: str, limit: int, *,
                         authenticated: bool = True) -> bool:
        """Counts one handover for the sender on this UTC day. False once the sender has had `limit`.

        A message ID already counted returns True and counts nothing, so an email the Reply action
        delivers twice is handed over once by Amazon Connect's ClientToken, and counted once here.
        """
        return self._reserve(handover_counter_key(sender, day, authenticated), message_id, limit, "Handovers")

    def reserve_answer(self, sender: str, day: str, message_id: str, limit: int) -> bool:
        """Counts one email the AI works on, for the sender or for ACCOUNT, on this UTC day. False once
        there have been `limit`. A message ID already counted returns True and counts nothing."""
        return self._reserve(answer_counter_key(sender, day), message_id, limit, "Answers")

    def _reserve(self, key: dict, message_id: str, limit: int, counter: str) -> bool:
        from botocore.exceptions import ClientError

        try:
            self.table.update_item(
                Key=key,
                UpdateExpression=f"ADD {counter} :one, MessageIds :ids SET ExpiresAt = :expires",
                ConditionExpression=(f"attribute_not_exists({counter}) OR "
                                     f"({counter} < :limit AND NOT contains(MessageIds, :id))"),
                ExpressionAttributeValues={":one": 1, ":ids": {message_id}, ":id": message_id, ":limit": limit,
                                           ":expires": int(time.time()) + COUNTER_TTL_SECONDS},
                ReturnValuesOnConditionCheckFailure="ALL_OLD")
            return True
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise
            # The item comes back in DynamoDB's own format here: {"MessageIds": {"SS": [...]}}.
            counted = (error.response.get("Item") or {}).get("MessageIds") or {}
            return message_id in (counted.get("SS", []) if isinstance(counted, dict) else counted)


def _storable(value):
    # The DynamoDB resource API refuses Python floats.
    if isinstance(value, float):
        return Decimal(str(value))
    if isinstance(value, list):
        return [_storable(v) for v in value]
    if isinstance(value, dict):
        return {k: _storable(v) for k, v in value.items()}
    return value
