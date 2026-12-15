# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Offline tests of agent/issue_sender.py: an issue a reader asks for, sent to their own address.

Usage, from the City_Tours_Newsletter_sample folder:
    python3 -I -m unittest discover -s tests

They use the issue folders in newsletter/, an in-memory readers table, an in-memory daily count and
a fake SES client. The tests of the real SES client and of the requests to DynamoDB need boto3, and
are skipped without it. They stop each request before it is sent, so no test calls AWS. Another
checks that the tests use no count table the shell names.
"""

import json
import logging
import os
import pathlib
import sys
import traceback
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import fakes  # noqa: E402

try:
    import boto3
    from botocore.awsrequest import AWSResponse
    from botocore.exceptions import ClientError, ConnectTimeoutError, ReadTimeoutError, SSLError
except ImportError:  # the other tests need only Python
    boto3 = None

os.environ.update({"READERS_TABLE": "readers", "CONTACT_EMAIL": "hello@example.com"})
inbound = fakes.load("inbound", fakes.ROOT / "agent" / "inbound.py")
issue_sender = fakes.issue_sender
# After inbound, which sets up the same logger. The failure tests log errors on purpose.
issue_sender.logger.setLevel(logging.CRITICAL)

GUEST = {"email": "bruce@example.net", "readerId": "rd-bruce", "tier": "guest", "firstName": "",
         "newsletter": False, "optedOut": False}
MEMBER = {"email": "ann@example.com", "readerId": "rd-ann", "tier": "member", "firstName": "Ann",
          "newsletter": True, "optedOut": False}
EVENING = datetime(2026, 12, 1, 20, 0, tzinfo=timezone.utc)
# What SES says when a sandbox account sends to an address it hasn't verified: it names the address.
UNVERIFIED = ("Email address is not verified. The following identities failed the check in region "
              "EU-WEST-3: bruce@example.net")


class MemoryDailyCount:
    """Stands in for issue_sender.DailyCount: at most per_day issues each UTC day."""

    def __init__(self, per_day=50):
        self.per_day = per_day
        self.days = {}

    def take(self, now):
        day = now.astimezone(timezone.utc).date().isoformat()
        if self.days.get(day, 0) >= self.per_day:
            return False
        self.days[day] = self.days.get(day, 0) + 1
        return True


class SesError(Exception):
    """An SES error response, as botocore's ClientError carries it."""

    def __init__(self, code, message):
        super().__init__(f"An error occurred ({code}) when calling the SendEmail operation: {message}")
        self.response = {"Error": {"Code": code, "Message": message}}


def throttled():
    """SES's refusal of a send over the account's sending rate."""
    return SesError("TooManyRequestsException", "Maximum sending rate exceeded.")


class Body:
    """A canned response body, read the way botocore reads one from the connection."""

    def __init__(self, data):
        self.data = data

    def stream(self, **_kwargs):
        yield self.data


def canned(request, status, body, headers=None):
    """A response to request that botocore parses as if SES had sent it."""
    return AWSResponse(request.url, status, {"Content-Type": "application/json", **(headers or {})},
                       Body(json.dumps(body).encode("utf-8")))


class SenderCase(unittest.TestCase):
    """A sender with an in-memory readers table, an in-memory daily count and a fake SES client."""

    def setUp(self):
        self.readers = fakes.MemoryReaders([GUEST, MEMBER])
        self.ses = fakes.FakeSes()
        self.sender = issue_sender.IssueSender(self.readers, from_address="city-tours@example.com",
                                               configuration_set="city-tours-threading", client=self.ses)
        self.sender.counts = MemoryDailyCount()

    def send(self, reader=GUEST, issue_id="boston-01", message_id="<m1@example.net>", now=fakes.NOW):
        current = self.readers.get(reader["email"])
        return self.sender.send(current, current["tier"], issue_id, fakes.catalog(), message_id, now)


class IssueSenderTest(SenderCase):
    def html(self, index=0):
        return self.ses.sent[index]["Content"]["Simple"]["Body"]["Html"]["Data"]

    def add_reader(self, number):
        address = f"reader{number}@example.org"
        self.readers.items[address] = {**GUEST, "email": address, "readerId": f"rd-{number}"}
        return self.readers.items[address]

    def test_the_issue_goes_to_the_readers_own_address_through_the_configuration_set(self):
        result = self.send()

        self.assertEqual(result["sent"], True)
        request = self.ses.sent[0]
        self.assertEqual(request["Destination"], {"ToAddresses": ["bruce@example.net"]})
        self.assertEqual(request["ConfigurationSetName"], "city-tours-threading")
        self.assertEqual(request["FromEmailAddress"], "AnyCompany City Tours <city-tours@example.com>")
        # SES sets the Reply-To from the configuration set, so the reply comes back to the agent.
        self.assertNotIn("ReplyToAddresses", request)
        self.assertEqual(request["Content"]["Simple"]["Subject"]["Data"],
                         "Boston by Feet, Bike, Bus, and Mostly by Tummy")
        self.assertEqual(len(request["Content"]["Simple"]["Attachments"]), 5)

    def test_a_guest_gets_the_intro_the_subscriber_version_and_how_to_subscribe(self):
        self.send()
        html = self.html()
        self.assertIn("Hello there,", html)
        self.assertIn("Here is the newsletter you requested. We look forward to seeing you on one of these "
                      "popular Boston tours.", html)
        self.assertIn("To get every issue, reply &quot;subscribe&quot;.", html)
        self.assertIn("Member Perks: join the club", html)

    def test_a_member_gets_the_member_version_without_the_subscribe_line(self):
        self.send(MEMBER, message_id="<m1@example.com>")
        html = self.html()
        self.assertIn("Hello Ann,", html)
        self.assertIn("Member Perks: they", html)
        self.assertNotIn("reply &quot;subscribe&quot;", html)

    def test_a_reader_who_opted_out_gets_nothing(self):
        self.readers.set_opted_out("bruce@example.net")
        result = self.send()
        self.assertTrue(result["notSent"])
        self.assertIn("subscribe", result["reason"])
        self.assertEqual(self.ses.sent, [])

    def test_one_issue_a_day_for_each_address(self):
        self.send(message_id="<m1@example.net>")
        second = self.send(issue_id="paris-02", message_id="<m2@example.net>", now=fakes.NOW + timedelta(hours=3))
        self.assertTrue(second["notSent"])
        self.assertEqual(len(self.ses.sent), 1)

        tomorrow = self.send(issue_id="paris-02", message_id="<m3@example.net>", now=fakes.NOW + timedelta(hours=25))
        self.assertTrue(tomorrow["sent"])
        self.assertEqual(len(self.ses.sent), 2)

    def test_a_message_delivered_twice_sends_one_issue(self):
        self.send(message_id="<m1@example.net>")
        again = self.send(message_id="<m1@example.net>")
        # The first send may have had no response from SES, so the second result doesn't say sent.
        self.assertNotIn("sent", again)
        self.assertTrue(again.get("alreadyRequested"))
        self.assertIn("may be on its way", again["reason"])
        self.assertEqual(len(self.ses.sent), 1)

    def test_a_second_issue_asked_for_in_the_same_email_is_refused_not_reported_as_sent(self):
        self.send(issue_id="boston-01", message_id="<m1@example.net>", now=EVENING)
        second = self.send(issue_id="paris-02", message_id="<m1@example.net>", now=EVENING)

        self.assertNotIn("sent", second)
        self.assertTrue(second.get("notSent"))
        self.assertIn("one issue a day", second["reason"])
        self.assertEqual(second["askAgainAfter"], "2026-12-02T20:00:00+00:00")
        self.assertEqual([email["Content"]["Simple"]["Subject"]["Data"] for email in self.ses.sent],
                         ["Boston by Feet, Bike, Bus, and Mostly by Tummy"])

    def test_the_refusal_says_when_the_reader_can_ask_again_without_naming_a_day(self):
        self.send(message_id="<m1@example.net>", now=EVENING)
        for later, wait in ((timedelta(hours=12), "in 12 hours"), (timedelta(hours=12, minutes=1), "in 12 hours"),
                            (timedelta(hours=23), "in an hour"), (timedelta(hours=23, minutes=30), "in less than an hour")):
            with self.subTest(later=later):
                refused = self.send(issue_id="paris-02", message_id="<m2@example.net>", now=EVENING + later)
                self.assertTrue(refused.get("notSent"))
                self.assertIn(f"This reader can ask again {wait}.", refused["reason"])
                self.assertNotIn("today", refused["reason"])
                self.assertNotIn("tomorrow", refused["reason"])
                self.assertEqual(refused["askAgainAfter"], "2026-12-02T20:00:00+00:00")
        self.assertTrue(self.send(issue_id="paris-02", message_id="<m3@example.net>",
                                  now=EVENING + timedelta(hours=24, seconds=1)).get("sent"))

    def test_the_day_limit_holds_however_many_addresses_ask(self):
        self.sender.counts = MemoryDailyCount(per_day=2)
        results = [self.send(self.add_reader(number), message_id=f"<m{number}@example.org>", now=EVENING)
                   for number in range(3)]

        self.assertEqual([result.get("sent", False) for result in results], [True, True, False])
        self.assertTrue(results[2].get("notSent"))
        self.assertIn("This reader can ask again in 4 hours, when the count starts again at 00:00 UTC.",
                      results[2]["reason"])
        self.assertEqual(results[2]["askAgainAfter"], "2026-12-02T00:00:00+00:00")
        self.assertEqual(len(self.ses.sent), 2)

    def test_the_day_limit_refusal_says_when_to_ask_again_without_naming_a_day(self):
        self.sender.counts = MemoryDailyCount(per_day=0)
        # 21:00 on Tuesday in Boston is 02:00 on Wednesday in UTC. The count starts again at 19:00 on
        # Wednesday in Boston, so "tomorrow" would send the reader back too early.
        boston_evening = datetime(2026, 12, 1, 21, 0, tzinfo=fakes.BOSTON)
        for now, wait, after in ((boston_evening, "in 22 hours", "2026-12-03T00:00:00+00:00"),
                                 (EVENING, "in 4 hours", "2026-12-02T00:00:00+00:00"),
                                 (EVENING + timedelta(hours=3, minutes=30), "in less than an hour",
                                  "2026-12-02T00:00:00+00:00")):
            with self.subTest(now=now):
                refused = self.send(message_id="<m1@example.net>", now=now)
                self.assertTrue(refused.get("notSent"))
                self.assertIn(f"This reader can ask again {wait}, when the count starts again at 00:00 UTC.",
                              refused["reason"])
                self.assertNotIn("today", refused["reason"].lower())
                self.assertNotIn("tomorrow", refused["reason"].lower())
                self.assertEqual(refused["askAgainAfter"], after)
        self.assertEqual(self.ses.sent, [])

    def test_a_request_refused_by_the_day_limit_leaves_the_readers_own_limit_free(self):
        self.sender.counts = MemoryDailyCount(per_day=1)
        first, refused = self.add_reader(1), self.add_reader(2)
        self.send(first, message_id="<m1@example.org>", now=EVENING)
        self.assertTrue(self.send(refused, message_id="<m2@example.org>", now=EVENING).get("notSent"))
        self.assertNotIn("lastIssueSentAt", self.readers.get(refused["email"]))

        # The count starts again at 00:00 UTC, four hours later, not 24 hours after the refusal.
        result = self.send(refused, message_id="<m3@example.org>", now=EVENING + timedelta(hours=4))
        self.assertTrue(result.get("sent"))

    def test_a_request_refused_as_too_soon_doesnt_use_up_the_day_limit(self):
        self.sender.counts = MemoryDailyCount(per_day=2)
        self.send(message_id="<m1@example.net>", now=EVENING)
        self.assertTrue(self.send(issue_id="paris-02", message_id="<m2@example.net>", now=EVENING).get("notSent"))
        self.assertTrue(self.send(MEMBER, message_id="<m1@example.com>", now=EVENING).get("sent"))
        self.assertEqual(self.sender.counts.days, {"2026-12-01": 2})

    def test_a_failed_send_lets_the_reader_ask_again(self):
        self.sender._client = fakes.FakeSes(error=RuntimeError("SES is down"))
        failed = self.send(message_id="<m1@example.net>")
        self.assertIn("error", failed)
        self.assertNotIn("lastIssueSentAt", self.readers.get("bruce@example.net"))

        self.sender._client = self.ses
        self.assertTrue(self.send(message_id="<m2@example.net>")["sent"])

    def test_a_send_refused_as_throttled_is_tried_once_more_after_a_wait(self):
        # Each code agent/throttling.py retries: two that SendEmail declares, and the one the SES
        # Developer Guide names for a send over the account's sending limits.
        for code in ("TooManyRequestsException", "LimitExceededException", "ThrottlingException"):
            with self.subTest(code=code):
                self.setUp()
                self.ses.errors = [SesError(code, "Maximum sending rate exceeded.")]
                with mock.patch.object(fakes.throttling.time, "sleep") as sleep:
                    result = self.send(message_id="<m1@example.net>", now=EVENING)

                self.assertTrue(result.get("sent"), result)
                self.assertEqual((self.ses.attempts, len(self.ses.sent)), (2, 1))
                sleep.assert_called_once_with(fakes.throttling.WAIT_SECONDS)

    def test_a_send_refused_as_throttled_twice_isnt_tried_a_third_time(self):
        self.ses.errors = [throttled(), throttled()]
        with mock.patch.object(fakes.throttling.time, "sleep"):
            result = self.send(message_id="<m1@example.net>", now=EVENING)

        self.assertIn("error", result)
        self.assertEqual(self.ses.attempts, 2)
        self.assertNotIn("lastIssueSentAt", self.readers.get("bruce@example.net"))

    def test_a_send_refused_for_another_reason_isnt_tried_again(self):
        self.ses.errors = [SesError("MessageRejected", UNVERIFIED)]
        with mock.patch.object(fakes.throttling.time, "sleep") as sleep:
            self.assertIn("error", self.send(message_id="<m1@example.net>", now=EVENING))
        self.assertEqual(self.ses.attempts, 1)
        sleep.assert_not_called()

    def send_with(self, out_of_time):
        current = self.readers.get("bruce@example.net")
        return self.sender.send(current, current["tier"], "boston-01", fakes.catalog(), "<m1@example.net>", EVENING,
                                out_of_time=out_of_time)

    def test_with_too_little_time_left_after_the_claim_and_the_count_the_claim_is_given_back(self):
        no_time, asked = {"notSent": True, "reason": "There wasn't time."}, []

        def out_of_time():
            asked.append((dict(self.sender.counts.days), self.readers.get("bruce@example.net").get("lastIssueId")))
            return dict(no_time)

        self.assertEqual(self.send_with(out_of_time), no_time)
        # Asked once, after the reader's claim and the day's count, and nothing went to SES.
        self.assertEqual(asked, [({"2026-12-01": 1}, "boston-01")])
        self.assertEqual(self.ses.attempts, 0)
        self.assertNotIn("lastIssueSentAt", self.readers.get("bruce@example.net"))
        # The day's count stays taken, which only makes the limit stricter.
        self.assertEqual(self.sender.counts.days, {"2026-12-01": 1})

    def test_a_throttled_send_is_tried_again_only_if_there_is_still_time_after_the_wait(self):
        # out_of_time as inbound.answer_reader's: a refusal with less than ISSUE_SECONDS left. The wait
        # moves the clock on by its length, so with 30.5 seconds left only a check made after it refuses.
        deadline = 100.0
        for left, attempts, sent in ((31.5, 2, True), (30.5, 1, False)):
            with self.subTest(left=left):
                self.setUp()
                self.ses.errors = [throttled()]
                now = [deadline - left]

                def wait(seconds):
                    now[0] += seconds

                def out_of_time():
                    return dict(inbound.NO_TIME_FOR_ISSUE) if deadline - now[0] < inbound.ISSUE_SECONDS else None

                with mock.patch.object(fakes.throttling.time, "sleep", side_effect=wait) as sleep:
                    result = self.send_with(out_of_time)

                sleep.assert_called_once_with(fakes.throttling.WAIT_SECONDS)
                self.assertEqual((bool(result.get("sent")), self.ses.attempts), (sent, attempts), result)
                if not sent:
                    # The refusal before a second try ends the send as one SES refused.
                    self.assertEqual(result, issue_sender.NOT_SENT)
                    self.assertNotIn("lastIssueSentAt", self.readers.get("bruce@example.net"))

    def test_a_count_that_fails_gives_the_reader_their_24_hours_back(self):
        class FailingCount:
            per_day = 50

            def take(self, now):
                raise RuntimeError("ProvisionedThroughputExceededException")

        self.sender.counts = FailingCount()
        self.assertIn("error", self.send(message_id="<m1@example.net>", now=EVENING))
        self.assertNotIn("lastIssueSentAt", self.readers.get("bruce@example.net"))
        self.assertEqual(self.ses.sent, [])

    def test_an_issue_that_cant_be_rendered_gives_the_reader_their_24_hours_back(self):
        with mock.patch.object(issue_sender.newsletter, "render", side_effect=ValueError("no such tour")):
            self.assertIn("error", self.send(message_id="<m1@example.net>", now=EVENING))
        self.assertNotIn("lastIssueSentAt", self.readers.get("bruce@example.net"))
        self.assertEqual(self.ses.sent, [])

    def test_a_failed_send_logs_the_ses_error_code_and_not_its_message(self):
        self.sender._client = fakes.FakeSes(error=SesError("MessageRejected", UNVERIFIED))
        with self.assertLogs("city-tours", level="INFO") as logs:
            failed = self.send(message_id="<m1@example.net>")

        self.assertIn("error", failed)
        self.assertTrue(any("MessageRejected" in line for line in logs.output), logs.output)
        self.assertFalse([line for line in logs.output if "bruce@example.net" in line])
        self.assertEqual([record.exc_info for record in logs.records if record.exc_info], [])

    def test_an_error_after_a_failed_send_carries_no_ses_message(self):
        self.sender._client = fakes.FakeSes(error=SesError("MessageRejected", UNVERIFIED))
        with mock.patch.object(self.readers, "release_issue", side_effect=RuntimeError("readers table unavailable")):
            with self.assertRaises(RuntimeError) as raised:
                self.send(message_id="<m1@example.net>")
        # inbound.handle logs this traceback, so it must not name the reader.
        error = raised.exception
        self.assertNotIn("bruce@example.net", "".join(traceback.format_exception(type(error), error, error.__traceback__)))

    def test_only_a_packaged_issue_folder_can_be_sent(self):
        for issue_id in ("boston-99", "../scripts", "", "boston-01/images"):
            with self.subTest(issue_id=issue_id):
                self.assertIn("error", self.send(issue_id=issue_id))
        self.assertEqual(self.ses.sent, [])
        self.assertNotIn("lastIssueSentAt", self.readers.get("bruce@example.net"))

    def test_without_a_from_address_or_configuration_set_nothing_is_sent(self):
        for sender in (issue_sender.IssueSender(self.readers, from_address="", configuration_set="c", client=self.ses),
                       issue_sender.IssueSender(self.readers, from_address="a@example.com", configuration_set="",
                                                client=self.ses)):
            self.sender = sender
            self.assertIn("error", self.send())
        self.assertEqual(self.ses.sent, [])


@unittest.skipIf(boto3 is None, "boto3 is not installed")
class SesTimeoutTest(SenderCase):
    """A send that may or may not have reached SES. SendEmail takes no idempotency token."""

    def test_a_send_that_times_out_keeps_the_readers_issue_for_the_day(self):
        self.sender._client = fakes.FakeSes(error=ReadTimeoutError(endpoint_url="https://email.eu-west-3.amazonaws.com"))
        result = self.send(message_id="<m1@example.net>", now=EVENING)

        self.assertTrue(result.get("notConfirmed"), result)
        self.assertIn("may be on its way", result["reason"])
        self.assertEqual(self.readers.get("bruce@example.net")["lastIssueMessageId"], "<m1@example.net>")
        # SES may have sent it, so another email the same evening gets no second copy.
        self.sender._client = self.ses
        self.assertTrue(self.send(message_id="<m2@example.net>", now=EVENING + timedelta(hours=1)).get("notSent"))
        self.assertEqual(self.ses.sent, [])

    def test_a_tls_error_while_the_answer_is_read_keeps_the_readers_issue_for_the_day(self):
        # botocore 1.44.12 raises this when the server reads the whole SendEmail request and
        # answers with a broken TLS record.
        self.sender._client = fakes.FakeSes(error=SSLError(
            endpoint_url="https://email.eu-west-3.amazonaws.com/v2/email/outbound-emails",
            error="[SSL] record layer failure (_ssl.c:2580)"))
        result = self.send(message_id="<m1@example.net>", now=EVENING)

        self.assertTrue(result.get("notConfirmed"), result)
        self.assertEqual(self.readers.get("bruce@example.net")["lastIssueMessageId"], "<m1@example.net>")
        # SES may have sent it, so another email the same evening gets no second copy.
        self.sender._client = self.ses
        self.assertTrue(self.send(message_id="<m2@example.net>", now=EVENING + timedelta(hours=1)).get("notSent"))
        self.assertEqual(self.ses.sent, [])

    def test_a_connection_that_never_opened_lets_the_reader_ask_again(self):
        self.sender._client = fakes.FakeSes(error=ConnectTimeoutError(endpoint_url="https://email.eu-west-3.amazonaws.com"))
        self.assertIn("error", self.send(message_id="<m1@example.net>", now=EVENING))
        self.assertNotIn("lastIssueSentAt", self.readers.get("bruce@example.net"))

    def test_asking_again_in_the_same_email_after_no_response_doesnt_say_the_issue_was_sent(self):
        self.sender._client = fakes.FakeSes(error=ReadTimeoutError(endpoint_url="https://email.eu-west-3.amazonaws.com"))
        self.assertTrue(self.send(message_id="<m1@example.net>", now=EVENING).get("notConfirmed"))

        again = self.send(message_id="<m1@example.net>", now=EVENING)
        self.assertNotIn("sent", again)
        self.assertTrue(again.get("alreadyRequested"), again)
        self.assertIn("may be on its way", again["reason"])
        self.assertEqual(self.sender._client.attempts, 1)

    def client_factory(self, attempts, respond=None):
        """boto3.client, with test credentials, and every SendEmail stopped before it leaves: by a read
        timeout, or answered by respond(request, attempt), where attempt counts from 1."""
        session = fakes.offline_session()

        def stop(request, **_kwargs):
            attempts.append(request.url)
            if respond:
                return respond(request, len(attempts))
            raise ReadTimeoutError(endpoint_url=request.url)

        def client(service_name, **kwargs):
            made = session.client(service_name, **kwargs)
            made.meta.events.register("before-send.sesv2.SendEmail", stop)
            self.clients.append(made)
            return made

        return client

    def test_the_ses_client_tries_a_throttled_send_once_more(self):
        def respond(request, attempt):
            if attempt == 1:
                return canned(request, 429, {"message": "Maximum sending rate exceeded."},
                              {"x-amzn-ErrorType": "TooManyRequestsException"})
            return canned(request, 200, {"MessageId": "0100019abcdef-test"})

        attempts, self.clients = [], []
        self.sender._client = None
        with mock.patch.object(boto3, "client", self.client_factory(attempts, respond)), \
                mock.patch.object(fakes.throttling.time, "sleep") as sleep:
            result = self.send(message_id="<m1@example.net>", now=EVENING)

        self.assertTrue(result.get("sent"), result)
        self.assertEqual(len(attempts), 2)
        sleep.assert_called_once_with(fakes.throttling.WAIT_SECONDS)

    def test_the_ses_client_tries_a_send_once_with_short_timeouts(self):
        attempts, self.clients = [], []
        self.sender._client = None
        with mock.patch.object(boto3, "client", self.client_factory(attempts)):
            result = self.send(message_id="<m1@example.net>", now=EVENING)

        self.assertEqual(len(attempts), 1)
        self.assertTrue(result.get("notConfirmed"), result)
        [client] = self.clients
        self.assertEqual((client.meta.config.connect_timeout, client.meta.config.read_timeout), (5, 10))


@unittest.skipIf(boto3 is None, "boto3 is not installed")
class ClaimInTheTableTest(unittest.TestCase):
    """inbound.ReadersStore.claim_issue after DynamoDB refuses the conditional update."""

    class RefusingTable:
        def __init__(self, item):
            self.item = item

        def update_item(self, **_kwargs):
            raise ClientError({"Error": {"Code": "ConditionalCheckFailedException", "Message": "refused"}}, "UpdateItem")

        def get_item(self, **_kwargs):
            return {"Item": dict(self.item)}

    def setUp(self):
        self.store = inbound.ReadersStore(table=self.RefusingTable({
            "email": "bruce@example.net", "lastIssueSentAt": "2026-12-01T20:00:00+00:00", "lastIssueId": "boston-01",
            "lastIssueMessageId": "<m1@example.net>"}))

    def claim(self, issue_id, message_id):
        return self.store.claim_issue("bruce@example.net", issue_id, message_id, EVENING, since=EVENING - timedelta(hours=24))

    def test_the_same_issue_for_the_same_message_is_a_redelivery(self):
        self.assertEqual(self.claim("boston-01", "<m1@example.net>"), ("same_message", "2026-12-01T20:00:00+00:00"))

    def test_another_issue_for_the_same_message_is_too_soon(self):
        self.assertEqual(self.claim("paris-02", "<m1@example.net>"), ("too_soon", "2026-12-01T20:00:00+00:00"))

    def test_another_message_is_too_soon(self):
        self.assertEqual(self.claim("boston-01", "<m2@example.net>"), ("too_soon", "2026-12-01T20:00:00+00:00"))


@unittest.skipIf(boto3 is None, "boto3 is not installed")
class DailyCountTest(unittest.TestCase):
    """What issue_sender.DailyCount sends to DynamoDB, captured before signing, and what it makes of the answer."""

    class Captured(Exception):
        """Raised before signing, so the request never leaves."""

    def captured(self, now, per_day=50):
        session = fakes.offline_session()
        table = session.resource("dynamodb").Table("issue-requests")
        sent = []

        def capture(request, **_kwargs):
            sent.append(json.loads(request.body))
            raise self.Captured()

        table.meta.client.meta.events.register("before-sign.dynamodb.UpdateItem", capture)
        with self.assertRaises(self.Captured):
            issue_sender.DailyCount(per_day=per_day, table=table).take(now)
        return sent[-1]

    def test_one_conditional_update_counts_the_utc_day_and_sets_its_expiry(self):
        request = self.captured(fakes.NOW)
        self.assertEqual(request["TableName"], "issue-requests")
        self.assertEqual(request["Key"], {"day": {"S": "2026-11-20"}})
        self.assertEqual(request["UpdateExpression"], "ADD #sent :one SET #expires = :expires")
        self.assertEqual(request["ConditionExpression"], "attribute_not_exists(#sent) OR #sent < :limit")
        self.assertEqual(request["ExpressionAttributeNames"], {"#sent": "issuesSent", "#expires": "expiresAt"})
        # The time to live is a number of seconds: 2026-11-22T00:00:00Z.
        self.assertEqual(request["ExpressionAttributeValues"],
                         {":one": {"N": "1"}, ":limit": {"N": "50"}, ":expires": {"N": "1795305600"}})

    def test_the_day_is_the_utc_day(self):
        # 20:00 in Boston is 01:00 the next day in UTC.
        request = self.captured(fakes.NOW.replace(hour=20))
        self.assertEqual(request["Key"], {"day": {"S": "2026-11-21"}})
        self.assertEqual(request["ExpressionAttributeValues"][":expires"], {"N": "1795392000"})

    def test_a_refused_update_means_the_day_is_full_and_other_errors_are_raised(self):
        table = mock.Mock()
        table.update_item.side_effect = ClientError(
            {"Error": {"Code": "ConditionalCheckFailedException", "Message": "refused"}}, "UpdateItem")
        self.assertFalse(issue_sender.DailyCount(table=table).take(fakes.NOW))

        table.update_item.side_effect = ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}},
                                                    "UpdateItem")
        with self.assertRaises(ClientError):
            issue_sender.DailyCount(table=table).take(fakes.NOW)

    def test_without_a_table_nothing_is_counted_and_nothing_is_called(self):
        with mock.patch.object(boto3, "resource", side_effect=AssertionError("no AWS call")):
            self.assertTrue(issue_sender.DailyCount(table_name="").take(fakes.NOW))
            self.assertFalse(issue_sender.DailyCount(table_name="issue-requests", per_day=0).take(fakes.NOW))

    def test_the_count_tries_at_most_twice_with_short_timeouts(self):
        session = fakes.offline_session()
        made = []

        def stop(**_kwargs):
            raise self.Captured()

        def resource(service_name, **kwargs):
            made.append(session.resource(service_name, **kwargs))
            made[-1].meta.client.meta.events.register("before-sign.dynamodb.UpdateItem", stop)
            return made[-1]

        with mock.patch.object(boto3, "resource", resource), self.assertRaises(self.Captured):
            issue_sender.DailyCount(table_name="issue-requests").take(fakes.NOW)
        config = made[0].meta.client.meta.config
        self.assertEqual((config.connect_timeout, config.read_timeout, config.retries["total_max_attempts"]), (5, 5, 2))
        # botocore adds to the retries it is given, so it was given a copy.
        self.assertEqual(issue_sender.COUNT_CLIENT_CONFIG["retries"], {"total_max_attempts": 2})


class OfflineTablesTest(unittest.TestCase):
    def test_the_tests_count_in_no_table_whatever_the_shell_names(self):
        # fakes.py loaded again, and the issue sender with it, in an environment that names the count
        # table, as a shell with the runtime's settings would. The loaded modules are put back afterwards.
        with mock.patch.dict(os.environ, {"ISSUE_REQUESTS_TABLE": "CityTours-IssueRequestsTable"}), \
                mock.patch.dict(sys.modules):
            again = fakes.load("fakes_loaded_again", fakes.ROOT / "tests" / "fakes.py")
            self.assertEqual(again.issue_sender.DailyCount().table_name, "")


if __name__ == "__main__":
    unittest.main()
