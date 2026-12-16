# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Offline tests of scripts/configure.py: the questions, the checks of the answers, what it writes to
cdk.context.json, and that AGENTS.md and the README say the same. No AWS calls.

Usage, from the City_Tours_Newsletter_sample folder:
    python3 -I -m unittest discover -s tests

Each test writes to a cdk.context.json of its own in a temporary folder, never the real one.
"""

import json
import pathlib
import re
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import fakes  # noqa: E402

configure = fakes.load("configure", fakes.ROOT / "scripts" / "configure.py")

INBOUND = {"scope": "outbound-and-inbound", "receivingDomain": "tours.example.com",
           "hostedZoneId": "Z0123456789ABCDEFGHIJ", "fromAddress": "city-tours@tours.example.com",
           "teamEmail": "team@example.com", "conciergeEmail": "concierge@example.com",
           "handoverFrom": "agents@example.com", "contactEmail": "help@example.com",
           "requestAddress": "newsletter@tours.example.com", "modelId": None, "engine": "runtime",
           "requireSenderAuth": True, "issueRequestsPerDay": None}


def flat(text: str) -> str:
    """Text with its line breaks and indents as single spaces, as Markdown reads it."""
    return re.sub(r"\s+", " ", text)


class Run:
    """configure.main against a cdk.context.json of its own, with what it printed."""

    def __init__(self, test, existing=None):
        folder = pathlib.Path(tempfile.mkdtemp(prefix="city-tours-configure-"))
        test.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        self.path = folder / "cdk.context.json"
        if existing is not None:
            self.path.write_text(json.dumps(existing))
        self.printed = []

    def answers(self, answers, *options):
        return configure.main(["--context-file", str(self.path), "--answers", json.dumps(answers), *options],
                              out=self.printed.append)

    def interactive(self, typed):
        typed = iter(typed)
        return configure.main(["--context-file", str(self.path)], prompt=lambda _text: next(typed),
                              out=self.printed.append)

    @property
    def written(self):
        return json.loads(self.path.read_text()) if self.path.exists() else None

    @property
    def text(self):
        return "\n".join(self.printed)


class AnswersTest(unittest.TestCase):
    def test_the_answers_are_written_with_their_types_and_other_keys_are_kept(self):
        run = Run(self, {"stackName": "MyTours", "acknowledged-issue-numbers": [1], "modelId": "old"})
        self.assertEqual(run.answers(INBOUND), 0)
        self.assertEqual(run.written, {
            "stackName": "MyTours", "acknowledged-issue-numbers": [1], "fromAddress": "city-tours@tours.example.com",
            "teamEmail": "team@example.com", "conciergeEmail": "concierge@example.com",
            "handoverFrom": "agents@example.com", "contactEmail": "help@example.com",
            "requestAddress": "newsletter@tours.example.com", "requireSenderAuth": True, "harness": False})
        # The scope, the receiving subdomain and the hosted zone are setup_ses.py's options.
        for key in ("scope", "receivingDomain", "hostedZoneId", "engine"):
            self.assertNotIn(key, run.written)

    def test_a_key_left_out_takes_the_value_in_brackets(self):
        run = Run(self)
        self.assertEqual(run.answers({"scope": "outbound-and-inbound", "receivingDomain": "Tours.Example.com.",
                                      "teamEmail": "team@example.com", "handoverFrom": "agents@example.com"}), 0)
        self.assertEqual(run.written["fromAddress"], "city-tours@tours.example.com")
        self.assertEqual(run.written["contactEmail"], "team@example.com")
        self.assertEqual(run.written["requestAddress"], "newsletter@tours.example.com")
        self.assertEqual((run.written["requireSenderAuth"], run.written["harness"]), (True, False))

    def test_the_value_already_in_the_file_is_kept_over_a_suggestion(self):
        run = Run(self, {"fromAddress": "agent@tours.example.com", "contactEmail": "desk@example.com",
                         "harness": True, "requireSenderAuth": False, "issueRequestsPerDay": 7})
        self.assertEqual(run.answers({"scope": "outbound-and-inbound", "teamEmail": "team@example.com"}), 0)
        written = run.written
        self.assertEqual((written["fromAddress"], written["contactEmail"]), ("agent@tours.example.com", "desk@example.com"))
        self.assertEqual((written["harness"], written["requireSenderAuth"], written["issueRequestsPerDay"]),
                         (True, False, 7))
        # The receiving subdomain was suggested from the From address.
        self.assertIn("--receiving-domain tours.example.com", run.text)

    def test_none_or_null_leaves_an_optional_setting_unset(self):
        run = Run(self, {"conciergeEmail": "concierge@example.com", "modelId": "eu.anthropic.claude-haiku-5-5"})
        self.assertEqual(run.answers({**INBOUND, "conciergeEmail": "none", "modelId": None}), 0)
        self.assertNotIn("conciergeEmail", run.written)
        self.assertNotIn("modelId", run.written)

    def test_outbound_removes_the_request_address_and_asks_nothing_about_the_subdomain(self):
        run = Run(self, {"requestAddress": "newsletter@tours.example.com"})
        self.assertEqual(run.answers({"scope": "outbound", "fromAddress": "city-tours@example.com",
                                      "receivingDomain": "not a domain", "teamEmail": "team@example.com"}), 0)
        self.assertNotIn("requestAddress", run.written)
        self.assertIn("python3 scripts/setup_ses.py --scope outbound --dry-run", run.text)

    def test_an_address_the_synth_would_refuse_stops_the_write(self):
        # The same values tests/test_stack.py has the synth refuse.
        display_name = "AnyCompany City Tours <city-tours@tours.example.com>"
        for setting, value in (("fromAddress", display_name), ("fromAddress", "<city-tours@tours.example.com>"),
                               ("fromAddress", "city-tours"), ("fromAddress", "city-tours@tours.example.com."),
                               ("handoverFrom", "<agents@example.com>"), ("conciergeEmail", display_name),
                               ("teamEmail", display_name), ("teamEmail", '"team"@example.com'),
                               ("teamEmail", "team@example.com;"), ("requestAddress", display_name),
                               ("contactEmail", display_name)):
            with self.subTest(setting=setting, value=value):
                run = Run(self, {"teamEmail": "before@example.com"})
                self.assertEqual(run.answers({**INBOUND, setting: value}), 1)
                self.assertIn(f'{setting} "{value}" must be an email address alone', run.text)
                self.assertEqual(run.written, {"teamEmail": "before@example.com"})

    def test_an_address_the_synth_takes_is_taken(self):
        for value in ("o'brien+tours@xn--bcher-kva.example.com", "a.b-c_d@sub.example.co.uk"):
            with self.subTest(value=value):
                self.assertEqual(configure.parse(configure.BY_KEY["teamEmail"], f" {value} "), value)

    def test_other_answers_that_cant_work_stop_the_write(self):
        for answers, problem in (
                ({"scope": "both"}, 'scope "both" must be outbound or outbound-and-inbound.'),
                ({"receivingDomain": "tours_example"}, 'receivingDomain "tours_example" must be a domain name'),
                ({"hostedZoneId": "zone-1"}, 'hostedZoneId "zone-1" must be a Route 53 hosted zone ID'),
                ({"engine": "lambda"}, 'engine "lambda" must be runtime or harness.'),
                ({"requireSenderAuth": "maybe"}, 'requireSenderAuth "maybe" must be true or false.'),
                ({"issueRequestsPerDay": 0}, 'issueRequestsPerDay "0" must be a whole number of at least 1'),
                ({"fromAddress": None}, "fromAddress is needed."),
                ({"requestAddress": "newsletter@example.com"},
                 "requestAddress newsletter@example.com must be at the receiving subdomain, tours.example.com")):
            with self.subTest(answers=answers):
                run = Run(self)
                self.assertEqual(run.answers({**INBOUND, **answers}), 1)
                self.assertIn(problem, run.text)
                self.assertIsNone(run.written)

    def test_a_scope_is_needed_when_nothing_suggests_one(self):
        run = Run(self)
        self.assertEqual(run.answers({"fromAddress": "city-tours@example.com"}), 1)
        self.assertIn("scope is needed.", run.text)

    def test_a_key_no_question_has_is_refused(self):
        run = Run(self)
        with self.assertRaisesRegex(SystemExit, "--answers has keys no question has: from"):
            run.answers({"from": "city-tours@example.com"})

    def test_a_dry_run_writes_nothing(self):
        run = Run(self)
        self.assertEqual(run.answers(INBOUND, "--dry-run"), 0)
        self.assertIsNone(run.written)
        self.assertIn("Dry run: cdk.context.json was not written.", run.text)

    def test_the_next_steps_give_setup_ses_its_options_and_take_from_from_the_stack(self):
        run = Run(self, {"stackName": "MyTours"})
        self.assertEqual(run.answers({**INBOUND, "engine": "harness"}), 0)
        self.assertIn("python3 scripts/setup_ses.py --scope outbound-and-inbound --stack-name MyTours "
                      "--receiving-domain tours.example.com --hosted-zone-id Z0123456789ABCDEFGHIJ --engine harness "
                      "--dry-run", run.text)
        commands = [line for line in run.printed if "scripts/setup_ses.py" in line]
        self.assertEqual(len(commands), 2)
        self.assertFalse([line for line in commands if "--from" in line])
        for command in ("python3 scripts/seed_data.py --stack-name MyTours --dry-run",
                        "python3 scripts/upload_knowledge.py --stack-name MyTours knowledge/",
                        "python3 scripts/run_archive_check.py --stack-name MyTours",
                        "python3 scripts/run_guardrail_check.py --stack-name MyTours",
                        "python3 scripts/send_newsletter.py --stack-name MyTours --to <your test address>",
                        "python3 scripts/send_newsletter.py --stack-name MyTours --issue paris-02 --publish-only"):
            self.assertIn(command, run.text)
        self.assertEqual(run.written["harness"], True)

    def test_a_from_address_outside_the_receiving_subdomain_has_a_note(self):
        run = Run(self)
        self.assertEqual(run.answers({**INBOUND, "fromAddress": "city-tours@example.com"}), 0)
        self.assertIn("Note: fromAddress city-tours@example.com isn't at the receiving subdomain, tours.example.com. "
                      "Some mail apps reply to the From address", run.text)

    def test_the_notes_name_what_the_settings_leave_out(self):
        run = Run(self)
        self.assertEqual(run.answers({**INBOUND, "teamEmail": None, "conciergeEmail": None, "contactEmail": None,
                                      "handoverFrom": None, "modelId": "anthropic.claude-haiku-5-5"}), 0)
        for note in ("No team or concierge address: a reader who needs a person is only logged.",
                     "No contactEmail: the fixed replies tell readers to write to hello@example.com.",
                     "No handoverFrom: the handover emails come from the From address",
                     "modelId anthropic.claude-haiku-5-5 has none of the prefixes"):
            self.assertIn(note, run.text)


def readers_folder(test, **files):
    """A folder outside the repository with these readers' files, by name without .csv."""
    folder = pathlib.Path(tempfile.mkdtemp(prefix="city-tours-readers-"))
    test.addCleanup(shutil.rmtree, folder, ignore_errors=True)
    for name, text in files.items():
        (folder / f"{name}.csv").write_text(text, "utf-8")
    return folder


SUBSCRIBERS = "email,first_name\nyou@example.com,You\n"
MEMBERS = "email,first_name,home_city,interests\nann@example.com,Ann,Seattle,food;street art\n"


class ReadersTest(unittest.TestCase):
    def test_the_files_in_the_folder_go_into_step_7_and_the_test_address_into_step_11(self):
        folder = readers_folder(self, members=MEMBERS, newsletter_subscribers=SUBSCRIBERS)
        run = Run(self)
        self.assertEqual(run.answers({**INBOUND, "readersFolder": str(folder), "testAddress": "You@Example.com"}), 0)
        seed = (f"python3 scripts/seed_data.py --members {folder.resolve() / 'members.csv'} "
                f"--subscribers {folder.resolve() / 'newsletter_subscribers.csv'}")
        self.assertIn(f"  7. {seed} --dry-run\n     {seed}\n  8.", run.text)
        self.assertIn(" 11. python3 scripts/send_newsletter.py --to You@Example.com", run.text)
        # Neither answer is a CDK setting.
        self.assertNotIn("readersFolder", run.written)
        self.assertNotIn("testAddress", run.written)

    def test_a_folder_that_cant_be_used_stops_the_write(self):
        empty = readers_folder(self)
        inside = fakes.ROOT / "data" / "examples"
        for folder, problem in (
                (empty / "missing", "must be a folder that exists"),
                (inside, "is inside the repository, and the files hold real addresses"),
                (empty, "has none of members.csv, newsletter_subscribers.csv, guests.csv")):
            with self.subTest(folder=folder):
                run = Run(self)
                self.assertEqual(run.answers({**INBOUND, "readersFolder": str(folder)}), 1)
                self.assertIn(f'readersFolder "{folder}" {problem}', run.text)
                self.assertIsNone(run.written)

    def test_a_file_seed_data_would_refuse_stops_the_write(self):
        folder = readers_folder(self, members="email,first_name\nann@example.com,Ann\n")
        run = Run(self)
        self.assertEqual(run.answers({**INBOUND, "readersFolder": str(folder)}), 1)
        self.assertIn("readersFolder: members.csv line 2: members need a home_city and interests. seed_data.py "
                      "would stop at it.", run.text)

    def test_the_test_address_must_be_a_subscriber_in_the_files(self):
        for files, problem in (
                ({"members": MEMBERS.replace("ann@", "you@")}, "is in members.csv."),
                ({"guests": "email,first_name\nyou@example.com,\n"}, "is only in guests.csv, so step 11 can't send"),
                ({"newsletter_subscribers": SUBSCRIBERS.replace("you@", "bob@")},
                 "is in none of the readers' files, so step 11 can't send")):
            with self.subTest(files=files):
                run = Run(self)
                answers = {**INBOUND, "readersFolder": str(readers_folder(self, **files)), "testAddress": "you@example.com"}
                self.assertEqual(run.answers(answers), 1)
                self.assertIn(f"testAddress you@example.com {problem}", run.text)
        # A subscriber who is also a member is kept as a member, so the test can't start as a subscriber.
        run = Run(self)
        folder = readers_folder(self, members=MEMBERS.replace("ann@", "you@"), newsletter_subscribers=SUBSCRIBERS)
        self.assertEqual(run.answers({**INBOUND, "readersFolder": str(folder), "testAddress": "you@example.com"}), 1)

    def test_without_a_folder_step_7_loads_the_tours_alone(self):
        run = Run(self)
        self.assertEqual(run.answers({**INBOUND, "testAddress": "you@example.com"}), 0)
        self.assertIn("  7. python3 scripts/seed_data.py --dry-run\n     python3 scripts/seed_data.py\n"
                      "     (the tours alone: no readersFolder)", run.text)
        self.assertIn("Note: No readersFolder: step 7 loads the tours alone", run.text)
        self.assertIn("Note: testAddress you@example.com isn't checked without readersFolder.", run.text)

    def test_the_readers_files_in_the_city_tours_folder_are_gitignored(self):
        # A guard for a file copied from data/examples/ and filled in where it is: the templates stay tracked.
        ignored = (fakes.ROOT.parent / ".gitignore").read_text("utf-8").splitlines()
        for name, _tier, _option in configure.READER_FILES:
            self.assertIn(f"{fakes.ROOT.name}/{name}", ignored)
            self.assertNotIn(name, ignored)


class InteractiveTest(unittest.TestCase):
    def test_each_question_is_asked_with_its_reason_and_example_and_a_wrong_answer_is_asked_again(self):
        run = Run(self)
        typed = ["outbound-and-inbound", "tours.example.com", "", "", "team@example.com", "none",
                 "Agents <agents@example.com>", "agents@example.com", "", "", "", "", "", "", "", "", "y"]
        self.assertEqual(run.interactive(typed), 0)
        text = run.text
        for question in configure.QUESTIONS:
            self.assertIn(f". {question.ask}", text)
            self.assertIn(flat(question.why), flat(text))
            self.assertIn(f"   Example: {question.example}\n   Goes to {question.goes_to.replace('`', '')}.", text)
        self.assertIn('handoverFrom "Agents <agents@example.com>" must be an email address alone', text)
        self.assertEqual(run.written, {
            "fromAddress": "city-tours@tours.example.com", "teamEmail": "team@example.com",
            "handoverFrom": "agents@example.com", "contactEmail": "team@example.com",
            "requestAddress": "newsletter@tours.example.com", "requireSenderAuth": True, "harness": False})

    def test_nothing_is_written_without_a_yes(self):
        run = Run(self, {"teamEmail": "before@example.com"})
        # With outbound, 10 questions follow the From address: the 3 about the subdomain are skipped.
        typed = ["outbound", "city-tours@example.com", *[""] * 10, "n"]
        self.assertEqual(run.interactive(typed), 1)
        self.assertEqual(run.written, {"teamEmail": "before@example.com"})
        self.assertIn("Nothing was written.", run.text)

    def test_stopping_at_a_question_writes_nothing(self):
        run = Run(self)

        def stop(_text):
            raise EOFError

        self.assertEqual(configure.main(["--context-file", str(run.path)], prompt=stop, out=run.printed.append), 1)
        self.assertIsNone(run.written)


class DocsTest(unittest.TestCase):
    AGENTS = flat((fakes.ROOT / "AGENTS.md").read_text("utf-8"))
    README = (fakes.ROOT / "README.md").read_text("utf-8")

    def test_agents_md_asks_every_question_in_order_with_its_reason_example_and_key(self):
        # AGENTS.md may put code words of the reasons in backticks.
        plain = self.AGENTS.replace("`", "")
        for number, question in enumerate(configure.QUESTIONS, 1):
            with self.subTest(question=question.key):
                self.assertIn(f"{number}. **{question.ask}** ", self.AGENTS)
                self.assertIn(f"** {flat(question.why)} - Example: {question.example} - Key {question.key}. ", plain)
                self.assertIn(f"- Example: `{question.example}` - Key `{question.key}`. Goes to {question.goes_to}.",
                              self.AGENTS)
        self.assertEqual(len(re.findall(r"(?m)^\d+\. \*\*", (fakes.ROOT / "AGENTS.md").read_text("utf-8")
                                        .split("## The settings")[1].split("\n### ")[0])), len(configure.QUESTIONS))

    def test_agents_md_skips_the_questions_only_new_email_needs(self):
        numbers = [str(number) for number, question in enumerate(configure.QUESTIONS, 1) if question.inbound_only]
        self.assertIn(f"Skip {', '.join(numbers[:-1])} and {numbers[-1]} when the answer to 1 is `outbound`.",
                      self.AGENTS)
        self.assertEqual(configure.QUESTIONS[0].key, "scope")

    def test_the_readme_shows_a_question_as_the_script_asks_it(self):
        question = configure.BY_KEY["fromAddress"]
        number = configure.QUESTIONS.index(question) + 1
        printed = []
        configure.interactive_answer(lambda text: printed.append(text) or "", printed.append)(
            question, "city-tours@tours.example.com", number)
        self.assertIn(f"`python3 scripts/configure.py` asks {len(configure.QUESTIONS)} questions.", self.README)
        self.assertIn("\n".join(f"   {line}".rstrip() for line in "\n".join(printed[1:]).splitlines()), self.README)

    def test_the_examples_have_a_contact_address_and_pass_the_checks(self):
        # The cdk.context.json of the README's step 5, and the --answers of AGENTS.md.
        [context] = [json.loads(line) for line in self.README.splitlines() if line.strip().startswith('{"fromAddress"')]
        [answers] = [json.loads(found) for found in re.findall(r"--answers '(\{.*?\})'", self.AGENTS)]
        self.assertEqual((answers["readersFolder"], answers["testAddress"]), ("~/city-tours-readers", "you@example.com"))
        # The example's folder, with a subscriber file holding its test address.
        answers["readersFolder"] = str(readers_folder(self, newsletter_subscribers=SUBSCRIBERS))
        for example in (context, answers):
            with self.subTest(example=example):
                self.assertIn("contactEmail", example)
                run = Run(self)
                given = {"scope": "outbound-and-inbound", "receivingDomain": "tours.example.com", **example}
                self.assertEqual(run.answers(given, "--dry-run"), 0, run.text)
        self.assertEqual({key: value for key, value in answers.items() if key in configure.CONTEXT_KEYS}, context)


if __name__ == "__main__":
    unittest.main()
