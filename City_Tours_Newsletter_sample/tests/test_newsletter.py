# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Offline tests of scripts/newsletter.py: the issue files and the email built from them.

Usage, from the City_Tours_Newsletter_sample folder:
    python3 -I -m unittest discover -s tests
"""

import json
import pathlib
import re
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import fakes  # noqa: E402

newsletter = fakes.load("newsletter", fakes.ROOT / "scripts" / "newsletter.py")


def boston(first_name="Ann"):
    return newsletter.render(newsletter.load_issue("boston-01"), first_name, fakes.catalog())


class IssueFilesTest(unittest.TestCase):
    def test_every_issue_loads(self):
        for folder in sorted(newsletter.ISSUES_DIR.iterdir()):
            if (folder / "issue.json").exists():
                with self.subTest(issue=folder.name):
                    issue = newsletter.load_issue(folder.name)
                    self.assertIn(issue["city"], {tour["city"] for tour in fakes.catalog()})

    def test_content_ids_are_unique_and_fit_the_ses_rules(self):
        cids = [image["cid"] for image in boston()["images"]]
        self.assertEqual(len(cids), len(set(cids)))
        for cid in cids:
            self.assertTrue(1 <= len(cid) <= 78 and not re.search(r"[<>\s]", cid), cid)

    def test_an_image_over_its_size_limit_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = pathlib.Path(directory) / "big-01"
            (folder / "images").mkdir(parents=True)
            (folder / "images" / "hero.jpg").write_bytes(b"x" * (newsletter.MAX_HERO_BYTES + 1))
            (folder / "issue.json").write_text(json.dumps({
                "issue": 1, "city": "Boston", "title": "t", "subtitle": "s",
                "hero": {"file": "images/hero.jpg", "alt": "a"}, "sections": [], "tours": {"heading": "h", "intro": "i"},
            }))
            with self.assertRaises(ValueError):
                newsletter.load_issue("big-01", pathlib.Path(directory))


class RenderTest(unittest.TestCase):
    def test_every_cid_in_the_html_has_an_attachment(self):
        email = boston()
        used = set(re.findall(r'src="cid:([^"]+)"', email["html"]))
        self.assertEqual(used, {image["cid"] for image in email["images"]})
        self.assertEqual(len(used), 5)

    def test_lists_only_the_issues_city_under_the_agents_headings(self):
        email = boston()
        boston_names = {t["name"] for t in fakes.catalog() if t["city"] == "Boston"}
        self.assertEqual(email["text"].count("- City Highlights Bus Tour:"), 1)
        for name in boston_names:
            self.assertIn(name, email["html"])
        self.assertNotIn("Paris", email["html"])
        self.assertIn("Most popular", email["html"])
        self.assertIn("Small specialty tours", email["html"])

    def test_each_city_gets_its_own_six_tours(self):
        # The tour names are the same in both cities, so check the tours themselves.
        for city in ("Boston", "Paris"):
            with self.subTest(city=city):
                grouped = [tour for _label, tours in newsletter.tour_groups(fakes.catalog(), city) for tour in tours]
                self.assertEqual(len(grouped), 6)
                self.assertEqual({tour["city"] for tour in grouped}, {city})

    def test_the_paris_issue_renders_with_its_four_images(self):
        email = newsletter.render(newsletter.load_issue("paris-02"), "Ann", fakes.catalog())
        self.assertTrue(email["text"].startswith("AnyCompany City Tours · Issue No. 2 · Paris\n"))
        self.assertEqual(set(re.findall(r'src="cid:([^"]+)"', email["html"])),
                         {"hero.2@city-tours", "section-1.2@city-tours", "section-2.2@city-tours", "tours.2@city-tours"})
        self.assertIn("Start times are Paris time.", email["html"])

    def test_tour_facts_give_local_start_times_and_the_quoted_trip(self):
        tours = {t["tourId"]: t for t in fakes.catalog()}
        self.assertEqual(newsletter.tour_facts(tours["market-food-walk-boston"]),
                         "3 hours · 79 USD per person · Tue to Sun at 10:00 and 15:00")
        self.assertEqual(newsletter.tour_facts(tours["street-art-small-group-boston"]),
                         "2 hours · 49 USD per person · Sat and Sun at 16:00")
        self.assertIn("quoted by our team", newsletter.tour_facts(tours["private-driver-day-trip-boston"]))

    def test_text_is_escaped(self):
        email = boston('<b>Ann</b> & "co"')
        self.assertIn("Hello &lt;b&gt;Ann&lt;/b&gt; &amp; &quot;co&quot;,", email["html"])
        self.assertNotIn("<b>Ann</b>", email["html"])

    def test_the_text_part_has_no_markup(self):
        text = boston()["text"]
        self.assertTrue(text.startswith("AnyCompany City Tours · Issue No. 1 · Boston\n"))
        self.assertIn("Hello Ann,", text)
        self.assertIn(newsletter.CLOSING_HEADING, text)
        self.assertIn("↩ THIS EMAIL TALKS BACK", text)
        self.assertNotRegex(text, r"<[a-zA-Z/]")

    def test_the_html_stays_under_gmails_clipping_size(self):
        self.assertLess(len(boston()["html"].encode("utf-8")), newsletter.MAX_HTML_BYTES)

    def test_a_preview_points_the_images_at_their_files(self):
        issue = newsletter.load_issue("boston-01")
        email = newsletter.render(issue, "Ann", fakes.catalog(), image_src=lambda image: image["path"].as_uri())
        self.assertNotIn("cid:", email["html"])
        self.assertIn("file://", email["html"])

    def test_an_intro_follows_the_greeting_escaped(self):
        email = newsletter.render(newsletter.load_issue("boston-01"), "there", fakes.catalog(),
                                  intro=["Here is the issue you requested.", 'Reply "subscribe" <for more>.'])
        html, text = email["html"], email["text"]
        self.assertLess(html.index("Hello there,"), html.index("Here is the issue you requested."))
        self.assertIn("Reply &quot;subscribe&quot; &lt;for more&gt;.", html)
        self.assertIn("Hello there,\n\nHere is the issue you requested.\n\nReply \"subscribe\" <for more>.", text)
        self.assertNotIn("Here is the issue", boston()["html"])


class ReplyPromptTest(unittest.TestCase):
    """The newsletter demonstrates Autonomous Replies, so every part of it asks for a reply."""

    ISSUES = ("boston-01", "paris-02")
    BOOKING = re.compile(r"Book the ([A-Z][A-Za-z -]+?) in (Boston|Paris) on "
                         r"(Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday) at (\d\d:\d\d) for (\d+)")

    def test_every_section_ends_with_a_reply_prompt(self):
        for name in self.ISSUES:
            issue = newsletter.load_issue(name)
            with self.subTest(issue=name):
                self.assertTrue(all(section.get("reply") for section in issue["sections"]))
                html = newsletter.render(issue, "Ann", fakes.catalog())["html"]
                self.assertEqual(html.count("border-left:4px solid #0F5F63;border-radius:6px"), len(issue["sections"]))

    def test_every_tour_card_offers_a_ready_made_reply(self):
        for name in self.ISSUES:
            with self.subTest(issue=name):
                html = newsletter.render(newsletter.load_issue(name), "Ann", fakes.catalog())["html"]
                # The tour cards' reply line. The Member Perks callout has one too, in its own colour.
                self.assertEqual(html.count('color:#0F5F63"><strong>↩ Reply</strong>'), 6)

    def test_booking_examples_use_departures_the_tours_really_have(self):
        tours = {tour["tourId"]: tour for tour in fakes.catalog()}
        self.assertEqual(newsletter.booking_example(tours["market-food-walk-boston"]),
                         "Book the Market Food Walk in Boston on Saturday at 10:00 for 2")
        self.assertEqual(newsletter.booking_example(tours["design-district-shopping-paris"]),
                         "Book the Design District Shopping Walk in Paris on Saturday at 11:00 for 2")
        self.assertEqual(newsletter.booking_example(tours["private-driver-day-trip-paris"]),
                         "Quote me a Private Driver Day Trip in Paris for 4")

    def test_every_booking_in_the_copy_names_a_real_departure(self):
        # Copy and generated examples alike: the tour runs that day at that time, for that many.
        by_name = {(tour["name"], tour["city"]): tour for tour in fakes.catalog()}
        days = dict(zip(("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"),
                        newsletter.WEEKDAYS))
        found = 0
        for name in self.ISSUES:
            email = newsletter.render(newsletter.load_issue(name), "Ann", fakes.catalog())
            for tour_name, city, day, time, size in self.BOOKING.findall(email["text"]):
                found += 1
                with self.subTest(issue=name, booking=f"{tour_name} {city} {day} {time} {size}"):
                    tour = by_name[(tour_name, city)]
                    self.assertTrue(tour["bookable"])
                    self.assertIn(days[day], tour["days"])
                    self.assertIn(time, tour["times"])
                    self.assertLessEqual(int(size), tour["maxPartySize"])
        self.assertGreaterEqual(found, 12)

    def test_the_banner_preheader_and_footer_invite_a_reply_and_name_the_ai(self):
        email = boston()
        self.assertIn("This email talks back", email["html"])
        self.assertIn("This email talks back. Reply with any question", email["html"])  # preheader
        self.assertIn("an AI agent reads your reply", email["html"])
        self.assertIn("Try one of these:", email["text"])

    def test_every_booking_in_the_member_version_names_a_real_departure(self):
        by_name = {(tour["name"], tour["city"]): tour for tour in fakes.catalog()}
        for name in self.ISSUES:
            email = newsletter.render(newsletter.load_issue(name), "Ann", fakes.catalog(), tier="member")
            for tour_name, city, _day, time, _size in self.BOOKING.findall(email["text"]):
                tour = by_name[(tour_name, city)]
                self.assertIn(time, tour["times"] + tour.get("memberTimes", []))

    def test_a_section_reply_prompt_is_escaped(self):
        issue = newsletter.load_issue("boston-01")
        issue["sections"][0]["reply"] = "<script>x</script>"
        self.assertIn("&lt;script&gt;", newsletter.render(issue, "Ann", fakes.catalog())["html"])



class MemberPerksTest(unittest.TestCase):
    """Each tier gets its own Member Perks callout, listing the perks the agent applies."""

    def test_subscribers_are_asked_to_join(self):
        email = boston()
        self.assertIn("Member Perks: join the club, it&#x27;s free", email["html"])
        self.assertIn("↩ Reply “Join the club”", email["text"])
        self.assertIn("No address, no phone number, no card.", email["text"])

    def test_members_are_offered_a_members_only_departure(self):
        email = newsletter.render(newsletter.load_issue("paris-02"), "Ann", fakes.catalog(), tier="member")
        self.assertIn("MEMBER PERKS: THEY'RE ALL YOURS", email["text"])
        self.assertIn("↩ Reply “Book the Market Food Walk in Paris on Saturday at 18:30 for 2”", email["text"])
        self.assertNotIn("Join the club", email["text"])

    def test_the_callout_lists_the_perks_the_agent_applies(self):
        tours = fakes.load("tours", fakes.ROOT / "agent" / "tours.py")
        self.assertEqual(newsletter.member_perks(), tours.member_perks())
        for perk in tours.member_perks():
            self.assertIn(f"- {perk}", boston()["text"])

    def test_the_callout_is_not_counted_as_a_section_prompt_and_keeps_the_size_limit(self):
        for tier in ("member", "subscriber"):
            html = newsletter.render(newsletter.load_issue("boston-01"), "Ann", fakes.catalog(), tier=tier)["html"]
            self.assertEqual(html.count("border-left:4px solid #9A6A14"), 1)
            self.assertLess(len(html.encode("utf-8")), newsletter.MAX_HTML_BYTES)


if __name__ == "__main__":
    unittest.main()
