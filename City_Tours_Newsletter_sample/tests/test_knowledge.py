# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Offline tests of the knowledge files: scripts/upload_knowledge.py and the agent tools that read them.

Usage, from the City_Tours_Newsletter_sample folder:
    python3 -I -m unittest discover -s tests
"""

import pathlib
import re
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import fakes  # noqa: E402

uploader = fakes.load("upload_knowledge", fakes.ROOT / "scripts" / "upload_knowledge.py")
tours = fakes.load("tours", fakes.ROOT / "agent" / "tours.py")
agent = fakes.load("agent_main", fakes.ROOT / "agent" / "main.py")

NOTE = """---
title: Market Food Walk in Boston, test notes
tours: market-food-walk-boston
---
The shop cat is called Parmesan.
"""


class ParseTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.dir = pathlib.Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def write(self, name, text):
        path = self.dir / name
        path.write_text(text, encoding="utf-8")
        return path

    def test_a_note_is_tied_to_its_tours(self):
        [doc] = uploader.build_documents([self.write("cats.md", NOTE)], tours=fakes.catalog())
        self.assertEqual((doc["docId"], doc["kind"], doc["tours"]), ("cats", "notes", ["market-food-walk-boston"]))
        self.assertEqual(doc["text"], "The shop cat is called Parmesan.")
        self.assertEqual(len(doc["contentHash"]), 64)

    def test_a_note_for_an_unknown_tour_or_about_nothing_is_refused(self):
        for text in (NOTE.replace("market-food-walk-boston", "moon-walk"),
                     NOTE.replace("tours: market-food-walk-boston\n", ""),
                     "No front matter at all."):
            with self.subTest(text=text[:40]), self.assertRaises(uploader.NotUploadable):
                uploader.build_documents([self.write("bad.md", text)], tours=fakes.catalog())

    def test_a_note_about_a_city_needs_no_tours(self):
        text = NOTE.replace("tours: market-food-walk-boston\n", "city: Lisbon\n")
        [doc] = uploader.build_documents([self.write("lisbon.md", text)], tours=fakes.catalog())
        self.assertEqual((doc["kind"], doc["city"], doc["tours"]), ("notes", "Lisbon", []))

    def test_two_files_with_one_id_are_refused(self):
        folder = self.dir / "notes"
        folder.mkdir()
        (folder / "a.md").write_text(NOTE.replace("---\ntitle", "---\nid: same\ntitle"))
        (folder / "b.md").write_text(NOTE.replace("---\ntitle", "---\nid: same\ntitle"))
        with self.assertRaises(uploader.NotUploadable):
            uploader.build_documents([folder], tours=fakes.catalog())

    def test_the_sample_notes_in_the_repository_upload(self):
        docs = uploader.build_documents([fakes.ROOT / "knowledge"], tours=fakes.catalog())
        self.assertEqual(sorted(doc["docId"] for doc in docs), ["art-culture-bike-paris", "market-food-walk-boston"])


class AgentNotesTest(unittest.TestCase):
    def setUp(self):
        self.store = fakes.MemoryStore()
        self.store.knowledge = [
            {"docId": "market-food-walk-boston", "kind": "notes", "title": "Guide notes", "city": "",
             "tours": ["market-food-walk-boston"], "text": "The shop cat is called Parmesan.", "sources": []},
            {"docId": "lisbon-notes", "kind": "notes", "title": "Lisbon, guide notes", "city": "Lisbon",
             "tours": [], "text": "One guide says the tram fare is EUR 3.10.", "sources": []},
        ]
        self.tools = tours.TourTools(self.store, "rd-ann", "<m1@example.com>", fakes.NOW)

    def test_tour_details_carry_that_tours_notes_only(self):
        details = self.tools.run("get_tour_details", {"tourId": "market-food-walk-boston"})
        self.assertEqual([note["docId"] for note in details["notes"]], ["market-food-walk-boston"])
        self.assertEqual(self.tools.run("get_tour_details", {"tourId": "market-food-walk-paris"})["notes"], [])

    def test_read_notes_lists_and_reads(self):
        listed = self.tools.read_notes()["notes"]
        self.assertEqual([doc["docId"] for doc in listed], ["lisbon-notes", "market-food-walk-boston"])
        self.assertNotIn("text", listed[0])
        read = self.tools.run("read_notes", {"docId": "lisbon-notes"})
        self.assertEqual(read["text"], "One guide says the tram fare is EUR 3.10.")
        self.assertIn("error", self.tools.read_notes("missing"))

    def test_every_tool_call_and_note_read_is_recorded(self):
        self.tools.run("get_tour_details", {"tourId": "market-food-walk-boston"})
        self.tools.run("read_notes", {"docId": "lisbon-notes"})
        self.tools.run("list_tours", {})
        self.assertEqual(self.tools.consulted, ["get_tour_details:market-food-walk-boston",
                                                "notes:market-food-walk-boston", "read_notes:lisbon-notes", "list_tours"])

    def test_the_answer_reports_what_it_consulted(self):
        model = fakes.FakeBedrock([
            [fakes.tool("get_tour_details", {"tourId": "market-food-walk-boston"})],
            [fakes.tool("send_reply", {"reply": "Hello Ann, the cat is Parmesan.", "request": "question"})],
        ])
        payload = {"reader": {"id": "rd-ann", "firstName": "Ann", "tier": "subscriber"},
                   "message": {"id": "<m1@example.com>", "subject": "Re: something", "text": "What is the cat called?"},
                   "history": [], "now": fakes.NOW.isoformat()}
        result = agent.answer(payload, bedrock=model, store=self.store)
        self.assertEqual(result["consulted"], ["get_tour_details:market-food-walk-boston", "notes:market-food-walk-boston"])

    def test_the_prompt_says_how_to_join_the_club(self):
        self.assertIn('reply "join the club"', agent.prompt_text())

    def test_the_prompt_forbids_filling_gaps_from_the_models_own_knowledge(self):
        prompt = agent.prompt_text()
        self.assertIn("Never fill a gap from what you know yourself.", prompt)
        self.assertIn("read_notes", prompt)

    def test_the_developer_notes_in_the_prompt_file_never_reach_the_model(self):
        model = fakes.FakeBedrock([[fakes.tool("send_reply", {"reply": "Hello Ann.", "request": "question"})]])
        payload = {"reader": {"id": "rd-ann", "firstName": "Ann", "tier": "subscriber"},
                   "message": {"id": "<m1@example.com>", "subject": "Hi", "text": "Hello"},
                   "history": [], "now": fakes.NOW.isoformat()}
        agent.answer(payload, bedrock=model, store=self.store)
        system = model.calls[0]["system"][0]["text"]
        self.assertTrue(system.startswith("# AnyCompany City Tours email assistant"))
        self.assertNotIn("<!--", system)
        self.assertNotIn("Notes for developers", system)

    def test_every_tool_the_prompt_names_exists(self):
        # Every name with an underscore in what the model reads is a tool. subscribe and unsubscribe
        # have none, and the prompt names them as tools.
        prompt = agent.prompt_text()
        named = set(re.findall(r"\b[a-z]+(?:_[a-z]+)+\b", prompt))
        named |= set(re.findall(r"\b(?:call|with) (subscribe|unsubscribe)\b", prompt))
        specs = {spec["toolSpec"]["name"] for spec in tours.TOOL_SPECS} | {agent.REPLY_TOOL_NAME}
        self.assertTrue({"book_tour", "send_issue", "subscribe", "unsubscribe"} <= named, named)
        self.assertLessEqual(named, specs, named - specs)


if __name__ == "__main__":
    unittest.main()
