# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Offline tests of how agent/issue_sender.py is loaded: from the code package the stack builds, and
when it can't be loaded at all.

Usage, from the City_Tours_Newsletter_sample folder:
    python3 -I -m unittest discover -s tests

The stack packages agent/, scripts/newsletter.py beside it and the issue folders as issues/
(lib/city-tours-stack.ts). The other tests load the sender from the repository instead.
"""

import json
import logging
import os
import pathlib
import shutil
# Suppressed for the scanners: subprocess runs this Python on the test's own code, with a list and no shell.
import subprocess  # nosec B404
import sys
import tempfile
import types
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import fakes  # noqa: E402

os.environ.update({"READERS_TABLE": "readers", "CONTACT_EMAIL": "hello@example.com"})
inbound = fakes.load("inbound", fakes.ROOT / "agent" / "inbound.py")
inbound.logger.setLevel(logging.CRITICAL)  # the tests log the failed import on purpose
contract = fakes.load("contract", fakes.ROOT / "tests" / "contract.py")

AGENT = fakes.ROOT / "agent"
ANN = {"email": "ann@example.com", "readerId": "rd-0123456789abcdef", "tier": "subscriber", "firstName": "Ann",
       "newsletter": True, "optedOut": False}
UNAVAILABLE = {"error": "Sending an issue by email isn't available right now. A member of the team can help."}


def event(text, message_id="<m1@mail.example.com>"):
    mime = (f"From: Ann <ann@example.com>\r\nTo: tours@example.com\r\nSubject: Re: This month\r\n"
            f"Message-ID: {message_id}\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n{text}")
    return {"Records": [{"eventSource": "aws:ses", "ses": {
        "mail": {"messageId": message_id, "source": "ann@example.com",
                 "commonHeaders": {"from": ["Ann <ann@example.com>"], "subject": "Re: This month"}},
        "receipt": {"recipients": ["tours@example.com"], "dmarcVerdict": {"status": "PASS"}},
        "content": mime,
    }}]}


class SenderThatCantLoadTest(unittest.TestCase):
    """inbound.handle when importing agent/issue_sender.py fails, as in a package without newsletter.py."""

    def setUp(self):
        self.readers = fakes.MemoryReaders([ANN])
        self.ses = fakes.FakeSes()
        self.handover = inbound.Handover("city-tours@example.com", "concierge@example.com", "team@example.com", self.ses)

    def answer(self, answer, text):
        response = inbound.handle(event(text), answer=answer, readers=self.readers, members=fakes.MemoryAddressList(),
                                  handover=self.handover, guardrail=fakes.FakeGuardrail())
        self.assertEqual(contract.response_errors(response, len(json.dumps(response).encode("utf-8"))), [])
        return response

    def handle(self, answer, text):
        # issue_sender is imported again from agent/, and its import of the renderer fails.
        with mock.patch.dict(sys.modules, {"newsletter": None}), \
                mock.patch.object(sys, "path", [str(AGENT), *sys.path]):
            sys.modules.pop("issue_sender", None)
            return self.answer(answer, text)

    def test_an_email_that_asks_for_no_issue_is_answered(self):
        response = self.handle(fakes.FakeAnswer(), "How long is the food walk?")
        self.assertEqual(response["disposition"], "REPLY")
        self.assertTrue(response["body"]["text"].startswith("Hello Ann, the food walk is 3 hours."))
        self.assertEqual(self.ses.sent, [])

    def test_a_sender_that_fails_to_build_is_logged_and_the_email_answered(self):
        # A fault other than a failed import, such as an ISSUE_REQUESTS_PER_DAY that isn't a number.
        broken = types.ModuleType("issue_sender")

        class IssueSender:
            def __init__(self, *_args, **_kwargs):
                raise ValueError("invalid literal for int() with base 10: 'fifty'")

        broken.IssueSender = IssueSender
        with mock.patch.dict(sys.modules, {"issue_sender": broken}), \
                self.assertLogs("city-tours", level="ERROR") as logs:
            response = self.answer(fakes.FakeAnswer(), "How long is the food walk?")

        self.assertEqual(response["disposition"], "REPLY")
        self.assertTrue(response["body"]["text"].startswith("Hello Ann, the food walk is 3 hours."))
        [record] = [record for record in logs.records if record.getMessage().startswith("Could not load the issue sender")]
        self.assertIsInstance(record.exc_info[1], ValueError)

    def test_an_email_that_asks_for_an_issue_gets_an_answer_saying_it_cant_be_sent(self):
        answer = fakes.FakeAnswer(issue="boston-01")
        response = self.handle(answer, "Please send me the Boston issue.")
        self.assertEqual(answer.issue_results, [UNAVAILABLE])
        self.assertEqual(response["disposition"], "REPLY")
        self.assertEqual(self.ses.sent, [])


class PackagedLayoutTest(unittest.TestCase):
    """issue_sender.py imported from a folder laid out as the stack's code package, in a new Python."""

    def package(self, with_renderer=True):
        folder = pathlib.Path(tempfile.mkdtemp(prefix="city-tours-package-"))
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        package = folder / "pkg"
        shutil.copytree(AGENT, package, ignore=shutil.ignore_patterns("__pycache__", ".DS_Store"))
        if with_renderer:
            shutil.copy(fakes.ROOT / "scripts" / "newsletter.py", package / "newsletter.py")
        shutil.copytree(fakes.ROOT / "newsletter", package / "issues", ignore=shutil.ignore_patterns(".DS_Store"))
        return package

    def run_python(self, code, package):
        # Suppressed for the scanners: a list with no shell, running this Python on the test's own code.
        run = subprocess.run(  # nosec B603  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            [sys.executable, "-I", "-c", code, str(package)], capture_output=True, text=True, timeout=60,
            env={"PATH": os.environ.get("PATH", "")})
        self.assertEqual(run.returncode, 0, run.stderr)
        return json.loads(run.stdout)

    def test_the_sender_loads_the_renderer_and_the_issues_from_beside_it(self):
        package = self.package()
        found = self.run_python(
            "import json, sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "import issue_sender\n"
            "print(json.dumps({'renderer': issue_sender.newsletter.__file__,\n"
            "                  'issues': sorted(issue_sender.IssueSender(None).packaged())}))\n", package)
        self.assertEqual(pathlib.Path(found["renderer"]).resolve(), (package / "newsletter.py").resolve())
        self.assertEqual(found["issues"], ["boston-01", "paris-02"])

    def test_a_package_without_the_renderer_fails_the_same_way_each_time(self):
        found = self.run_python(
            "import json, sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "errors = []\n"
            "for _ in range(3):\n"
            "    try:\n"
            "        import issue_sender\n"
            "    except ImportError as error:\n"
            "        errors.append(str(error))\n"
            "print(json.dumps({'errors': errors, 'scripts': sum(p.endswith('scripts') for p in sys.path)}))\n",
            self.package(with_renderer=False))
        self.assertEqual(found["errors"], ["No module named 'newsletter'"] * 3)
        # Each email imports the sender again, and none adds to sys.path a second time.
        self.assertEqual(found["scripts"], 1)

    def test_the_modules_that_retry_a_throttled_request_load_it_from_the_package(self):
        package = self.package(with_renderer=False)
        found = self.run_python(
            "import json, sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "import harness_tools, main, throttling\n"
            "print(json.dumps({'throttling': throttling.__file__, 'issue_sender': 'issue_sender' in sys.modules}))\n",
            package)
        self.assertEqual(pathlib.Path(found["throttling"]).resolve(), (package / "throttling.py").resolve())
        # Without the renderer the sender can't load, and inbound.py, which every email goes through,
        # still loads: it doesn't import the sender to retry a handover.
        self.assertFalse(found["issue_sender"])


if __name__ == "__main__":
    unittest.main()
