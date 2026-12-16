# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""The record of credits given: one item per order, in the credits table.

A conditional write makes "one credit per order" hold however many runtime sessions answer at once.
The item keeps the SES message ID of the email that got the credit, so the same email delivered
again gets the same credit back instead of "already credited".
"""
from __future__ import annotations

import os
import threading
import time

CREDITS_TABLE = os.environ.get("CREDITS_TABLE", "")


class CreditLedger:
    def __init__(self, table=None):
        self._table = table

    @property
    def table(self):
        if self._table is None:
            import boto3

            self._table = boto3.resource("dynamodb").Table(CREDITS_TABLE)
        return self._table

    def record(self, order_id: str, entry: dict) -> dict:
        """Writes the credit if the order has none, and returns the order's credit either way."""
        from botocore.exceptions import ClientError

        item = {"OrderId": order_id, **entry, "RecordedAt": int(time.time())}
        try:
            self.table.put_item(Item=item, ConditionExpression="attribute_not_exists(OrderId)")
            return item
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise
        return self.table.get_item(Key={"OrderId": order_id}, ConsistentRead=True).get("Item") or {}


class MemoryLedger:
    """The same, in memory, for the tests and the local console."""

    def __init__(self):
        self.items: dict[str, dict] = {}
        self._lock = threading.Lock()

    def record(self, order_id: str, entry: dict) -> dict:
        with self._lock:
            return dict(self.items.setdefault(order_id, {"OrderId": order_id, **entry}))
