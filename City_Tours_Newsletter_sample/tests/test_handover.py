# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Offline tests of the handover email in agent/inbound.py, which tells a person a reader needs them.

Usage, from the City_Tours_Newsletter_sample folder:
    python3 -I -m unittest discover -s tests

tests/test_inbound.py covers when a reader is handed over. These cover what the email says, and the
SES client it is sent with. The client's tests need boto3, are skipped without it, and stop each
request before it is sent.
"""

import json
import logging
import os
import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import fakes  # noqa: E402

try:
    import boto3
    from botocore.awsrequest import AWSResponse
    from botocore.exceptions import ReadTimeoutError
except ImportError:  # the other tests need only Python
    boto3 = None

os.environ.update({"READERS_TABLE": "readers", "CONTACT_EMAIL": "hello@example.com"})
inbound = fakes.load("inbound", fakes.ROOT / "agent" / "inbound.py")
inbound.logger.setLevel(logging.CRITICAL)

ANN = {"email": "ann@example.com", "readerId": "rd-0123456789abcdef", "tier": "member", "firstName": "Ann",
       "newsletter": True, "optedOut": False}


class Refused(Exception):
    """An SES error response, as botocore's ClientError carries it."""

    def __init__(self, code, message):
        super().__init__(f"An error occurred ({code}) when calling the SendEmail operation: {message}")
        self.response = {"Error": {"Code": code, "Message": message}}


class Body:
    """A canned response body, read the way botocore reads one from the connection."""

    def __init__(self, data):
        self.data = data

    def stream(self, **_kwargs):
        yield self.data


class HandoverEmailTest(unittest.TestCase):
    def setUp(self):
        self.ses = fakes.FakeSes()
        # A handoverFrom outside the receiving subdomain, as the stack sets HANDOVER_FROM from it.
        self.handover = inbound.Handover("agents@example.com", "concierge@example.com", "team@example.com", self.ses)

    def send(self):
        return self.handover.send(reader=ANN, tier="member", request="private_quote", subject="Private driver",
                                  latest="Private driver for six?", answer="A member of the team will send a quote.",
                                  booking_ids=[], message_id="<m1@mail.example.com>", now=fakes.NOW)

    def test_the_body_names_the_address_the_reply_has_to_go_to(self):
        self.assertEqual(self.send(), "concierge@example.com")
        [email] = self.ses.sent
        body = email["Content"]["Simple"]["Body"]["Text"]["Data"]
        self.assertIn("Before you send, check that your reply is addressed to ann@example.com.", body)
        self.assertIn("Some mail apps reply to the From address instead, and the reader doesn't get that reply.",
                      body)
        self.assertNotIn("Your reply goes to their address", body)

    def test_it_comes_from_the_handover_address_with_the_reader_as_the_reply_to(self):
        self.send()
        [email] = self.ses.sent
        self.assertEqual(email["FromEmailAddress"], "AnyCompany City Tours agent <agents@example.com>")
        self.assertEqual(email["ReplyToAddresses"], ["ann@example.com"])
        # No configuration set, whose threading would replace the reader's Reply-To.
        self.assertNotIn("ConfigurationSetName", email)

    def test_a_handover_refused_as_throttled_is_sent_on_the_second_try(self):
        self.ses.errors = [Refused("TooManyRequestsException", "Maximum sending rate exceeded.")]
        with mock.patch.object(fakes.throttling.time, "sleep") as sleep:
            self.assertEqual(self.send(), "concierge@example.com")
        self.assertEqual((self.ses.attempts, len(self.ses.sent)), (2, 1))
        sleep.assert_called_once_with(fakes.throttling.WAIT_SECONDS)

    def test_a_handover_refused_for_another_reason_is_tried_once(self):
        self.ses.errors = [Refused("MessageRejected", "Email address is not verified.")]
        with mock.patch.object(fakes.throttling.time, "sleep") as sleep, self.assertRaises(Refused):
            self.send()
        self.assertEqual((self.ses.attempts, self.ses.sent), (1, []))
        sleep.assert_not_called()


@unittest.skipIf(boto3 is None, "boto3 is not installed")
class HandoverClientTest(unittest.TestCase):
    """The SES client a handover goes out with. SendEmail takes no idempotency token."""

    def test_a_handover_ses_doesnt_answer_is_tried_once_with_short_timeouts(self):
        session = fakes.offline_session()
        attempts, clients = [], []

        def time_out(request, **_kwargs):
            # Stopped before it leaves, as if SES took the request and no response came back.
            attempts.append(request.url)
            raise ReadTimeoutError(endpoint_url=request.url)

        def client(service_name, **kwargs):
            made = session.client(service_name, **kwargs)
            made.meta.events.register("before-send.sesv2.SendEmail", time_out)
            clients.append(made)
            return made

        handover = inbound.Handover("agents@example.com", "concierge@example.com", "team@example.com")
        with mock.patch.object(boto3, "client", client):
            inbound.hand_over(handover, reader=ANN, tier="member", request="private_quote", subject="Private driver",
                              latest="Private driver for six?", answer="A member of the team will send a quote.",
                              booking_ids=[], message_id="<m1@mail.example.com>", now=fakes.NOW)

        # As the issue sender's client (tests/test_issue_sender.py): one attempt, 5 and 10 seconds.
        self.assertEqual(len(attempts), 1)
        [made] = clients
        self.assertEqual((made.meta.config.connect_timeout, made.meta.config.read_timeout), (5, 10))

    def test_a_handover_ses_refuses_as_throttled_is_tried_once_more(self):
        session = fakes.offline_session()
        attempts = []

        def answer(request, **_kwargs):
            # Stopped before it leaves: the first is refused for the sending rate, the second taken.
            attempts.append(request.url)
            status, body, headers = ((429, {"message": "Maximum sending rate exceeded."},
                                      {"x-amzn-ErrorType": "TooManyRequestsException"}) if len(attempts) == 1
                                     else (200, {"MessageId": "0100019abcdef-test"}, {}))
            return AWSResponse(request.url, status, {"Content-Type": "application/json", **headers},
                               Body(json.dumps(body).encode("utf-8")))

        def client(service_name, **kwargs):
            made = session.client(service_name, **kwargs)
            made.meta.events.register("before-send.sesv2.SendEmail", answer)
            return made

        handover = inbound.Handover("agents@example.com", "concierge@example.com", "team@example.com")
        with mock.patch.object(boto3, "client", client), mock.patch.object(fakes.throttling.time, "sleep") as sleep, \
                self.assertLogs("city-tours", level="INFO") as logs:
            inbound.hand_over(handover, reader=ANN, tier="member", request="private_quote", subject="Private driver",
                              latest="Private driver for six?", answer="A member of the team will send a quote.",
                              booking_ids=[], message_id="<m1@mail.example.com>", now=fakes.NOW)

        self.assertEqual(len(attempts), 2)
        sleep.assert_called_once_with(fakes.throttling.WAIT_SECONDS)
        # The throttle is logged, by its code only.
        self.assertEqual([(record.levelname, record.getMessage()) for record in logs.records],
                         [("WARNING", "TooManyRequestsException: making the request once more"),
                          ("INFO", "Handed message <m1@mail.example.com> to the concierge")])


if __name__ == "__main__":
    unittest.main()
