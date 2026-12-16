# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""What agent/tours.py's DynamoStore sends to DynamoDB, captured before signing. No AWS call.

Usage, from the City_Tours_Newsletter_sample folder:
    python3 -I -m unittest discover -s tests

The other tests use an in-memory store, so they cannot see the wire format. These need boto3,
and are skipped without it.
"""

import json
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import fakes  # noqa: E402

try:
    import boto3
except ImportError:  # the other tests need only Python
    boto3 = None

BOOKING = {"bookingId": "BK-1A2B3C4D5E", "readerId": "rd-ann", "tier": "subscriber", "tourId": "market-food-walk-boston",
           "city": "Boston", "timeZone": "America/New_York", "startsAt": "2026-11-28T10:00", "partySize": 2,
           "totalUsd": "158.00", "discountPercent": 0, "status": "CONFIRMED", "bookedAt": "2026-11-22T03:36",
           "messageId": "<m1@example.com>"}


class Captured(Exception):
    """Raised before signing, so the request never leaves."""


@unittest.skipIf(boto3 is None, "boto3 is not installed")
class DynamoWireTest(unittest.TestCase):
    def setUp(self):
        import os

        os.environ.update(TOURS_TABLE="tours", DEPARTURES_TABLE="departures", BOOKINGS_TABLE="bookings")
        tours = fakes.load("tours", fakes.ROOT / "agent" / "tours.py")
        session = fakes.offline_session()
        self.store = tours.DynamoStore(resource=session.resource("dynamodb"), client=session.client("dynamodb"))
        self.sent = []

        def capture(request, **_kwargs):
            self.sent.append(json.loads(request.body))
            raise Captured()

        self.store._client.meta.events.register("before-sign.dynamodb.*", capture)

    def items(self, call):
        with self.assertRaises(Captured):
            call()
        return self.sent[-1]["TransactItems"]

    def test_a_booking_sends_numbers_as_numbers(self):
        put, update = self.items(lambda: self.store.reserve(BOOKING))
        self.assertEqual(put["Put"]["Item"]["partySize"], {"N": "2"})
        self.assertEqual(put["Put"]["Item"]["totalUsd"], {"S": "158.00"})
        self.assertEqual(put["Put"]["ExpressionAttributeValues"], {":cancelled": {"S": "CANCELLED"}})
        self.assertEqual(update["Update"]["ExpressionAttributeValues"], {":seats": {"N": "2"}})
        self.assertEqual(update["Update"]["Key"], {"tourId": {"S": "market-food-walk-boston"},
                                                   "startsAt": {"S": "2026-11-28T10:00"}})

    def test_a_cancellation_sends_strings_and_numbers_as_themselves(self):
        booking, seats = self.items(lambda: self.store.release(BOOKING, "rd-ann", "2026-11-22T04:00"))
        self.assertEqual(booking["Update"]["ExpressionAttributeValues"][":me"], {"S": "rd-ann"})
        self.assertEqual(booking["Update"]["Key"], {"bookingId": {"S": "BK-1A2B3C4D5E"}})
        self.assertEqual(seats["Update"]["ExpressionAttributeValues"], {":seats": {"N": "2"}})


if __name__ == "__main__":
    unittest.main()
