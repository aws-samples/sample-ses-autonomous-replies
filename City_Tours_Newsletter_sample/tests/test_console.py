# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Offline tests of scripts/console.py: reading recipients, what happens to each, sending, the
issues and their previews, the setup cards, the archive check of a pasted answer, the checks on
every request to the local server and its log, and how the console opens its address. PageTest
runs the page's console.js in Node.js.

Usage, from the City_Tours_Newsletter_sample folder:
    python3 -I -m unittest discover -s tests

The sending tests need botocore, for the conditional writes the console shares with
scripts/seed_data.py, and are skipped without it, as tests/test_dynamo_store.py is. MainTest
needs boto3, and PageTest Node.js, and each is skipped without it.
"""

import contextlib
import copy
import http.client
import io
import json
import os
import pathlib
import re
import secrets
import shutil
import socket
# Suppressed for the scanners: subprocess runs Node.js on the test's own code, with a list and no shell.
import subprocess  # nosec B404
import sys
import tempfile
import threading
import time
import types
import unittest
from datetime import datetime, timezone
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import fakes  # noqa: E402

console = fakes.load("console", fakes.ROOT / "scripts" / "console.py")

try:
    from botocore.awsrequest import AWSResponse
    from botocore.exceptions import ClientError, ConnectTimeoutError, ReadTimeoutError, SSLError
except ImportError:
    AWSResponse = ClientError = ConnectTimeoutError = ReadTimeoutError = SSLError = None
try:
    import boto3
except ImportError:
    boto3 = None

NOW = datetime(2026, 11, 25, 9, 0, tzinfo=timezone.utc)
READERS = [
    {"email": "ann@example.com", "tier": "member", "firstName": "Ann", "newsletter": True, "optedOut": False},
    {"email": "bob@example.com", "tier": "subscriber", "firstName": "Bob", "newsletter": True, "optedOut": False},
    {"email": "cat@example.com", "tier": "subscriber", "firstName": "Cat", "newsletter": True, "optedOut": True},
    {"email": "dan@example.com", "tier": "guest", "firstName": "", "newsletter": False, "optedOut": False},
]


class Table:
    """The calls the console makes on a DynamoDB table, kept in memory."""

    def __init__(self, key, items=()):
        self.key = key
        self.items = {item[key]: copy.deepcopy(item) for item in items}

    def get_item(self, Key, ConsistentRead=False):
        item = self.items.get(Key[self.key])
        return {"Item": copy.deepcopy(item)} if item else {}

    def put_item(self, Item, ConditionExpression=None, ExpressionAttributeNames=None):
        if ConditionExpression and Item[self.key] in self.items:
            raise ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "PutItem")
        self.items[Item[self.key]] = copy.deepcopy(Item)

    def update_item(self, Key, UpdateExpression, ExpressionAttributeNames, ExpressionAttributeValues, **kwargs):
        item = self.items.setdefault(Key[self.key], dict(Key))
        old = copy.deepcopy(item)
        # The numbered fields that seed_data.save_reader and archive.put_versioned set: #0 = :0, and so on.
        for placeholder, name in ExpressionAttributeNames.items():
            if placeholder[1:].isdigit():
                item[name] = ExpressionAttributeValues[f":{placeholder[1:]}"]
        return {"Attributes": old} if kwargs.get("ReturnValues") else {}

    def scan(self, **kwargs):
        return {"Items": [copy.deepcopy(item) for item in self.items.values()]}


class Dynamo:
    def __init__(self, tables):
        self.tables = tables

    def Table(self, name):  # noqa: N802 - the boto3 resource interface
        return self.tables[name]


class Ses:
    """SES, which takes every email, except that a recipient in errors gets that error, in place of
    an answer, the first time."""

    def __init__(self, sent_last_day=0, max_day=200, rate=14, errors=None):
        self.account = {"SendingEnabled": True, "ProductionAccessEnabled": True, "EnforcementStatus": "HEALTHY",
                        "SendQuota": {"Max24HourSend": max_day, "SentLast24Hours": sent_last_day, "MaxSendRate": rate}}
        self.errors = dict(errors or {})
        # The recipient of every request, and the requests SES took.
        self.requests, self.sent = [], []

    def get_account(self):
        return self.account

    def send_email(self, **request):
        self.requests.append(request["Destination"]["ToAddresses"][0])
        error = self.errors.pop(self.requests[-1], None)
        if error is not None:
            raise error
        self.sent.append(request)
        return {"MessageId": f"msg-{len(self.sent)}"}


class NotFound(Exception):
    """What GetEmailIdentity raises for a name that isn't an SES identity."""

    response = {"Error": {"Code": "NotFoundException"}}


class Identities(Ses):
    """Ses, with the identities GetEmailIdentity finds, and the names it was asked for."""

    def __init__(self, identities):
        super().__init__()
        self.identities, self.asked = identities, []

    def get_email_identity(self, EmailIdentity):  # noqa: N803 - the boto3 interface
        self.asked.append(EmailIdentity)
        if EmailIdentity not in self.identities:
            raise NotFound()
        return self.identities[EmailIdentity]


# The problem the console reports for the third folder issues_beside_a_bad_folder makes.
BAD_FOLDER = ("newsletter/lisbon-03 doesn't load: ValueError: section-1.jpg is 266240 bytes, over the "
              "204800-byte limit.")


def issues_beside_a_bad_folder(test: unittest.TestCase) -> pathlib.Path:
    """A copy of newsletter/, with a third issue folder, lisbon-03, whose first section's image is
    over the size limit. It sorts between the other two."""
    folder = pathlib.Path(tempfile.mkdtemp(prefix="city-tours-issues-"))
    test.addCleanup(shutil.rmtree, folder, ignore_errors=True)
    for name in ("boston-01", "paris-02"):
        shutil.copytree(console.newsletter.ISSUES_DIR / name, folder / name)
    shutil.copytree(console.newsletter.ISSUES_DIR / "boston-01", folder / "lisbon-03")
    image = folder / "lisbon-03" / "images" / "section-1.jpg"
    image.write_bytes(image.read_bytes().ljust(266240, b"\0"))
    return folder


def make_console(ses=None, **options):
    tables = {"readers": Table("email", READERS), "issues": Table("issueId"),
              "tours": Table("tourId", fakes.catalog())}
    # Suppressed for the scanners: 111122223333 is the placeholder account ID of the AWS documentation.
    state = {"region": "eu-west-3", "account": "111122223333", "fromHeader": "City Tours <tours@example.com>",  # nosemgrep: generic.secrets.security.detected-aws-account-id
             "fromAddress": "tours@example.com", "configurationSet": "city-tours-threading"}
    outputs = {"ReadersTableName": "readers", "IssuesTableName": "issues", "ToursTableName": "tours"}
    sleeps = []
    return console.Console(state, outputs, ses=ses or Ses(), mailmanager=None, dynamodb=Dynamo(tables),
                           sleep=sleeps.append, now=lambda: NOW, **options), tables, sleeps


class RecipientsTest(unittest.TestCase):
    def test_a_csv_in_the_subscribers_format(self):
        entries, problems = console.parse_recipients(
            "\ufeffemail,first_name\r\nAnn@Example.com,Ann\r\n\r\nbob@example.com,\r\nann@example.com,Again\r\n")
        self.assertEqual(entries, [{"email": "ann@example.com", "firstName": "Ann"},
                                   {"email": "bob@example.com", "firstName": ""}])
        self.assertEqual(problems, [])

    def test_a_csv_with_no_header_is_one_address_per_line(self):
        entries, _ = console.parse_recipients("ann@example.com\nbob@example.com\n")
        self.assertEqual([entry["email"] for entry in entries], ["ann@example.com", "bob@example.com"])

    def test_typed_addresses_with_and_without_names(self):
        entries, problems = console.parse_recipients(typed="Ann Lee <ann@example.com>, bob@example.com;\ncat@example.com")
        self.assertEqual(entries, [{"email": "ann@example.com", "firstName": "Ann"},
                                   {"email": "bob@example.com", "firstName": ""},
                                   {"email": "cat@example.com", "firstName": ""}])
        self.assertEqual(problems, [])

    def test_readers_picked_from_the_table_join_the_others_once(self):
        entries, problems = console.parse_recipients(typed="ann@example.com",
                                                     selected=["ANN@example.com", "bob@example.com", "nope"])
        self.assertEqual([entry["email"] for entry in entries], ["ann@example.com", "bob@example.com"])
        self.assertEqual(problems, ["Selected: 'nope' is not one email address."])

    def test_a_bad_address_is_reported_with_where_it_was(self):
        _, problems = console.parse_recipients("email,first_name\nnot-an-address,Ann\n", "also wrong")
        self.assertEqual(len(problems), 2)
        self.assertIn("CSV line 2", problems[0])
        self.assertIn("Typed", problems[1])

    def test_lines_may_end_in_cr_lf_or_crlf(self):
        for ending in ("\r", "\n", "\r\n"):
            with self.subTest(ending=ending):
                entries, problems = console.parse_recipients(ending.join(
                    ["email,first_name", "ann@example.com,Ann", "bob@example.com,Bob", ""]))
                self.assertEqual(entries, [{"email": "ann@example.com", "firstName": "Ann"},
                                           {"email": "bob@example.com", "firstName": "Bob"}])
                self.assertEqual(problems, [])

    def test_a_file_the_csv_module_cannot_read_is_a_problem(self):
        _, problems = console.parse_recipients("email,first_name\nann@example.com," + "x" * 140_000 + "\n")
        self.assertEqual(len(problems), 1)
        self.assertRegex(problems[0], r"^CSV line 2 can't be read as CSV: field larger than field limit")

    def test_a_name_with_a_character_that_could_not_be_read_is_a_problem(self):
        # A first name from a Windows-1252 file, read by a decoder that replaces each byte that isn't UTF-8.
        entries, problems = console.parse_recipients("email,first_name\nann@example.com,Ann\njose@example.com,Jos\ufffd\n")
        self.assertEqual([entry["email"] for entry in entries], ["ann@example.com"])
        self.assertEqual(problems, ["CSV line 3: 'Jos\ufffd' has the character U+FFFD, which a conversion leaves in "
                                    "place of one it couldn't read. Correct it and check again."])
        # The same in typed text and in a reader picked from the table.
        cases = {"Typed": {"typed": "Jos\ufffd <jose@example.com>"}, "Selected": {"selected": ["jos\ufffd@example.com"]}}
        for where, given in cases.items():
            with self.subTest(where=where):
                entries, problems = console.parse_recipients(**given)
                self.assertEqual(entries, [])
                self.assertEqual(len(problems), 1)
                self.assertRegex(problems[0], rf"^{where}: '.*' has the character U\+FFFD")

    def test_a_column_the_console_does_not_read_may_hold_any_character(self):
        entries, problems = console.parse_recipients("email,first_name,notes\nann@example.com,Ann,caf\ufffd\n")
        self.assertEqual((entries, problems), ([{"email": "ann@example.com", "firstName": "Ann"}], []))

    def test_a_quote_that_never_closes_is_a_problem(self):
        # Read as the csv module does by default, the rest of the file would be Eve's first name.
        entries, problems = console.parse_recipients(
            'email,first_name\neve@example.com,"Eve\nann@example.com,Ann\nbob@example.com,Bob\n')
        self.assertEqual((entries, problems), ([], ["CSV line 2 can't be read as CSV: unexpected end of data."]))

    def test_text_after_a_closing_quote_is_a_problem_that_says_what_to_change(self):
        # scripts/seed_data.py reads each of these files, and the console's strict reading refuses them.
        for text in ('email,first_name\nann@example.com,"Ann" \nbob@example.com,Bob\n',
                     'email,first_name\nann@example.com,"Ann"x\n',
                     'email,first_name\n"ann@example.com" ,Ann\n'):
            with self.subTest(text=text):
                self.assertEqual(console.parse_recipients(text), ([], [
                    "CSV line 2 can't be read as CSV: ',' expected after '\"'. Something follows a closing quote, "
                    "such as a space before the comma or at the end of the line. Remove it, or move it inside the "
                    "quotes."]))

    def test_a_problem_names_the_line_a_text_editor_shows(self):
        cases = {
            "a blank line above it": ("email,first_name\nann@example.com,Ann\n\nnot-an-address,Bob\n", 4),
            "two blank lines, with CRLF": ("email,first_name\r\n\r\nann@example.com,Ann\r\n\r\nnot-an-address,Bob\r\n", 5),
            "a blank line above the header": ("\nemail,first_name\nnot-an-address,Bob\n", 3),
            "a row of commas only": ("email,first_name\nann@example.com,Ann\n,\nnot-an-address,Bob\n", 4),
            "no header": ("ann@example.com\n\nnot-an-address\n", 3),
            "a name over two lines above it": ('email,first_name\nann@example.com,"Ann\nLee"\nnot-an-address,Bob\n', 4),
            "a record that starts on line 2": ('email,first_name\nnot-an-address,"Bob\nLee"\n', 2),
        }
        for case, (text, line) in cases.items():
            with self.subTest(case=case):
                _, problems = console.parse_recipients(text)
                self.assertEqual(problems, [f"CSV line {line}: 'not-an-address' is not one email address."])


class PlanTest(unittest.TestCase):
    def setUp(self):
        self.readers = Table("email", READERS)

    def plan(self, *addresses, add_new=False):
        entries = [{"email": address, "firstName": ""} for address in addresses]
        return {step["email"]: step for step in console.plan(entries, self.readers, add_new)}

    def test_members_and_subscribers_get_their_version(self):
        steps = self.plan("ann@example.com", "bob@example.com")
        self.assertEqual(steps["ann@example.com"]["version"], "member")
        self.assertEqual(steps["bob@example.com"]["version"], "subscriber")
        self.assertEqual(steps["ann@example.com"]["firstName"], "Ann")

    def test_a_reader_who_opted_out_is_never_sent_to(self):
        for add_new in (False, True):
            self.assertEqual(self.plan("cat@example.com", add_new=add_new)["cat@example.com"]["action"], "skip")

    def test_a_guest_or_new_address_needs_add_new(self):
        steps = self.plan("dan@example.com", "eve@example.com")
        self.assertEqual({step["action"] for step in steps.values()}, {"skip"})
        steps = self.plan("dan@example.com", "eve@example.com", add_new=True)
        self.assertEqual({(step["action"], step["version"]) for step in steps.values()}, {("add", "subscriber")})


@unittest.skipIf(ClientError is None, "botocore is not installed")
class SendTest(unittest.TestCase):
    def send(self, ses=None, **body):
        app, tables, sleeps = make_console(ses)
        checked = app.check(body)
        result = app.send({**body, "issue": body.get("issue", "boston-01"), "expected": checked["sending"]})
        return app, tables, sleeps, result

    @staticmethod
    def html(request: dict) -> str:
        return request["Content"]["Simple"]["Body"]["Html"]["Data"]

    def test_each_reader_gets_one_email_of_their_version_through_the_threading_set(self):
        ses = Ses()
        _, tables, sleeps, result = self.send(ses, typed="ann@example.com, bob@example.com, cat@example.com")
        self.assertEqual([request["Destination"]["ToAddresses"] for request in ses.sent],
                         [["ann@example.com"], ["bob@example.com"]])
        self.assertEqual({request["ConfigurationSetName"] for request in ses.sent}, {"city-tours-threading"})
        self.assertNotIn("ReplyToAddresses", ses.sent[0])
        self.assertEqual([r["version"] for r in result["results"]], ["member", "subscriber"])
        # The emails themselves, as the results only repeat the plan: the member version's perks
        # heading says they are the reader's, and the subscriber version's asks the reader to join
        # the club.
        ann, bob = (self.html(request) for request in ses.sent)
        self.assertIn("Hello Ann,", ann)
        self.assertIn("Member Perks: they", ann)
        self.assertNotIn("Member Perks: join the club", ann)
        self.assertIn("Hello Bob,", bob)
        self.assertIn("Member Perks: join the club", bob)
        self.assertNotIn("Member Perks: they", bob)
        self.assertIn("boston-01", tables["issues"].items)
        self.assertEqual(sleeps, [1 / 14])

    def test_a_new_address_is_added_as_a_subscriber_before_it_is_sent(self):
        ses = Ses()
        _, tables, _, result = self.send(ses, csv="email,first_name\neve@example.com,Eve\n", addNew=True)
        eve = tables["readers"].items["eve@example.com"]
        self.assertEqual((eve["tier"], eve["newsletter"], eve["firstName"]), ("subscriber", True, "Eve"))
        self.assertEqual(result["results"][0]["messageId"], "msg-1")
        self.assertIn("Hello Eve,", self.html(ses.sent[0]))
        self.assertIn("Member Perks: join the club", self.html(ses.sent[0]))

    def test_a_guest_becomes_a_subscriber(self):
        _, tables, _, _ = self.send(typed="dan@example.com", addNew=True)
        self.assertEqual(tables["readers"].items["dan@example.com"]["tier"], "subscriber")

    def test_recipients_that_changed_since_the_check_are_refused(self):
        app, _, _ = make_console()
        with self.assertRaises(console.ConsoleError):
            app.send({"issue": "boston-01", "typed": "ann@example.com, bob@example.com", "expected": 1})

    def test_a_console_that_cannot_send_says_why(self):
        app, _, _ = make_console()
        app.cannot_send = "boto3 1.35.84 has no SES v2 attachments."
        with self.assertRaisesRegex(console.ConsoleError, "attachments"):
            app.send({"issue": "boston-01", "typed": "ann@example.com", "expected": 1})

    def test_the_quota_is_respected(self):
        app, _, _ = make_console(Ses(sent_last_day=199, max_day=200))
        with self.assertRaisesRegex(console.ConsoleError, "quota"):
            app.send({"issue": "boston-01", "typed": "ann@example.com, bob@example.com", "expected": 2})
        app, _, _ = make_console(Ses(sent_last_day=250, max_day=200))
        with self.assertRaisesRegex(console.ConsoleError, "Only 0 emails are left"):
            app.send({"issue": "boston-01", "typed": "ann@example.com", "expected": 1})
        # An account with no SendQuota in its answer counts as one with none left.
        ses = Ses()
        del ses.account["SendQuota"]
        app, _, _ = make_console(ses)
        with self.assertRaisesRegex(console.ConsoleError, "Only 0 emails are left"):
            app.send({"issue": "boston-01", "typed": "ann@example.com", "expected": 1})
        self.assertEqual(ses.sent, [])

    def test_an_account_with_no_daily_limit_can_send(self):
        # SES gives Max24HourSend -1 for such an account, which botocore parses as -1.0.
        ses = Ses(sent_last_day=5000.0, max_day=-1.0)
        _, _, _, result = self.send(ses, typed="ann@example.com")
        self.assertEqual(result["results"][0]["messageId"], "msg-1")

    def test_a_send_refused_for_the_sending_rate_is_tried_once_more_a_second_later(self):
        throttled = ClientError({"Error": {"Code": "TooManyRequestsException", "Message": "Maximum sending rate "
                                           "exceeded."}}, "SendEmail")
        ses = Ses(errors={"ann@example.com": throttled})
        _, _, sleeps, result = self.send(ses, typed="ann@example.com, bob@example.com")
        self.assertEqual([result.get("messageId") for result in result["results"]], ["msg-1", "msg-2"])
        self.assertEqual(ses.requests, ["ann@example.com", "ann@example.com", "bob@example.com"])
        self.assertEqual(sleeps, [1.0, 1 / 14])

    def test_a_send_without_an_answer_is_not_confirmed_and_not_tried_again(self):
        url = "https://email.eu-west-3.amazonaws.com/v2/email/outbound-emails"
        # SES may have the first two: no answer came, or the TLS connection failed while it was read.
        timeout = ReadTimeoutError(endpoint_url=url)
        tls = SSLError(endpoint_url=url, error="[SSL] record layer failure")
        # These two didn't go out: no connection within 5 seconds, and SES's own refusal.
        connect = ConnectTimeoutError(endpoint_url=url)
        rejected = ClientError({"Error": {"Code": "MessageRejected", "Message": "Email address is not verified."}},
                               "SendEmail")
        ses = Ses(errors={"ann@example.com": timeout, "bob@example.com": tls, "dan@example.com": connect,
                          "eve@example.com": rejected})
        typed = "ann@example.com, bob@example.com, dan@example.com, eve@example.com, fay@example.com"
        _, _, _, result = self.send(ses, typed=typed, addNew=True)
        self.assertEqual(ses.requests, ["ann@example.com", "bob@example.com", "dan@example.com", "eve@example.com",
                                        "fay@example.com"])
        self.assertEqual(result["results"], [
            {"email": "ann@example.com", "version": "member", "error": f"ReadTimeoutError: {timeout}",
             "notConfirmed": True},
            {"email": "bob@example.com", "version": "subscriber", "error": f"SSLError: {tls}", "notConfirmed": True},
            {"email": "dan@example.com", "version": "subscriber", "error": f"ConnectTimeoutError: {connect}"},
            {"email": "eve@example.com", "version": "subscriber", "error": f"ClientError: {rejected}"},
            {"email": "fay@example.com", "version": "subscriber", "messageId": "msg-1"}])

    def test_an_issue_beside_a_folder_that_does_not_load_can_be_sent(self):
        ses = Ses()
        app, tables, _ = make_console(ses, issues_dir=issues_beside_a_bad_folder(self))
        body = {"issue": "paris-02", "typed": "ann@example.com"}
        result = app.send({**body, "expected": app.check(body)["sending"]})
        self.assertEqual(result["results"][0]["messageId"], "msg-1")
        self.assertEqual(ses.sent[0]["Content"]["Simple"]["Subject"]["Data"],
                         console.newsletter.load_issue("paris-02")["title"])
        self.assertIn("paris-02", tables["issues"].items)
        with self.assertRaisesRegex(console.ConsoleError, f"^{re.escape(BAD_FOLDER)}$"):
            app.send({"issue": "lisbon-03", "typed": "ann@example.com", "expected": 1})
        self.assertEqual(len(ses.sent), 1)


class SetupTest(unittest.TestCase):
    """The setup cards the page shows, from what SES returns."""

    def card(self, ses, title, from_address="city-tours@tours.example.com"):
        app, _, _ = make_console(ses)
        app.state["fromAddress"] = from_address
        section = next(section for section in app.config() if section["title"] == title)
        return dict(section["rows"]) if "rows" in section else section["error"]

    def test_the_quota_of_an_account_with_and_without_a_daily_limit(self):
        self.assertEqual(self.card(Ses(sent_last_day=5000.0, max_day=-1.0), "Account")["Quota"],
                         "5,000 sent in the last 24 hours, with no daily limit, up to 14 a second")
        self.assertEqual(self.card(Ses(sent_last_day=5000.0, max_day=50000.0), "Account")["Quota"],
                         "5,000 of 50,000 sent in the last 24 hours, up to 14 a second")

    def test_the_identity_is_the_verified_one_ses_sends_under(self):
        # An address identity that was never confirmed, under a verified parent domain.
        ses = Identities({
            "city-tours@tours.example.com": {"VerifiedForSendingStatus": False, "DkimAttributes": {"Status": "NOT_STARTED"}},
            "example.com": {"VerifiedForSendingStatus": True, "DkimAttributes": {"Status": "SUCCESS"},
                            "MailFromAttributes": {"MailFromDomain": "mail.example.com", "MailFromDomainStatus": "SUCCESS"}},
        })
        card = self.card(ses, "Sending identity")
        self.assertEqual((card["Domain"], card["DKIM"], card["MAIL FROM domain"]),
                         ("example.com: verified", "SUCCESS", "mail.example.com: SUCCESS"))
        self.assertEqual(ses.asked, ["city-tours@tours.example.com", "tours.example.com", "example.com"])

    def test_a_verified_address_identity_is_named_as_one(self):
        verified = {"VerifiedForSendingStatus": True, "DkimAttributes": {"Status": "SUCCESS"}}
        ses = Identities({"city-tours@tours.example.com": verified, "example.com": verified})
        self.assertEqual(self.card(ses, "Sending identity")["Email address"], "city-tours@tours.example.com: verified")
        self.assertEqual(ses.asked, ["city-tours@tours.example.com"])

    def test_with_none_verified_the_most_specific_is_shown_as_not_verified(self):
        ses = Identities({"tours.example.com": {"VerifiedForSendingStatus": False, "DkimAttributes": {"Status": "FAILED"}},
                          "example.com": {"VerifiedForSendingStatus": False, "DkimAttributes": {"Status": "PENDING"}}})
        card = self.card(ses, "Sending identity")
        self.assertEqual((card["Domain"], card["DKIM"]), ("tours.example.com: not verified", "FAILED"))

    def test_no_identity_at_all_is_said_in_the_card(self):
        self.assertEqual(self.card(Identities({}), "Sending identity"),
                         "LookupError: No SES identity covers the From address.")


class ReadersTest(unittest.TestCase):
    def test_the_readers_table_is_listed_by_address(self):
        app, _, _ = make_console()
        listed = app.readers()
        self.assertEqual([reader["email"] for reader in listed],
                         ["ann@example.com", "bob@example.com", "cat@example.com", "dan@example.com"])
        self.assertEqual(listed[2]["optedOut"], True)

    def test_a_reader_picked_who_opted_out_is_still_not_sent_to(self):
        app, _, _ = make_console()
        checked = app.check({"selected": ["ann@example.com", "cat@example.com"]})
        self.assertEqual([(step["email"], step["action"]) for step in checked["steps"]],
                         [("ann@example.com", "send"), ("cat@example.com", "skip")])
        self.assertEqual(checked["sending"], 1)

    def test_selected_must_be_a_list(self):
        app, _, _ = make_console()
        with self.assertRaises(console.ConsoleError):
            app.check({"selected": "ann@example.com"})


class IssueTest(unittest.TestCase):
    def test_only_an_issue_the_listing_names_can_be_used(self):
        app, _, _ = make_console()
        listed = app.issues()
        self.assertEqual(({issue["id"] for issue in listed["issues"]}, listed["problems"]), ({"boston-01", "paris-02"}, []))
        for name in ("../data", "boston-01/../paris-02", "missing"):
            with self.subTest(name=name), self.assertRaises(console.ConsoleError):
                app.preview(name, "subscriber")

    def test_a_folder_that_does_not_load_is_named_and_hides_none_of_the_others(self):
        app, _, _ = make_console(issues_dir=issues_beside_a_bad_folder(self))
        listed = app.issues()
        self.assertEqual([issue["id"] for issue in listed["issues"]], ["boston-01", "paris-02"])
        self.assertEqual(listed["problems"], [BAD_FOLDER])
        for name in ("boston-01", "paris-02"):
            with self.subTest(name=name):
                self.assertIn("data:image/", app.preview(name, "member"))
        with self.assertRaisesRegex(console.ConsoleError, f"^{re.escape(BAD_FOLDER)}$"):
            app.preview("lisbon-03", "member")

    def test_a_folder_the_console_cannot_look_into_is_named_and_hides_none_of_the_others(self):
        folder = issues_beside_a_bad_folder(self)
        locked = folder / "lisbon-03"
        os.chmod(locked, 0)
        self.addCleanup(os.chmod, locked, 0o755)
        if os.access(locked, os.X_OK):
            self.skipTest("This user can look into a folder without permissions, as root can.")
        app, _, _ = make_console(issues_dir=folder)
        listed = app.issues()
        self.assertEqual([issue["id"] for issue in listed["issues"]], ["boston-01", "paris-02"])
        self.assertEqual(len(listed["problems"]), 1)
        self.assertRegex(listed["problems"][0], r"^newsletter/lisbon-03 doesn't load: PermissionError: \[Errno 13\] "
                                                r"Permission denied: '.*issue\.json'$")
        self.assertIn("data:image/", app.preview("paris-02", "member"))
        with self.assertRaisesRegex(console.ConsoleError, "^newsletter/lisbon-03 doesn't load: PermissionError"):
            app.preview("lisbon-03", "member")

    def test_the_preview_has_its_images_inline(self):
        app, _, _ = make_console()
        html = app.preview("boston-01", "member")
        self.assertIn("data:image/", html)
        self.assertNotIn("cid:", html)


CODE = "cobalt-pelican-710"
ANSWER = ("Our guide notes say the shop cat is called Parmesan.\n\nArchive check: cobalt-pelican-710\n\n"
          "Note: This message was generated and sent by an AI assistant on behalf of AnyCompany")


class ArchiveCheckTest(unittest.TestCase):
    def check(self, reply, expected=CODE):
        app, _, _ = make_console(expected_code=lambda: expected)
        return app.check_reply({"reply": reply})

    def test_an_answer_with_the_expected_code_passes(self):
        result = self.check(ANSWER)
        self.assertEqual((result["expected"], result["found"], result["state"]), (CODE, CODE, "passed"))

    def test_another_code_is_stale(self):
        result = self.check(ANSWER.replace(CODE, "amber-anchor-001"))
        self.assertEqual((result["found"], result["state"]), ("amber-anchor-001", "stale"))
        self.assertIn("npx cdk deploy", result["meaning"])

    def test_no_code_or_not_found_is_missing(self):
        for reply in ("Our guide notes say the shop cat is called Parmesan.", "Archive check: not found"):
            with self.subTest(reply=reply):
                self.assertEqual(self.check(reply)["state"], "missing")

    def test_an_empty_paste_gives_the_expected_code_only(self):
        self.assertEqual(self.check("  \n"), {"expected": CODE, "found": "", "state": "", "meaning": "", "note": ""})

    def test_a_quoted_earlier_code_is_noted_and_the_first_is_compared(self):
        result = self.check(f"{ANSWER}\n\nOn Mon, Nov 30, 2026 at 9:14 AM City Tours wrote:\n> Archive check: amber-anchor-001")
        self.assertEqual(result["state"], "passed")
        self.assertIn("2 different archive check lines", result["note"])

    def test_a_console_that_cannot_work_out_the_code_says_why(self):
        app, _, _ = make_console(cannot_check="the stack has no output 'KnowledgeTableName'")
        with self.assertRaisesRegex(console.ConsoleError, "KnowledgeTableName"):
            app.check_reply({"reply": ANSWER})

    def test_a_failed_table_read_is_reported(self):
        def fail():
            raise RuntimeError("AccessDenied")
        app, _, _ = make_console(expected_code=fail)
        with self.assertRaisesRegex(console.ConsoleError, "AccessDenied"):
            app.check_reply({"reply": ANSWER})


@unittest.skipIf(boto3 is None, "boto3 is not installed")
class ExpectedCodeTest(unittest.TestCase):
    """The code the console expects comes from the agent's own function and the stack's tables."""

    def test_the_code_follows_the_knowledge_and_issues_but_not_the_bookings(self):
        tables = {"tours": Table("tourId", fakes.catalog()), "departures": Table("departureId"),
                  "bookings": Table("bookingId"), "issues": Table("issueId"), "knowledge": Table("docId")}
        session = mock.Mock()
        session.resource.return_value = Dynamo(tables)
        outputs = {"ToursTableName": "tours", "DeparturesTableName": "departures", "BookingsTableName": "bookings",
                   "IssuesTableName": "issues", "KnowledgeTableName": "knowledge"}
        with mock.patch.dict(os.environ):
            expected = console.expected_archive_code(outputs, session)
            first = expected()
            tables["bookings"].items["b-1"] = {"bookingId": "b-1"}
            self.assertEqual(expected(), first)
            tables["knowledge"].items["notes-x"] = {"docId": "notes-x", "contentHash": "abc", "tours": []}
            second = expected()
            tables["issues"].items["boston-01"] = {"issueId": "boston-01", "contentHash": "def"}
            third = expected()
        self.assertRegex(first, r"^[a-z]+-[a-z]+-\d{3}$")
        self.assertEqual(len({first, second, third}), 3)


class ServerTest(unittest.TestCase):
    """The real HTTP server, on a free port on 127.0.0.1, with the console behind it."""

    TOKEN = secrets.token_urlsafe(32)

    @classmethod
    def setUpClass(cls):
        cls.ses = Ses()
        cls.app, cls.tables, _ = make_console(cls.ses, expected_code=lambda: CODE)
        cls.server = console.HTTPServer((console.HOST, 0), lambda *args: None)
        cls.port = cls.server.server_port
        cls.server.RequestHandlerClass = console.make_handler(cls.app, cls.port, cls.TOKEN)
        cls.server.RequestHandlerClass.log_message = lambda *args: None
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def request(self, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection(console.HOST, self.port, timeout=10)
        connection.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers or {})
        response = connection.getresponse()
        data = response.read()
        connection.close()
        return response, data

    def own_page(self):
        """What the page's requests to the server carry: its origin, and this run's token."""
        return {"Origin": f"http://127.0.0.1:{self.port}", "Content-Type": "application/json",
                "Sec-Fetch-Site": "same-origin", console.AUTH_HEADER: self.TOKEN}

    def test_it_listens_on_loopback_only(self):
        self.assertEqual(self.server.server_address[0], "127.0.0.1")

    def test_the_page_is_served_with_a_policy_that_stops_framing(self):
        response, data = self.request("GET", "/")
        self.assertEqual(response.status, 200)
        self.assertIn("frame-ancestors 'none'", response.getheader("Content-Security-Policy"))
        self.assertIn(b"City Tours console", data)

    def test_another_host_name_is_refused(self):
        response, _ = self.request("GET", "/api/issues", headers={"Host": f"attacker.example:{self.port}"})
        self.assertEqual(response.status, 421)

    def test_a_post_from_another_site_or_without_an_origin_is_refused(self):
        for origin in ("https://attacker.example", None):
            headers = {"Content-Type": "application/json", console.AUTH_HEADER: self.TOKEN,
                       **({"Origin": origin} if origin else {})}
            with self.subTest(origin=origin):
                response, _ = self.request("POST", "/api/check", {"typed": "ann@example.com"}, headers)
                self.assertEqual(response.status, 403)

    def test_the_api_needs_this_runs_token(self):
        # Another program or user on this computer can write the page's Origin, but hasn't the token.
        send = {"issue": "boston-01", "typed": "eve@example.com", "addNew": True, "expected": 1}
        for token in (None, "another-runs-token"):
            headers = {key: value for key, value in self.own_page().items() if key != console.AUTH_HEADER}
            headers.update({console.AUTH_HEADER: token} if token else {})
            for method, path, body in (("GET", "/api/readers", None), ("GET", "/api/config", None),
                                       ("POST", "/api/check", {"typed": "ann@example.com"}), ("POST", "/api/send", send)):
                with self.subTest(token=token, path=path):
                    response, data = self.request(method, path, body, headers)
                    self.assertEqual(response.status, 403)
                    self.assertIn("#token=", json.loads(data)["error"])
        self.assertEqual(self.ses.sent, [])
        self.assertNotIn("eve@example.com", self.tables["readers"].items)

    def test_a_request_another_site_starts_is_refused(self):
        # What a browser sends for a frame, an image or a fetch from another site's page, or from
        # a page on another port of this computer.
        for site in ("cross-site", "same-site"):
            for path in ("/", "/preview?issue=boston-01&tier=member", "/api/readers"):
                with self.subTest(site=site, path=path):
                    response, _ = self.request("GET", path, headers={**self.own_page(), "Sec-Fetch-Site": site})
                    self.assertEqual(response.status, 403)
            with self.subTest(site=site, path="/api/check"):
                headers = {**self.own_page(), "Sec-Fetch-Site": site}
                self.assertEqual(self.request("POST", "/api/check", {"typed": "ann@example.com"}, headers)[0].status, 403)

    def test_the_page_and_the_preview_need_no_token(self):
        # "none" when you open the address yourself, and "same-origin" for the page's own files.
        for path, site in (("/", "none"), ("/console.js", "same-origin"),
                           ("/preview?issue=boston-01&tier=member", "same-origin")):
            with self.subTest(path=path):
                self.assertEqual(self.request("GET", path, headers={"Sec-Fetch-Site": site})[0].status, 200)

    @unittest.skipIf(ClientError is None, "botocore is not installed")
    def test_an_aws_error_reaches_the_page_as_json(self):
        expired = ClientError({"Error": {"Code": "ExpiredTokenException",
                                         "Message": "The security token included in the request is expired"}}, "Scan")
        readers = self.tables["readers"]
        with mock.patch.object(readers, "scan", side_effect=expired), \
                mock.patch.object(readers, "get_item", side_effect=expired), \
                contextlib.redirect_stderr(io.StringIO()) as terminal:
            for method, path, body in (("GET", "/api/readers", None), ("POST", "/api/check", {"typed": "ann@example.com"})):
                with self.subTest(path=path):
                    response, data = self.request(method, path, body, self.own_page())
                    # The type and message only: the traceback goes to the terminal.
                    self.assertEqual((response.status, json.loads(data)),
                                     (500, {"error": "ClientError: An error occurred (ExpiredTokenException) when "
                                                     "calling the Scan operation: The security token included in "
                                                     "the request is expired"}))
        self.assertEqual(terminal.getvalue().count("Traceback (most recent call last)"), 2)
        self.assertIn("ExpiredTokenException", terminal.getvalue())

    def test_a_bad_issue_folder_is_named_on_the_page_and_in_its_preview_frame(self):
        with mock.patch.object(self.app, "issues_dir", issues_beside_a_bad_folder(self)):
            response, data = self.request("GET", "/api/issues", headers=self.own_page())
            listed = json.loads(data)
            self.assertEqual((response.status, [issue["id"] for issue in listed["issues"]], listed["problems"]),
                             (200, ["boston-01", "paris-02"], [BAD_FOLDER]))
            self.assertEqual(self.request("GET", "/preview?issue=paris-02&tier=member", headers=self.own_page())[0].status,
                             200)
            response, data = self.request("GET", "/preview?issue=lisbon-03&tier=member", headers=self.own_page())
            self.assertEqual((response.status, json.loads(data)), (400, {"error": BAD_FOLDER}))
            # The preview's frame may show the error, as the page's policy would refuse it.
            self.assertIn("frame-ancestors 'self'", response.getheader("Content-Security-Policy"))
        response, _ = self.request("GET", "/preview?issue=missing&tier=member", headers=self.own_page())
        self.assertEqual(response.status, 400)
        self.assertIn("frame-ancestors 'self'", response.getheader("Content-Security-Policy"))

    def test_an_aws_error_in_a_preview_reaches_its_frame(self):
        with mock.patch.object(self.tables["tours"], "scan", side_effect=RuntimeError("AccessDenied")), \
                contextlib.redirect_stderr(io.StringIO()):
            response, data = self.request("GET", "/preview?issue=boston-01&tier=member", headers=self.own_page())
        self.assertEqual((response.status, json.loads(data)), (500, {"error": "RuntimeError: AccessDenied"}))
        self.assertIn("frame-ancestors 'self'", response.getheader("Content-Security-Policy"))

    def post_with_length(self, length, body: bytes, path: str = "/api/check", port=None):
        """The status and body of the answer to a POST from the page with this Content-Length value,
        or none, written as given, on a connection that stays open for writing."""
        lines = [f"POST {path} HTTP/1.0", f"Host: 127.0.0.1:{port or self.port}",
                 f"Origin: http://127.0.0.1:{port or self.port}", "Content-Type: application/json",
                 "Sec-Fetch-Site: same-origin", f"{console.AUTH_HEADER}: {self.TOKEN}"]
        head = "".join(f"{line}\r\n" for line in lines).encode("ascii")
        if length is not None:
            head += b"Content-Length: " + length + b"\r\n"
        with socket.create_connection((console.HOST, port or self.port), timeout=10) as connection:
            connection.sendall(head + b"\r\n" + body)
            # Closed before the socket, which stays open while the response's file is.
            with contextlib.closing(http.client.HTTPResponse(connection)) as response:
                response.begin()
                return response.status, response.read()

    def test_a_post_is_answered_from_its_content_length_before_its_body_is_read(self):
        not_a_length = (400, {"error": "Content-Length must be the body's length in bytes."})
        too_long = (413, {"error": "That is more than 1 MB."})
        cases = {
            # Each body is as long as int() would read the value, or the whole connection for -1.
            b"-1": (b"{}", not_a_length), b"+2": (b"{}", not_a_length), b"1_0": (b"{}" + b" " * 8, not_a_length),
            b"abc": (b"{}", not_a_length), b"": (b"{}", not_a_length),
            # "³", which str.isdigit() takes and int() refuses.
            b"\xb3": (b"{}", not_a_length),
            # More digits than int() takes.
            b"9" * 5000: (b"{}", too_long),
            str(console.MAX_BODY_BYTES + 1).encode("ascii"): (b"{}", too_long),
            None: (b"{}", (411, {"error": "Send the length of the body in Content-Length."})),
        }
        for length, (body, answer) in cases.items():
            with self.subTest(length=length if length is None else length[:12]):
                status, data = self.post_with_length(length, body)
                self.assertEqual((status, json.loads(data)), answer)
        for length in (b"2", b"0002"):
            with self.subTest(length=length):
                status, data = self.post_with_length(length, b"{}")
                self.assertEqual((status, json.loads(data)["sending"]), (200, 0))
        # A path that takes no POST is answered before the length is read.
        self.assertEqual(self.post_with_length(b"-1", b"{}", path="/")[0], 404)

    def test_a_client_that_stops_sending_holds_the_server_for_its_timeout_only(self):
        # A server of its own, with a shorter wait, and its real log.
        with mock.patch.object(console, "CLIENT_TIMEOUT_SECONDS", 0.5):
            server = console.HTTPServer((console.HOST, 0), lambda *args: None)
            port = server.server_port
            server.RequestHandlerClass = console.make_handler(self.app, port, self.TOKEN)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                with contextlib.redirect_stderr(io.StringIO()) as terminal, \
                        socket.create_connection((console.HOST, port), timeout=10) as idle:
                    # One client connects and sends nothing. Another says its body is 100 bytes,
                    # sends 1, and waits. The server answers each in turn, then the page.
                    stalled = self.post_with_length(b"100", b"{", port=port)
                    page = http.client.HTTPConnection(console.HOST, port, timeout=10)
                    page.request("GET", "/", headers={"Host": f"127.0.0.1:{port}"})
                    status = page.getresponse().status
                    page.close()
                    idle_answer = idle.recv(65536)
            finally:
                server.shutdown()
                server.server_close()
        self.assertEqual(stalled, (408, b'{"error": "The body didn\'t arrive within 0.5 seconds."}'))
        self.assertEqual((status, idle_answer), (200, b""))
        # TimeoutError('timed out'), or timeout('timed out') before Python 3.10.
        self.assertIn(f"- - Request timed out: {socket.timeout('timed out')!r}\n", terminal.getvalue())
        self.assertIn("POST /api/check 408\n", terminal.getvalue())
        self.assertNotIn("Traceback", terminal.getvalue())

    def test_a_client_that_does_not_take_its_answer_holds_the_server_for_its_timeout_only(self):
        # A server of its own, with a shorter wait, small send buffers and its real log.
        with mock.patch.object(console, "CLIENT_TIMEOUT_SECONDS", 0.5):
            server = console.HTTPServer((console.HOST, 0), lambda *args: None)
            port = server.server_port

            class SmallBuffer(console.make_handler(self.app, port, self.TOKEN)):
                def setup(self):
                    # So that the operating system can't take the whole answer at once.
                    self.request.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
                    super().setup()
            server.RequestHandlerClass = SmallBuffer
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                with contextlib.redirect_stderr(io.StringIO()) as terminal, socket.socket() as reader:
                    # One client asks for a preview, which is over 700 KB, and never reads it. Then
                    # a browser asks for the page.
                    reader.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
                    reader.settimeout(10)
                    reader.connect((console.HOST, port))
                    reader.sendall(b"GET /preview?issue=boston-01&tier=member HTTP/1.0\r\n"
                                   b"Host: 127.0.0.1:%d\r\n\r\n" % port)
                    page = http.client.HTTPConnection(console.HOST, port, timeout=10)
                    page.request("GET", "/", headers={"Host": f"127.0.0.1:{port}"})
                    answer = page.getresponse()
                    # To the end, so that closing doesn't cut off the answer the small buffer holds back.
                    answer.read()
                    status = answer.status
                    page.close()
            finally:
                server.shutdown()
                server.server_close()
        # One wait for the client, then the page: no 500 sent to the client that doesn't read.
        self.assertEqual(status, 200)
        self.assertIn(f"GET /preview Request timed out: {socket.timeout('timed out')!r}\n", terminal.getvalue())
        self.assertNotIn("Traceback", terminal.getvalue())
        self.assertNotIn(" 500\n", terminal.getvalue())

    def test_a_csv_with_cr_line_endings_can_be_checked(self):
        body = {"csv": "email,first_name\rann@example.com,Ann\rbob@example.com,Bob\r"}
        response, data = self.request("POST", "/api/check", body, self.own_page())
        self.assertEqual((response.status, json.loads(data)["sending"], json.loads(data)["problems"]), (200, 2, []))

    def test_a_form_post_is_refused(self):
        headers = {**self.own_page(), "Content-Type": "application/x-www-form-urlencoded"}
        response, _ = self.request("POST", "/api/check", {"typed": "ann@example.com"}, headers)
        self.assertEqual(response.status, 415)

    def test_the_page_can_list_the_readers(self):
        response, data = self.request("GET", "/api/readers", headers=self.own_page())
        self.assertEqual(response.status, 200)
        self.assertEqual(len(json.loads(data)["readers"]), 4)

    def test_the_page_can_check_readers(self):
        response, data = self.request("POST", "/api/check", {"typed": "ann@example.com"}, self.own_page())
        self.assertEqual(response.status, 200)
        self.assertEqual(json.loads(data)["sending"], 1)

    def test_the_page_can_check_a_reply_and_another_site_cannot(self):
        response, data = self.request("POST", "/api/archive-check", {"reply": ANSWER}, self.own_page())
        self.assertEqual((response.status, json.loads(data)["state"]), (200, "passed"))
        headers = {**self.own_page(), "Origin": "https://attacker.example"}
        self.assertEqual(self.request("POST", "/api/archive-check", {"reply": ANSWER}, headers)[0].status, 403)

    def test_a_file_outside_the_page_is_not_served(self):
        for path in ("/../.ses-setup.json", "/console.py", "/console_page/index.html"):
            with self.subTest(path=path):
                self.assertEqual(self.request("GET", path)[0].status, 404)

    def test_the_log_escapes_control_characters_and_a_bad_request_line_is_answered(self):
        # The real log, on a server of its own, as the shared one above logs nothing.
        server = console.HTTPServer((console.HOST, 0), lambda *args: None)
        port = server.server_port
        server.RequestHandlerClass = console.make_handler(self.app, port, self.TOKEN)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        answers = []
        try:
            with contextlib.redirect_stderr(io.StringIO()) as terminal:
                # A path that would set the terminal's title and clear it, and a request line with spaces in its path.
                for line in (b"GET /\x1b]2;title\x07\x1b[2J HTTP/1.0", b"GET /a b c HTTP/1.0"):
                    with socket.create_connection((console.HOST, port), timeout=10) as connection:
                        connection.sendall(line + b"\r\nHost: 127.0.0.1:%d\r\n\r\n" % port)
                        answers.append(connection.makefile("rb").read()[:12])
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(answers, [b"HTTP/1.0 404", b"HTTP/1.0 400"])
        self.assertIn("GET /\\x1b]2;title\\x07\\x1b[2J 404\n", terminal.getvalue())
        self.assertNotIn("\x1b", terminal.getvalue())
        self.assertNotIn("Traceback", terminal.getvalue())


def botocore_defaults():
    """os.environ without the settings that change botocore's default retries, and with no config
    file, so that a client made without a Config retries as botocore does by default."""
    kept = {key: value for key, value in os.environ.items()
            if key not in ("AWS_MAX_ATTEMPTS", "AWS_RETRY_MODE", "AWS_PROFILE", "AWS_DEFAULT_PROFILE")}
    return mock.patch.dict(os.environ, {**kept, "AWS_CONFIG_FILE": os.devnull}, clear=True)


NODE = shutil.which("node")
# Runs console.js in Node.js, with stand-ins for the browser's document, location and fetch, then
# the body of an async function, and prints its result, or the message of what it threw, as JSON.
# fetch answers a path with what the body put in responses, or {}. text(node) is a node's text, or
# its children's, nested as they are.
PAGE_HARNESS = """
const vm = require("node:vm"), fs = require("node:fs");
const [page, body, hash] = process.argv.slice(1);
const elements = {}, requests = [], responses = {};
// The parts of an element console.js uses. A select's value is its first option's, as in a browser.
class Node {
  constructor(tag) { Object.assign(this, {tag, value: "", checked: false, files: [], textContent: "", children: []}); }
  appendChild(child) { this.children.push(child); return child; }
  replaceChildren(...nodes) { this.children = nodes; if (this.tag === "select") this.value = nodes[0]?.value ?? ""; }
  setAttribute() {}
  addEventListener() {}
  createTHead() { return this.appendChild(new Node("thead")); }
  createTBody() { return this.appendChild(new Node("tbody")); }
  insertRow() { return this.appendChild(new Node("tr")); }
  insertCell() { return this.appendChild(new Node("td")); }
}
const text = (node) => node.children.length ? node.children.map(text) : node.textContent;
const context = vm.createContext({
  Blob, TextDecoder, URLSearchParams, Node, elements, requests, responses, text,
  document: {getElementById: (id) => (elements[id] ??= new Node(id === "issue" ? "select" : "div")),
             createElement: (tag) => new Node(tag), querySelector: () => ({value: "subscriber"}), addEventListener() {}},
  location: {hash},
  window: {confirm: () => true},
  fetch: async (path, options) => {
    requests.push({path, options});
    return {ok: true, json: async () => responses[path] ?? {}};
  },
});
vm.runInContext(fs.readFileSync(page, "utf8"), context, {filename: page});
vm.runInContext(`(async () => { ${body} })()`, context).then(
  (result) => console.log(JSON.stringify({result})), (error) => console.log(JSON.stringify({error: error.message})));
"""


@unittest.skipIf(NODE is None, "Node.js is not installed")
class PageTest(unittest.TestCase):
    """The page's console.js, run in Node.js."""

    def page(self, body: str) -> dict:
        """The result of body, on the page opened at the address with ServerTest's token."""
        # Suppressed for the scanners: a list with no shell, running Node.js on this test's own code and token.
        done = subprocess.run(  # nosec B603  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            [NODE, "-e", PAGE_HARNESS, str(console.PAGE_DIR / "console.js"), body, f"#token={ServerTest.TOKEN}"],
            capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def test_each_api_request_carries_the_token_from_the_address(self):
        sent = self.page('await api("/api/readers"); await api("/api/check", {typed: "ann@example.com"});'
                         "return requests.map(({path, options}) => [path, options.headers]);")
        # In the header the server reads, so a new name on one side alone fails here.
        self.assertEqual(sent["result"], [
            ["/api/readers", {console.AUTH_HEADER: ServerTest.TOKEN}],
            ["/api/check", {console.AUTH_HEADER: ServerTest.TOKEN, "Content-Type": "application/json"}]])

    def test_a_csv_file_that_is_not_utf8_is_refused(self):
        choose = ('elements.csv = {files: [Object.assign(new Blob([Uint8Array.from(%s)]), {name: "readers.csv"})]};'
                  "return (await inputs()).csv;")
        text = "email,first_name\r\njose@example.com,Jos\u00e9\r\n"
        self.assertEqual(self.page(choose % list(text.encode("cp1252"))),
                         {"error": "readers.csv isn't UTF-8. Save it as CSV UTF-8 and choose it again."})
        # UTF-8 with a byte order mark, which the decoder drops.
        self.assertEqual(self.page(choose % list(text.encode("utf-8-sig"))), {"result": text})

    def test_the_issue_list_names_each_folder_that_does_not_load_and_previews_the_first_that_does(self):
        listed = {"issues": [{"id": "paris-02", "title": "Magnificent Paris"}], "problems": [BAD_FOLDER]}
        shown = self.page(f'responses["/api/issues"] = {json.dumps(listed)}; await loadIssues();'
                          "return [text(elements.issue), text(elements.issueProblems), elements.preview.src];")
        self.assertEqual(shown, {"result": [
            ["paris-02: Magnificent Paris"], ["Not in the list, because these issue folders don't load:", [BAD_FOLDER]],
            "/preview?issue=paris-02&tier=subscriber"]})

    def test_an_issue_list_the_server_refuses_says_why_under_the_list(self):
        # As for a page opened without the token. The space under "Check the readers" stays empty.
        refused = ("Open the address the console printed, which ends with #token= and the token of this run. Each "
                   "run of the console makes a new one.")
        shown = self.page(f"fetch = async () => ({{ok: false, status: 403, json: async () => ({{error: "
                          f"{json.dumps(refused)}}})}}); await loadIssues();"
                          "return [elements.issueProblems && text(elements.issueProblems), "
                          "elements.plan ? text(elements.plan) : null];")
        self.assertEqual(shown, {"result": [[refused], None]})

    def test_a_send_without_an_answer_from_ses_is_shown_as_not_confirmed(self):
        timeout = 'ReadTimeoutError: Read timeout on endpoint URL: "https://email.eu-west-3.amazonaws.com/"'
        sent = {"published": "added", "results": [
            {"email": "ann@example.com", "version": "member", "messageId": "msg-1"},
            {"email": "bob@example.com", "version": "subscriber", "error": timeout, "notConfirmed": True},
            {"email": "cat@example.com", "version": "subscriber", "error": "ClientError: MessageRejected"}]}
        shown = self.page(f'responses["/api/send"] = {json.dumps(sent)}; checked = {{body: await inputs(), sending: 3}};'
                          "await send(); return text(elements.results);")
        self.assertEqual(shown, {"result": [
            "Sent 1 of 3, and 1 not confirmed. The agent's copy of the issue: added.",
            [[["Address", "Version", "Result"]],
             [["ann@example.com", "member", "sent, message ID msg-1"],
              ["bob@example.com", "subscriber", [f"not confirmed: SES gave no answer, so it may have gone out. Send it "
                                                 f"to this reader again only if it didn't arrive. {timeout}"]],
              ["cat@example.com", "subscriber", ["failed: ClientError: MessageRejected"]]]]]})


class OpenInBrowserTest(unittest.TestCase):
    URL = "http://127.0.0.1:8790/#token=this-runs-token"

    def open(self, platform, returncode=0):
        started = []

        def run(args, **options):
            started.append((args, options.get("input")))
            return types.SimpleNamespace(args=args, returncode=returncode, stdout="", stderr="execution error")
        with mock.patch.object(console, "sys", types.SimpleNamespace(platform=platform)), \
                mock.patch.object(console.subprocess, "run", run):
            return console.open_in_browser(self.URL), started

    def test_only_osascript_on_macos_is_given_the_address_and_on_its_standard_input(self):
        self.assertEqual(self.open("darwin"), ("", [(["/usr/bin/osascript"], f'open location "{self.URL}"')]))
        self.assertEqual(self.open("darwin", returncode=1)[0], "osascript couldn't open it: execution error")
        for platform in ("linux", "win32"):
            with self.subTest(platform=platform):
                not_opened, started = self.open(platform)
                self.assertEqual(started, [])
                self.assertIn("only on macOS", not_opened)


@unittest.skipIf(boto3 is None, "boto3 is not installed")
class MainTest(unittest.TestCase):
    """main() until it serves: what it prints, what it opens, and the server it builds."""

    def run_main(self, *argv, not_opened=None, session=None):
        """What main() printed, the stand-in for open_in_browser, which returns not_opened, and
        the request handler main() built. With not_opened None, the real open_in_browser runs.
        main() makes its AWS clients from session, or from a MagicMock."""
        printed = io.StringIO()
        with contextlib.ExitStack() as patches:
            patches.enter_context(mock.patch.object(console.setup_ses, "load_state", return_value={"region": "eu-west-3"}))
            patches.enter_context(mock.patch.object(console.setup_ses, "stack_outputs", return_value={}))
            patches.enter_context(mock.patch.object(boto3, "Session", return_value=session or mock.MagicMock()))
            patches.enter_context(mock.patch.object(sys, "argv", ["console.py", *argv]))
            server = patches.enter_context(mock.patch.object(console, "HTTPServer"))
            opened = None if not_opened is None else patches.enter_context(
                mock.patch.object(console, "open_in_browser", return_value=not_opened))
            patches.enter_context(contextlib.redirect_stdout(printed))
            server.return_value.serve_forever.side_effect = KeyboardInterrupt
            console.main()
        (address, handler), _ = server.call_args
        self.assertEqual(address, ("127.0.0.1", 8790))
        return printed.getvalue(), opened, handler

    def test_the_address_it_prints_and_opens_has_the_token_the_server_checks(self):
        printed, opened, handler = self.run_main(not_opened="")
        url = re.search(r"City Tours console: (http://127\.0\.0\.1:8790/#token=([A-Za-z0-9_-]{43}))  ", printed)
        self.assertIsNotNone(url, printed)  # 43 characters: 32 random bytes
        opened.assert_called_once_with(url.group(1))
        # The server main() built, on a free port, asked as at the address it printed.
        server = console.HTTPServer((console.HOST, 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with contextlib.redirect_stderr(io.StringIO()) as log:
                for headers, status in (({console.AUTH_HEADER: url.group(2)}, 200), ({}, 403)):
                    connection = http.client.HTTPConnection(console.HOST, server.server_port, timeout=10)
                    connection.request("GET", "/api/issues", headers={"Host": "127.0.0.1:8790", **headers})
                    with self.subTest(token=bool(headers)):
                        self.assertEqual(connection.getresponse().status, status)
                    connection.close()
        finally:
            server.shutdown()
            server.server_close()
        self.assertIn("GET /api/issues 403", log.getvalue())
        self.assertNotIn(url.group(2), log.getvalue())

    def test_no_program_it_starts_has_the_token_on_its_command_line(self):
        started = []

        class Process:
            """Stands in for subprocess.Popen, for subprocess.run, os.popen and webbrowser: notes the
            command line, starts nothing, and fails."""
            returncode = 1

            def __init__(self, args, *rest, **options):
                started.append(args)
                self.args, self.stdin = args, io.StringIO()

            def communicate(self, input=None, timeout=None):
                return "", ""

            def poll(self):
                return self.returncode

            def wait(self, timeout=None):
                return self.returncode

            def __enter__(self):
                return self

            def __exit__(self, *exc_info):
                return False
        # BROWSER is a command webbrowser would run with the address as an argument.
        with mock.patch.dict(os.environ, {"BROWSER": "a-browser %s"}), mock.patch.object(subprocess, "Popen", Process):
            printed, _, _ = self.run_main()
        token = re.search(r"#token=([A-Za-z0-9_-]{43})", printed).group(1)
        self.assertEqual([args for args in started if token in str(args)], [])
        self.assertEqual(started, [["/usr/bin/osascript"]] if sys.platform == "darwin" else [])

    def test_it_says_to_paste_the_address_when_it_does_not_open_it(self):
        printed, _, _ = self.run_main(not_opened="The console opens it itself only on macOS.")
        self.assertIn("Paste that address into your browser's address bar. The console opens it itself only on macOS.",
                      printed)
        printed, opened, _ = self.run_main("--no-browser", not_opened="")
        opened.assert_not_called()
        self.assertNotIn("Paste", printed)

    def test_its_ses_client_requests_each_email_once_and_waits_5_seconds_to_connect_and_10_for_an_answer(self):
        # A real botocore client. Its SendEmail is stopped before it leaves, as if SES took it and
        # no answer came back.
        session = fakes.offline_session()
        with mock.patch.object(console, "make_handler", wraps=console.make_handler) as make_handler:
            self.run_main("--no-browser", session=session)
        ses, sends = make_handler.call_args.args[0].sender, []

        def no_answer(request, **kwargs):
            sends.append(request.url)
            raise ReadTimeoutError(endpoint_url=request.url)
        ses.meta.events.register("before-send.sesv2.SendEmail", no_answer)
        with mock.patch.object(time, "sleep"), self.assertRaises(ReadTimeoutError):
            ses.send_email(FromEmailAddress="tours@example.com", Destination={"ToAddresses": ["ann@example.com"]},
                           Content={"Simple": {"Subject": {"Data": "Boston"}, "Body": {"Text": {"Data": "Hello"}}}})
        # By default botocore would send it again, and SES could deliver both.
        self.assertEqual(len(sends), 1)
        config = ses.meta.config
        self.assertEqual((config.connect_timeout, config.read_timeout, config.retries.get("total_max_attempts")),
                         (5, 10, 1))

    def test_its_reads_from_ses_keep_botocores_retries(self):
        # A read can't send anything twice.
        with botocore_defaults():
            session = fakes.offline_session()
            with mock.patch.object(console, "make_handler", wraps=console.make_handler) as make_handler:
                self.run_main("--no-browser", session=session)
            app, reads = make_handler.call_args.args[0], []

            def refused_once(request, **kwargs):
                # SES's answer to a request over the rate, then the account.
                reads.append(request.url)
                refused = (429, {"message": "Rate exceeded"}, {"x-amzn-ErrorType": "TooManyRequestsException"})
                status, value, headers = refused if len(reads) == 1 else (200, {"SendingEnabled": True}, {})
                body = json.dumps(value).encode("utf-8")
                return AWSResponse(request.url, status, {"Content-Type": "application/json", **headers},
                                   types.SimpleNamespace(stream=lambda: iter([body])))
            app.ses.meta.events.register("before-send.sesv2.GetAccount", refused_once)
            # The Account card only: the others would make requests that the hook doesn't stop.
            with mock.patch.object(time, "sleep"):
                rows = dict(app._account())
        self.assertEqual((len(reads), rows["Sending"]), (2, "enabled"))
        self.assertIsNot(app.ses, app.sender)


if __name__ == "__main__":
    unittest.main()
