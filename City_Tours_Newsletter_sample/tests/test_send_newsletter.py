# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Offline tests of scripts/send_newsletter.py: a reader SES refuses, the command that sends to the
readers a run missed, the size and quota checks before the first email, the pace of sending, a
send that ends without an answer from SES, and the attempts of its SES clients. Fake AWS clients,
or real botocore clients whose requests are answered before they leave; nothing is sent.

Usage, from the City_Tours_Newsletter_sample folder:
    python3 -I -m unittest discover -s tests

They need boto3 and botocore installed, and are skipped without them, as the sending tests in
tests/test_console.py are.
"""

import contextlib
import copy
import io
import json
import os
import pathlib
import shlex
import sys
import time
import types
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import fakes  # noqa: E402

try:
    import boto3
    from botocore.awsrequest import AWSResponse
    from botocore.exceptions import (ClientError, ConnectionClosedError, ConnectTimeoutError, CredentialRetrievalError,
                                     EndpointConnectionError, HTTPClientError, NoCredentialsError, ReadTimeoutError,
                                     SSLError)
except ImportError:
    boto3 = None

SES_URL = "https://email.eu-west-3.amazonaws.com/v2/email/outbound-emails"

send_newsletter = fakes.load("send_newsletter", fakes.ROOT / "scripts" / "send_newsletter.py")

READERS = [
    {"email": "ann@example.com", "tier": "member", "firstName": "Ann", "newsletter": True, "optedOut": False},
    {"email": "bob@example.com", "tier": "subscriber", "firstName": "", "newsletter": True, "optedOut": False},
    {"email": "cat@example.com", "tier": "subscriber", "firstName": "Cat", "newsletter": True, "optedOut": False},
    {"email": "dan@example.com", "tier": "guest", "firstName": "", "newsletter": False, "optedOut": False},
]
EVERYONE = {"ann@example.com", "bob@example.com", "cat@example.com"}
# What scripts/setup_ses.py records in .ses-setup.json: the defaults of --from and --configuration-set.
STATE = {"fromHeader": "City Tours <city-tours@tours.example.com>", "configurationSet": "city-tours-threading"}


class Table:
    """The calls send_newsletter.py makes on a table: a scan, and the issues table's versioned write."""

    def __init__(self, items=()):
        self.items = [copy.deepcopy(item) for item in items]
        self.writes = 0

    def scan(self, **kwargs):
        return {"Items": copy.deepcopy(self.items)}

    def update_item(self, **kwargs):
        self.writes += 1
        return {}


class Ses:
    """Answers as SES does in the sandbox: a recipient that isn't verified gets MessageRejected.

    A recipient in errors gets that botocore error instead of an answer. After an HTTPClientError,
    such as ReadTimeoutError, or an SSLError, SES has the request, so the email counts as sent. A
    recipient in throttled is refused with that SES error code for as many requests as the number
    given."""

    meta = types.SimpleNamespace(service_model=types.SimpleNamespace(
        shape_for=lambda name: types.SimpleNamespace(members={"Attachments": {}})))

    def __init__(self, verified, max_day=200, sent_last_day=0, rate=1000, errors=None, throttled=None,
                 throttle_code="TooManyRequestsException"):
        self.verified, self.errors, self.throttled = set(verified), dict(errors or {}), dict(throttled or {})
        self.throttle_code = throttle_code
        self.quota = {"Max24HourSend": max_day, "SentLast24Hours": sent_last_day, "MaxSendRate": rate}
        if rate is None:
            del self.quota["MaxSendRate"]
        # Every SendEmail request by recipient, and the emails SES took.
        self.requests, self.sent, self.subjects = [], [], []

    def get_account(self):
        return {"SendingEnabled": True, "ProductionAccessEnabled": False, "SendQuota": dict(self.quota)}

    def send_email(self, **request):
        to = request["Destination"]["ToAddresses"][0]
        self.requests.append(to)
        error = self.errors.get(to)
        if error is not None and not isinstance(error, (HTTPClientError, SSLError)):
            raise error
        if self.throttled.get(to):
            self.throttled[to] -= 1
            raise ClientError({"Error": {"Code": self.throttle_code, "Message": "Maximum sending rate exceeded."}},
                              "SendEmail")
        if to not in self.verified:
            raise ClientError({"Error": {"Code": "MessageRejected", "Message": "Email address is not verified. The "
                                         f"following identities failed the check in region EU-WEST-3: {to}"}},
                              "SendEmail")
        self.sent.append(to)
        self.subjects.append(request["Content"]["Simple"]["Subject"]["Data"])
        if error is not None:
            raise error
        return {"MessageId": f"msg-{len(self.sent)}"}


class AnsweredSes:
    """Makes each SES v2 client the script asks boto3.client for: a real botocore client, with the
    script's settings, whose requests are answered before they leave. The first throttled_reads
    GetAccount requests are refused for the request rate. The first SendEmail gets a
    ReadTimeoutError, as when SES has the request and its answer doesn't arrive, and the others a
    message ID. requests has the operation of each request, with the connect and read timeouts and
    the attempts of the client that made it: None for botocore's default."""

    def __init__(self, throttled_reads=0):
        self.throttled_reads = throttled_reads
        self.requests, self.sends = [], []

    def client(self, **kwargs):
        session = fakes.offline_session()
        client = session.client("sesv2", **kwargs)
        config = client.meta.config
        settings = (config.connect_timeout, config.read_timeout, config.retries.get("total_max_attempts"))

        def get_account(request, **_):
            self.requests.append(("GetAccount", *settings))
            return self.get_account(request)

        def send_email(request, **_):
            self.requests.append(("SendEmail", *settings))
            return self.send_email(request)
        client.meta.events.register("before-send.sesv2.GetAccount", get_account)
        client.meta.events.register("before-send.sesv2.SendEmail", send_email)
        return client

    @staticmethod
    def answer(request, value: dict, status=200, headers=None):
        body = json.dumps(value).encode("utf-8")
        return AWSResponse(request.url, status, {"Content-Type": "application/json", **(headers or {})},
                           types.SimpleNamespace(stream=lambda: iter([body])))

    def get_account(self, request):
        if self.throttled_reads:
            self.throttled_reads -= 1
            return self.answer(request, {"message": "Rate exceeded"}, 429,
                               {"x-amzn-ErrorType": "TooManyRequestsException"})
        return self.answer(request, {"SendingEnabled": True, "SendQuota": {
            "Max24HourSend": 200, "SentLast24Hours": 0, "MaxSendRate": 14}})

    def send_email(self, request):
        self.sends.append(json.loads(request.body)["Destination"]["ToAddresses"][0])
        if len(self.sends) == 1:
            raise ReadTimeoutError(endpoint_url=request.url)
        return self.answer(request, {"MessageId": f"msg-{len(self.sends)}"})


def botocore_defaults():
    """os.environ without the settings that change botocore's default retries, and with no config
    file, so that a client made without a Config retries as botocore does by default."""
    kept = {key: value for key, value in os.environ.items()
            if key not in ("AWS_MAX_ATTEMPTS", "AWS_RETRY_MODE", "AWS_PROFILE", "AWS_DEFAULT_PROFILE")}
    return mock.patch.dict(os.environ, {**kept, "AWS_CONFIG_FILE": os.devnull}, clear=True)


def tables():
    return {"ReadersTableName": Table(READERS), "IssuesTableName": Table(), "ToursTableName": Table(fakes.catalog())}


def run(ses, stack_tables, *arguments):
    """Runs send_newsletter.py with these arguments: what it printed, its exit message or None, and
    the pauses it made between emails. ses is a fake SES client, or a function that makes the client
    from the keyword arguments the script gives boto3.client."""
    outputs = [{"OutputKey": name, "OutputValue": name} for name in stack_tables]
    cloudformation = types.SimpleNamespace(describe_stacks=lambda StackName: {"Stacks": [{"Outputs": outputs}]})

    def client(name, **kwargs):
        if name == "cloudformation":
            return cloudformation
        return ses(**kwargs) if callable(ses) else ses

    dynamodb = types.SimpleNamespace(Table=stack_tables.__getitem__)
    printed, pauses = io.StringIO(), []
    with mock.patch.object(boto3, "client", client), \
            mock.patch.object(boto3, "resource", lambda name, **kwargs: dynamodb), \
            mock.patch.object(send_newsletter.setup_ses, "load_state", lambda: dict(STATE)), \
            mock.patch.object(time, "sleep", pauses.append), \
            mock.patch.object(sys, "argv", ["send_newsletter.py", *arguments]), contextlib.redirect_stdout(printed):
        try:
            send_newsletter.main()
        except SystemExit as stop:
            return printed.getvalue(), stop.code, pauses
    return printed.getvalue(), None, pauses


def printed_command(exit_message: str) -> list[str]:
    """The command on the last line of the exit message, as the shell would split it."""
    return shlex.split(exit_message.splitlines()[-1])


@unittest.skipIf(boto3 is None, "needs boto3 and botocore")
class SendTest(unittest.TestCase):
    def test_a_refused_reader_is_reported_and_the_others_still_get_the_issue(self):
        ses = Ses(verified=EVERYONE - {"bob@example.com"})
        printed, exit_message, _ = run(ses, tables())
        self.assertEqual(ses.sent, ["ann@example.com", "cat@example.com"])
        self.assertEqual(ses.requests, ["ann@example.com", "bob@example.com", "cat@example.com"])
        self.assertIn("Not sent to bob@example.com (subscriber): MessageRejected\n", printed)
        # SystemExit with a message: printed, and exit status 1.
        self.assertTrue(exit_message.startswith("Not sent to 1 of 3 readers: bob@example.com."), exit_message)
        self.assertNotIn("not verified", printed + exit_message)

    def test_the_command_it_prints_sends_the_same_issue_to_the_missed_readers_only(self):
        ses, stack_tables = Ses(verified=EVERYONE - {"bob@example.com"}), tables()
        _, exit_message, _ = run(ses, stack_tables, "--issue", "paris-02")
        command = printed_command(exit_message)
        self.assertEqual(command, ["python3", "scripts/send_newsletter.py", "--issue=paris-02", "--to=bob@example.com"])
        ses.verified.add("bob@example.com")
        self.assertIsNone(run(ses, stack_tables, *command[2:])[1])
        self.assertEqual(ses.sent, ["ann@example.com", "cat@example.com", "bob@example.com"])
        self.assertEqual(set(ses.subjects), {send_newsletter.newsletter.load_issue("paris-02")["title"]})

    def test_the_printed_command_keeps_the_other_sending_options_and_an_address_starting_with_a_dash(self):
        dash = {"email": "-dash@example.com", "tier": "subscriber", "firstName": "", "newsletter": True,
                "optedOut": False}
        ses, stack_tables = Ses(verified=EVERYONE), {**tables(), "ReadersTableName": Table(READERS + [dash])}
        options = ["--stack-name", "OtherStack", "--from", "Other <other@tours.example.com>",
                   "--configuration-set", "other-threading", "--reply-to", "desk@example.com"]
        _, exit_message, _ = run(ses, stack_tables, *options)
        command = printed_command(exit_message)
        self.assertEqual(command[2:], ["--issue=boston-01", "--stack-name=OtherStack",
                                       "--from=Other <other@tours.example.com>", "--configuration-set=other-threading",
                                       "--reply-to=desk@example.com", "--to=-dash@example.com"])
        ses.verified.add("-dash@example.com")
        self.assertIsNone(run(ses, stack_tables, *command[2:])[1])
        self.assertEqual(ses.sent[-1], "-dash@example.com")

    def test_nothing_is_sent_when_one_tiers_html_is_over_the_size_limit(self):
        render = send_newsletter.newsletter.render

        def padded(*arguments, **options):
            email = render(*arguments, **options)
            if options.get("tier") == "subscriber":
                email["html"] += " " * send_newsletter.newsletter.MAX_HTML_BYTES
            return email

        ses, stack_tables = Ses(verified=EVERYONE), tables()
        with mock.patch.object(send_newsletter.newsletter, "render", padded):
            _, exit_message, _ = run(ses, stack_tables)
        self.assertEqual((ses.sent, stack_tables["IssuesTableName"].writes), ([], 0))
        self.assertEqual(exit_message, "Nothing was sent: the HTML is over 100 KB for 2 of 3 readers (subscriber), "
                                       "and Gmail would cut it short. Shorten the issue.")

    def test_nothing_is_sent_when_the_quota_has_no_room_for_every_reader(self):
        ses, stack_tables = Ses(verified=EVERYONE, max_day=200, sent_last_day=198), tables()
        _, exit_message, _ = run(ses, stack_tables)
        self.assertEqual(ses.sent, [])
        self.assertEqual(stack_tables["IssuesTableName"].writes, 0)
        self.assertIn("3 readers would get this issue, and the 24-hour sending quota has room for 2 more.", exit_message)

    def test_the_quota_is_counted_over_the_readers_given_with_to(self):
        ses = Ses(verified=EVERYONE, max_day=200, sent_last_day=198)
        self.assertIsNone(run(ses, tables(), "--to", "bob@example.com")[1])
        self.assertEqual(ses.sent, ["bob@example.com"])

    def test_a_max_24_hour_send_of_minus_one_is_no_limit(self):
        ses = Ses(verified=EVERYONE, max_day=-1, sent_last_day=5000)
        self.assertIsNone(run(ses, tables())[1])
        self.assertEqual(len(ses.sent), 3)

    def test_emails_are_spaced_by_the_accounts_send_rate(self):
        # Without a MaxSendRate, one a second, as in the sandbox.
        for rate, gap in ((14, 1 / 14), (None, 1.0)):
            with self.subTest(rate=rate):
                # bob is refused: three emails tried, so two pauses.
                _, _, pauses = run(Ses(verified=EVERYONE - {"bob@example.com"}, rate=rate), tables())
                self.assertEqual(pauses, [gap, gap])

    def test_a_send_without_an_answer_stops_the_run_and_its_command_leaves_that_reader_out(self):
        # SES may have bob's email, so the command that sends to the rest mustn't send him a second.
        # urllib3 raises an SSLError for a TLS error while it reads the answer too.
        for error in (ReadTimeoutError(endpoint_url=SES_URL), ConnectionClosedError(endpoint_url=SES_URL),
                      SSLError(endpoint_url=SES_URL, error="[SSL] record layer failure (_ssl.c:2580)")):
            with self.subTest(error=type(error).__name__):
                ses, stack_tables = Ses(verified=EVERYONE, errors={"bob@example.com": error}), tables()
                printed, exit_message, _ = run(ses, stack_tables)
                self.assertEqual(ses.requests, ["ann@example.com", "bob@example.com"])
                # botocore's message, with one full stop.
                reason = f"{type(error).__name__}: {str(error).rstrip('.')}."
                self.assertEqual(exit_message, (
                    f"The run stopped at bob@example.com (subscriber): {reason} SES gave no "
                    "answer, so that email may have gone out. Send it to bob@example.com again only if it didn't "
                    "arrive. The readers after it weren't tried. Not sent to 1 of 3 readers: cat@example.com. To send "
                    "this issue to them alone, run this from the City_Tours_Newsletter_sample folder:\n"
                    "    python3 scripts/send_newsletter.py --issue=boston-01 --to=cat@example.com"))
                self.assertNotIn("bob@example.com", printed)
                ses.errors.clear()
                self.assertIsNone(run(ses, stack_tables, *printed_command(exit_message)[2:])[1])
                self.assertEqual(ses.sent, ["ann@example.com", "bob@example.com", "cat@example.com"])

    def test_an_error_before_the_request_leaves_stops_the_run_and_its_command_includes_that_reader(self):
        # Each error, and botocore's message as the run shows it. A credential_process's message
        # can end with a new line.
        cases = ((EndpointConnectionError(endpoint_url=SES_URL), f'Could not connect to the endpoint URL: "{SES_URL}"'),
                 (ConnectTimeoutError(endpoint_url=SES_URL), f'Connect timeout on endpoint URL: "{SES_URL}"'),
                 (NoCredentialsError(), "Unable to locate credentials"),
                 (CredentialRetrievalError(provider="custom-process", error_msg="the SSO session has expired\n"),
                  "Error when retrieving credentials from custom-process: the SSO session has expired"))
        for error, shown in cases:
            with self.subTest(error=type(error).__name__):
                ses, stack_tables = Ses(verified=EVERYONE, errors={"bob@example.com": error}), tables()
                _, exit_message, _ = run(ses, stack_tables)
                self.assertEqual(exit_message.splitlines()[0], (
                    f"The run stopped at bob@example.com (subscriber): {type(error).__name__}: {shown}. That email "
                    "didn't go out. The readers after it weren't tried. Not sent to 2 of 3 readers: bob@example.com, "
                    "cat@example.com. To send this issue to them alone, run this from the "
                    "City_Tours_Newsletter_sample folder:"))
                command = printed_command(exit_message)
                self.assertEqual(command[2:], ["--issue=boston-01", "--to=bob@example.com", "--to=cat@example.com"])
                ses.errors.clear()
                self.assertIsNone(run(ses, stack_tables, *command[2:])[1])
                self.assertEqual(ses.sent, ["ann@example.com", "bob@example.com", "cat@example.com"])

    def test_a_stop_at_the_last_reader_names_no_readers_after_it(self):
        ses = Ses(verified=EVERYONE, errors={"cat@example.com": ReadTimeoutError(endpoint_url=SES_URL)})
        _, exit_message, _ = run(ses, tables())
        # No one is left to send to, so there is no command either.
        self.assertTrue(exit_message.startswith("The run stopped at cat@example.com (subscriber): ReadTimeoutError"))
        self.assertTrue(exit_message.endswith("Send it to cat@example.com again only if it didn't arrive."),
                        exit_message)

    def test_a_send_refused_for_the_sending_rate_is_tried_once_more_a_second_later(self):
        # The SES Developer Guide names the error ThrottlingException, and the sesv2 model TooManyRequestsException.
        for code in ("ThrottlingException", "TooManyRequestsException"):
            with self.subTest(code=code):
                ses = Ses(verified=EVERYONE, rate=14, throttled={"bob@example.com": 1}, throttle_code=code)
                _, exit_message, pauses = run(ses, tables())
                self.assertIsNone(exit_message)
                self.assertEqual(ses.requests, ["ann@example.com", "bob@example.com", "bob@example.com",
                                                "cat@example.com"])
                self.assertEqual(ses.sent, ["ann@example.com", "bob@example.com", "cat@example.com"])
                self.assertEqual(pauses, [1 / 14, 1.0, 1 / 14])

    def test_a_send_refused_twice_for_the_sending_rate_is_reported_and_the_run_goes_on(self):
        ses = Ses(verified=EVERYONE, throttled={"bob@example.com": 2})
        printed, exit_message, _ = run(ses, tables())
        self.assertEqual(ses.requests, ["ann@example.com", "bob@example.com", "bob@example.com", "cat@example.com"])
        self.assertIn("Not sent to bob@example.com (subscriber): TooManyRequestsException\n", printed)
        self.assertEqual(printed_command(exit_message)[2:], ["--issue=boston-01", "--to=bob@example.com"])

    def test_the_ses_client_requests_each_email_once_and_waits_5_seconds_to_connect_and_10_for_an_answer(self):
        # Real botocore clients: by default one would try the timed-out send again, and send a second copy.
        ses = AnsweredSes()
        with botocore_defaults():
            _, exit_message, pauses = run(ses.client, tables())
        # The quota is read with botocore's defaults, and the email sent with one attempt.
        self.assertEqual(ses.requests, [("GetAccount", 60, 60, None), ("SendEmail", 5, 10, 1)])
        self.assertEqual(ses.sends, ["ann@example.com"])
        self.assertTrue(exit_message.startswith("The run stopped at ann@example.com (member): ReadTimeoutError: "
                                                "Read timeout on endpoint URL: "), exit_message)
        self.assertEqual(printed_command(exit_message)[2:],
                         ["--issue=boston-01", "--to=bob@example.com", "--to=cat@example.com"])
        self.assertEqual(pauses, [])

    def test_a_quota_read_refused_for_the_request_rate_is_tried_again(self):
        # A read can't send anything twice, so it keeps botocore's retries.
        ses = AnsweredSes(throttled_reads=1)
        with botocore_defaults():
            _, exit_message, _ = run(ses.client, tables())
        self.assertEqual([operation for operation, *_ in ses.requests], ["GetAccount", "GetAccount", "SendEmail"])
        self.assertTrue(exit_message.startswith("The run stopped at ann@example.com (member): ReadTimeoutError"),
                        exit_message)


if __name__ == "__main__":
    unittest.main()
