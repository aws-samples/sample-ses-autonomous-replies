# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Offline tests of scripts/seed_data.py: the readers files and the departures.

Usage, from the City_Tours_Newsletter_sample folder:
    python3 -I -m unittest discover -s tests
"""

import pathlib
import sys
import tempfile
import unittest
from datetime import date, datetime, timezone

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import fakes  # noqa: E402

seed = fakes.load("seed_data", fakes.ROOT / "scripts" / "seed_data.py")
EXAMPLES = fakes.ROOT / "data" / "examples"
NOW = datetime(2026, 11, 20, 14, 0, tzinfo=timezone.utc)


def readers_file(text):
    directory = tempfile.TemporaryDirectory()
    path = pathlib.Path(directory.name) / "readers.csv"
    path.write_text(text, encoding="utf-8")
    return directory, path


class ReadersFileTest(unittest.TestCase):
    def test_the_example_files_load(self):
        members = seed.read_readers(EXAMPLES / "members.csv", "member")
        self.assertEqual(members, [{"email": "ann@example.com", "tier": "member", "firstName": "Ann",
                                    "homeCity": "Seattle", "interests": ["food", "street art"]}])
        self.assertEqual(seed.read_readers(EXAMPLES / "newsletter_subscribers.csv", "subscriber")[0]["tier"], "subscriber")
        self.assertEqual(seed.read_readers(EXAMPLES / "guests.csv", "guest")[0]["email"], "carol@example.com")

    def test_addresses_are_lowercased_and_a_guest_needs_no_name(self):
        directory, path = readers_file("Email,First_Name\nDan@Example.COM,\n")
        with directory:
            self.assertEqual(seed.read_readers(path, "guest"), [{"email": "dan@example.com", "tier": "guest", "firstName": ""}])

    def test_bad_rows_are_refused_with_the_line_number(self):
        for text, tier in (("email,first_name\nnot-an-address,Ann\n", "guest"),
                           ("email,first_name\na@example.com;b@example.com,Ann\n", "guest"),
                           ("email,first_name\nann@example.com,\n", "subscriber"),
                           ("email,first_name,home_city,interests\nann@example.com,Ann,,food\n", "member"),
                           ("email,first_name,home_city,interests\nann@example.com,Ann,Seattle,\n", "member")):
            directory, path = readers_file(text)
            with directory, self.subTest(text=text):
                with self.assertRaisesRegex(seed.BadReaders, "line 2"):
                    seed.read_readers(path, tier)

    def test_an_address_in_two_files_keeps_the_higher_tier(self):
        member = {"email": "ann@example.com", "tier": "member", "firstName": "Ann", "homeCity": "Seattle", "interests": ["food"]}
        guest = {"email": "ann@example.com", "tier": "guest", "firstName": ""}
        for groups in (([member], [guest]), ([guest], [member])):
            readers, notes = seed.merge_readers(*groups)
            self.assertEqual(readers, [member])
            self.assertEqual(notes, ["ann@example.com is in more than one file: kept as a member."])


class UpgradeTest(unittest.TestCase):
    MEMBER = {"email": "ann@example.com", "tier": "member", "firstName": "Ann", "homeCity": "Seattle", "interests": ["food"]}

    def test_a_guest_in_the_members_file_becomes_a_member(self):
        fields = seed.upgrade_fields({"tier": "guest", "firstName": ""}, self.MEMBER, NOW)
        self.assertEqual((fields["tier"], fields["newsletter"], fields["firstName"], fields["homeCity"]),
                         ("member", True, "Ann", "Seattle"))

    def test_nobody_is_moved_down_and_a_member_keeps_their_own_profile(self):
        self.assertEqual(seed.upgrade_fields({"tier": "member", "homeCity": "Lyon"}, self.MEMBER, NOW), {})
        self.assertEqual(seed.upgrade_fields({"tier": "member"}, {**self.MEMBER, "tier": "guest"}, NOW), {})

    def test_a_new_member_item_gets_the_newsletter(self):
        item = seed.reader_item(self.MEMBER, NOW)
        self.assertRegex(item["readerId"], r"^rd-[0-9a-f]{16}$")
        self.assertTrue(item["newsletter"])
        self.assertFalse(seed.reader_item({"email": "c@example.com", "tier": "guest", "firstName": ""}, NOW)["newsletter"])


class DeparturesTest(unittest.TestCase):
    def test_members_only_times_are_marked(self):
        walk = next(tour for tour in fakes.catalog() if tour["tourId"] == "market-food-walk-boston")
        saturday = [d for d in seed.departures_for(walk, date(2026, 11, 21), 0)]
        self.assertEqual([(d["startsAt"][11:], d.get("membersOnly", False)) for d in saturday],
                         [("10:00", False), ("15:00", False), ("12:00", True), ("18:30", True)])


if __name__ == "__main__":
    unittest.main()
