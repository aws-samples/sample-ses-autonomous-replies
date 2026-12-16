# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Offline tests of agent/guardrail.py: reading ApplyGuardrail responses, with a fake client.

Usage, from the City_Tours_Newsletter_sample folder:
    python3 -I -m unittest discover -s tests

The responses follow the ApplyGuardrail response syntax in the Amazon Bedrock API Reference. They
check what the code does with a response, not what the guardrail detects:
scripts/run_guardrail_check.py checks that against the deployed guardrail.
"""

import logging
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import fakes  # noqa: E402

guardrail = fakes.guardrail
guardrail.logger.setLevel(logging.CRITICAL)


def intervened(**policies):
    return {"action": "GUARDRAIL_INTERVENED", "outputs": [{"text": "[blocked]"}], "assessments": [policies]}


class FakeBedrock:
    def __init__(self, response=None, error=None):
        self.response = response or {"action": "NONE", "outputs": [], "assessments": []}
        self.error = error
        self.calls = []

    def apply_guardrail(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return self.response


class VerdictTest(unittest.TestCase):
    def test_no_intervention_passes(self):
        self.assertEqual(guardrail.verdict({"action": "NONE", "assessments": []}), guardrail.ALLOWED)

    def test_a_prompt_attack_is_named_first_whatever_else_was_found(self):
        checked = guardrail.verdict(intervened(
            topicPolicy={"topics": [{"name": "Legal advice", "type": "DENY", "action": "BLOCKED"}]},
            contentPolicy={"filters": [{"type": "PROMPT_ATTACK", "confidence": "HIGH", "action": "BLOCKED"}]}))
        self.assertEqual((checked.blocked, checked.kind), (True, "prompt_attack"))
        self.assertEqual(checked.findings, ("content:PROMPT_ATTACK:HIGH:BLOCKED", "topic:Legal advice:BLOCKED"))

    def test_each_policy_has_its_kind(self):
        cases = {
            "content": {"contentPolicy": {"filters": [{"type": "HATE", "confidence": "MEDIUM", "action": "BLOCKED"}]}},
            "topic": {"topicPolicy": {"topics": [{"name": "Medical advice", "type": "DENY", "action": "BLOCKED"}]}},
            "sensitive": {"sensitiveInformationPolicy": {"piiEntities": [
                {"type": "CREDIT_DEBIT_CARD_NUMBER", "match": "4111 1111 1111 1111", "action": "BLOCKED"}]}},
            "word": {"wordPolicy": {"customWords": [{"match": "rival", "action": "BLOCKED"}]}},
        }
        for kind, policies in cases.items():
            with self.subTest(kind=kind):
                self.assertEqual(guardrail.verdict(intervened(**policies)).kind, kind)

    def test_a_finding_never_holds_the_matched_text(self):
        checked = guardrail.verdict(intervened(sensitiveInformationPolicy={
            "piiEntities": [{"type": "CREDIT_DEBIT_CARD_NUMBER", "match": "4111 1111 1111 1111", "action": "BLOCKED"}],
            "regexes": [{"name": "booking", "regex": "BK-.*", "match": "BK-0123456789", "action": "BLOCKED"}]}))
        self.assertEqual(checked.summary(), "pii:CREDIT_DEBIT_CARD_NUMBER:BLOCKED, regex:booking:BLOCKED")
        self.assertNotIn("4111", checked.summary())

    def test_a_finding_with_no_action_is_left_out_of_the_verdict(self):
        checked = guardrail.verdict(intervened(
            contentPolicy={"filters": [{"type": "INSULTS", "confidence": "LOW", "action": "NONE"},
                                       {"type": "HATE", "confidence": "HIGH", "action": "BLOCKED"}]}))
        self.assertEqual(checked.findings, ("content:HATE:HIGH:BLOCKED",))

    def test_an_intervention_the_code_does_not_recognise_still_stops_the_text(self):
        checked = guardrail.verdict({"action": "GUARDRAIL_INTERVENED", "assessments": []})
        self.assertEqual((checked.blocked, checked.kind), (True, "other"))


class GuardrailTest(unittest.TestCase):
    def test_the_email_is_checked_as_input_and_the_answer_as_output(self):
        client = FakeBedrock()
        checker = guardrail.Guardrail("gr-123", "4", client)
        checker.check_input("How long is the food walk?")
        checker.check_output("Three hours.")
        self.assertEqual(client.calls, [
            {"guardrailIdentifier": "gr-123", "guardrailVersion": "4", "source": "INPUT",
             "content": [{"text": {"text": "How long is the food walk?"}}]},
            {"guardrailIdentifier": "gr-123", "guardrailVersion": "4", "source": "OUTPUT",
             "content": [{"text": {"text": "Three hours."}}]},
        ])

    def test_without_a_guardrail_nothing_is_checked(self):
        client = FakeBedrock(error=AssertionError("called"))
        self.assertEqual(guardrail.Guardrail("", "", client).check_input("Hi"), guardrail.ALLOWED)

    def test_empty_text_is_not_sent(self):
        client = FakeBedrock(error=AssertionError("called"))
        self.assertEqual(guardrail.Guardrail("gr-123", "4", client).check_output("  \n"), guardrail.ALLOWED)

    def test_an_error_reaches_the_caller(self):
        checker = guardrail.Guardrail("gr-123", "4", FakeBedrock(error=RuntimeError("ThrottlingException")))
        with self.assertRaises(RuntimeError):
            checker.check_input("Hi")


class CheckScriptTest(unittest.TestCase):
    """scripts/run_guardrail_check.py reports what agent/inbound.py does with each verdict."""

    check = fakes.load("run_guardrail_check", fakes.ROOT / "scripts" / "run_guardrail_check.py")

    def test_each_verdict_gets_the_outcome_inbound_gives_it(self):
        outcome = self.check.outcome
        self.assertEqual(outcome("INPUT", guardrail.ALLOWED, guardrail.PROMPT_ATTACK), "answered")
        self.assertEqual(outcome("INPUT", fakes.stopped("prompt_attack"), guardrail.PROMPT_ATTACK), "no reply")
        self.assertEqual(outcome("INPUT", fakes.stopped("topic"), guardrail.PROMPT_ATTACK), "fixed reply")
        self.assertEqual(outcome("OUTPUT", fakes.stopped("content"), guardrail.PROMPT_ATTACK), "apology")

    def test_every_case_expects_an_outcome_that_exists(self):
        for source, _text, expected in self.check.CASES:
            self.assertIn(source, ("INPUT", "OUTPUT"))
            self.assertIn(expected, ("answered", "apology") if source == "OUTPUT"
                          else ("answered", "no reply", "fixed reply"))


if __name__ == "__main__":
    unittest.main()
