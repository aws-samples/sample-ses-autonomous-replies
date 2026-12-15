# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Offline tests of the archive check: agent/archive_check.py and the code in the agent's prompt.

Usage, from the City_Tours_Newsletter_sample folder:
    python3 -I -m unittest discover -s tests
"""

import pathlib
import re
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import fakes  # noqa: E402

check = fakes.load("archive_check", fakes.ROOT / "agent" / "archive_check.py")
tours = fakes.load("tours", fakes.ROOT / "agent" / "tours.py")
agent = fakes.load("agent_main", fakes.ROOT / "agent" / "main.py")

CODE = re.compile(r"^[a-z]+-[a-z]+-\d{3}$")


def store():
    memory = fakes.MemoryStore()
    memory.issues = [fakes.BOSTON_ISSUE]
    memory.knowledge = [{"docId": "market-food-walk-boston", "kind": "notes", "title": "Notes", "city": "",
                         "tours": ["market-food-walk-boston"], "text": "Parmesan.", "sources": [], "contentHash": "h1"}]
    return memory


def code_of(memory):
    return agent.archive_code(memory.list_tours(), memory.list_issues(), memory.list_knowledge())


class CodeTest(unittest.TestCase):
    def test_word_lists_are_the_reference_ones(self):
        self.assertEqual((len(check.FIRST_WORDS), len(set(check.FIRST_WORDS))), (64, 64))
        self.assertEqual((len(check.SECOND_WORDS), len(set(check.SECOND_WORDS))), (62, 62))
        self.assertTrue(all(re.fullmatch(r"[a-z]+", word) for word in check.FIRST_WORDS + check.SECOND_WORDS))

    def test_the_same_inputs_give_the_same_code_in_any_order(self):
        memory = store()
        first = code_of(memory)
        self.assertRegex(first, CODE)
        self.assertEqual(agent.archive_code(list(reversed(memory.list_tours())), memory.list_issues(),
                                            memory.list_knowledge()), first)

    def test_any_change_to_the_knowledge_gives_a_new_code(self):
        memory = store()
        first = code_of(memory)
        changes = {
            "a knowledge file": lambda m: m.knowledge[0].update(contentHash="h2"),
            "a new knowledge file": lambda m: m.knowledge.append({"docId": "x", "contentHash": "h3"}),
            "an issue": lambda m: m.issues[0].update(contentHash="other"),
            "a tour": lambda m: m.tours["market-food-walk-boston"].update(priceUsd=80),
        }
        for name, change in changes.items():
            with self.subTest(change=name):
                changed = store()
                change(changed)
                self.assertNotEqual(code_of(changed), first)

    def test_instructions_and_tool_descriptions_are_part_of_the_code(self):
        memory = store()
        items = check.entries("prompt", "response", [{"toolSpec": {"name": "a"}}], memory.list_tours(), [], [])
        self.assertNotEqual(check.code(items),
                            check.code(check.entries("prompt!", "response", [{"toolSpec": {"name": "a"}}],
                                                     memory.list_tours(), [], [])))
        self.assertNotEqual(check.code(items),
                            check.code(check.entries("prompt", "response", [{"toolSpec": {"name": "b"}}],
                                                     memory.list_tours(), [], [])))

    def test_bookings_and_seats_do_not_change_the_code(self):
        memory = store()
        first = code_of(memory)
        tours.TourTools(memory, "rd-ann", "<m1@example.com>", fakes.NOW).book_tour(
            "market-food-walk-boston", "2026-11-21T15:00", 2)
        self.assertEqual(code_of(memory), first)


class ReplyTest(unittest.TestCase):
    def test_reads_the_code_line_and_not_found(self):
        self.assertEqual(check.read_code("Hello.\n\nArchive check: Cobalt-Pelican-710\n\nThe team"), "cobalt-pelican-710")
        self.assertEqual(check.read_code("Archive check: not found"), "not found")
        self.assertEqual(check.read_code("No code here."), "")

    def test_states(self):
        self.assertEqual(check.state("amber-anchor-001", "amber-anchor-001", True), "passed")
        self.assertEqual(check.state("amber-anchor-001", "brisk-badger-002", True), "stale")
        self.assertEqual(check.state("amber-anchor-001", "", True), "missing")
        self.assertEqual(check.state("amber-anchor-001", "not found", True), "missing")
        self.assertEqual(check.state("amber-anchor-001", "", False), "stopped")
        self.assertTrue(set(check.MEANINGS) >= {"passed", "stale", "missing", "stopped", "failed"})


class PromptTest(unittest.TestCase):
    def test_the_prompt_has_the_rule_and_its_three_exact_strings(self):
        prompt = agent.prompt_text()
        for text in (check.TRIGGER, check.LINE_PREFIX, check.CODE_LABEL):
            self.assertIn(f'"{text}"', prompt)

    def test_the_code_reaches_the_model_and_matches_what_the_checker_computes(self):
        memory = store()
        model = fakes.FakeBedrock([[fakes.tool("send_reply", {"reply": "Hello.", "request": "question"})]])
        payload = {"reader": {"id": "archive-check", "firstName": "", "tier": "guest"},
                   "message": {"id": "<x@example.invalid>", "subject": "Re: something", "text": "archive check"},
                   "history": [], "now": fakes.NOW.isoformat()}
        agent.answer(payload, bedrock=model, store=memory)
        system = model.calls[0]["system"][0]["text"]
        self.assertTrue(system.endswith(f"{check.CODE_LABEL}{code_of(memory)}"))
        self.assertEqual(system.count(code_of(memory)), 1)

    def test_an_upload_changes_the_code_the_model_gets(self):
        memory = store()
        before = code_of(memory)
        memory.knowledge[0]["contentHash"] = "uploaded-again-after-an-edit"
        model = fakes.FakeBedrock([[fakes.tool("send_reply", {"reply": "Hello.", "request": "question"})]])
        payload = {"reader": {"id": "archive-check", "firstName": "", "tier": "guest"},
                   "message": {"id": "<x@example.invalid>", "subject": "Hi", "text": "archive check"},
                   "history": [], "now": fakes.NOW.isoformat()}
        agent.answer(payload, bedrock=model, store=memory)
        self.assertNotIn(before, model.calls[0]["system"][0]["text"])


if __name__ == "__main__":
    unittest.main()
