# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Offline tests of agent/tours.py: the checks on every tool call the model makes.

Usage, from the City_Tours_Newsletter_sample folder:
    python3 -I -m unittest discover -s tests
"""

import pathlib
import sys
import unittest
from collections import Counter
from datetime import datetime
from zoneinfo import ZoneInfo

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import fakes  # noqa: E402

tours = fakes.load("tours", fakes.ROOT / "agent" / "tours.py")

ANN = "rd-ann"
BOB = "rd-bob"
SATURDAY = "2026-11-21"


def tools_for(store, reader=ANN, message="<m1@example.com>", now=fakes.NOW, tier="subscriber", membership=None,
              sender_authenticated=True):
    return tours.TourTools(store, reader, message, now, tier=tier, membership=membership,
                           sender_authenticated=sender_authenticated)


class AvailabilityTest(unittest.TestCase):
    def setUp(self):
        self.store = fakes.MemoryStore()
        self.tools = tools_for(self.store)

    def test_lists_departures_with_room_and_marks_the_members_only_ones(self):
        result = self.tools.check_availability("market-food-walk-boston", SATURDAY, 2)
        self.assertEqual([(d["startsAt"], d.get("membersOnly", False)) for d in result["departures"]],
                         [("2026-11-21T10:00", False), ("2026-11-21T12:00", True),
                          ("2026-11-21T15:00", False), ("2026-11-21T18:30", True)])
        self.assertFalse(result["departures"][1]["bookableByThisReader"])
        self.assertEqual((result["pricePerPersonUsd"], result["memberDiscountPercent"]), ("79.00", 0))

    def test_leaves_out_full_departures(self):
        self.store._departures[("market-food-walk-boston", "2026-11-21T10:00")]["seatsLeft"] = 1
        result = self.tools.check_availability("market-food-walk-boston", SATURDAY, 2)
        self.assertEqual([d["startsAt"] for d in result["departures"]],
                         ["2026-11-21T12:00", "2026-11-21T15:00", "2026-11-21T18:30"])

    def test_leaves_out_departures_inside_the_notice_period(self):
        # 09:00 now and two hours' notice: the 09:30 bus has gone, the 13:00 one has not.
        result = self.tools.check_availability("city-highlights-bus-boston", "2026-11-20", 1)
        self.assertEqual([d["startsAt"] for d in result["departures"]],
                         ["2026-11-20T13:00", "2026-11-20T16:00"])

    def test_refuses_dates_outside_the_booking_window(self):
        self.assertIn("error", self.tools.check_availability("market-food-walk-boston", "2026-11-19", 2))
        self.assertIn("error", self.tools.check_availability("market-food-walk-boston", "2027-01-30", 2))
        self.assertIn("error", self.tools.check_availability("market-food-walk-boston", "Saturday", 2))
        self.assertIn("error", self.tools.check_availability("market-food-walk-boston", "2026-02-30", 2))

    def test_refuses_party_sizes_the_tour_does_not_take(self):
        self.assertIn("error", self.tools.check_availability("street-art-small-group-boston", SATURDAY, 5))
        self.assertIn("error", self.tools.check_availability("market-food-walk-boston", SATURDAY, 0))
        self.assertIn("error", self.tools.check_availability("market-food-walk-boston", SATURDAY, "2"))
        self.assertIn("error", self.tools.check_availability("market-food-walk-boston", SATURDAY, True))

    def test_private_driver_trip_is_handed_to_a_person(self):
        result = self.tools.check_availability("private-driver-day-trip-boston", SATURDAY, 2)
        self.assertTrue(result.get("handOff"))

    def test_unknown_tour(self):
        self.assertIn("error", self.tools.check_availability("moon-walk", SATURDAY, 2))


class BookingTest(unittest.TestCase):
    def setUp(self):
        self.store = fakes.MemoryStore()
        self.tools = tools_for(self.store)

    def test_books_and_takes_the_seats(self):
        result = self.tools.book_tour("market-food-walk-boston", "2026-11-21T15:00", 2)
        self.assertTrue(result["booked"])
        self.assertRegex(result["bookingId"], tours.BOOKING_ID_FORMAT)
        self.assertEqual(result["totalUsd"], "158.00")
        self.assertEqual(self.store.seats("market-food-walk-boston", "2026-11-21T15:00"), 10)
        self.assertEqual(self.store.get_booking(result["bookingId"])["readerId"], ANN)
        self.assertEqual(self.tools.booking_ids, [result["bookingId"]])

    def test_the_same_request_again_books_nothing_more(self):
        first = self.tools.book_tour("market-food-walk-boston", "2026-11-21T15:00", 2)
        again = tools_for(self.store, message="<m2@example.com>").book_tour("market-food-walk-boston", "2026-11-21T15:00", 2)
        self.assertTrue(again["alreadyBooked"])
        self.assertEqual(again["bookingId"], first["bookingId"])
        self.assertEqual(self.store.seats("market-food-walk-boston", "2026-11-21T15:00"), 10)

    def test_two_readers_get_separate_bookings(self):
        ann = self.tools.book_tour("market-food-walk-boston", "2026-11-21T15:00", 2)
        bob = tools_for(self.store, reader=BOB).book_tour("market-food-walk-boston", "2026-11-21T15:00", 2)
        self.assertNotEqual(ann["bookingId"], bob["bookingId"])
        self.assertEqual(self.store.seats("market-food-walk-boston", "2026-11-21T15:00"), 8)

    def test_not_enough_seats(self):
        self.store._departures[("market-food-walk-boston", "2026-11-21T15:00")]["seatsLeft"] = 1
        result = self.tools.book_tour("market-food-walk-boston", "2026-11-21T15:00", 2)
        self.assertIn("error", result)
        self.assertEqual(self.store.seats("market-food-walk-boston", "2026-11-21T15:00"), 1)
        self.assertEqual(self.store.bookings, {})

    def test_refuses_a_time_with_no_departure(self):
        self.assertIn("error", self.tools.book_tour("market-food-walk-boston", "2026-11-21T13:00", 2))
        self.assertIn("error", self.tools.book_tour("market-food-walk-boston", "2026-11-21 15:00", 2))

    def test_refuses_a_departure_inside_the_notice_period(self):
        self.assertIn("error", self.tools.book_tour("city-highlights-bus-boston", "2026-11-20T09:30", 2))

    def test_private_driver_trip_cannot_be_booked(self):
        self.assertTrue(self.tools.book_tour("private-driver-day-trip-boston", "2026-11-21T09:00", 2).get("handOff"))


class CancelTest(unittest.TestCase):
    def setUp(self):
        self.store = fakes.MemoryStore()
        self.tools = tools_for(self.store)
        self.booking = self.tools.book_tour("art-culture-bike-boston", "2026-11-21T10:00", 3)["bookingId"]

    def test_cancels_and_gives_the_seats_back(self):
        result = tools_for(self.store).cancel_booking(self.booking)
        self.assertTrue(result["cancelled"])
        self.assertEqual(self.store.seats("art-culture-bike-boston", "2026-11-21T10:00"), 10)

    def test_another_reader_cannot_cancel_it(self):
        result = tools_for(self.store, reader=BOB).cancel_booking(self.booking)
        self.assertIn("error", result)
        self.assertEqual(self.store.get_booking(self.booking)["status"], "CONFIRMED")

    def test_cancelling_twice_changes_nothing_the_second_time(self):
        tools_for(self.store).cancel_booking(self.booking)
        self.assertIn("error", tools_for(self.store).cancel_booking(self.booking))
        self.assertEqual(self.store.seats("art-culture-bike-boston", "2026-11-21T10:00"), 10)

    def test_a_cancelled_departure_can_be_booked_again(self):
        tools_for(self.store).cancel_booking(self.booking)
        result = tools_for(self.store).book_tour("art-culture-bike-boston", "2026-11-21T10:00", 2)
        self.assertTrue(result["booked"])
        self.assertEqual(self.store.seats("art-culture-bike-boston", "2026-11-21T10:00"), 8)

    def test_unknown_and_malformed_references(self):
        self.assertIn("error", self.tools.cancel_booking("BK-0000000000"))
        self.assertIn("error", self.tools.cancel_booking("anything"))

    def test_lists_only_the_readers_upcoming_bookings(self):
        tools_for(self.store, reader=BOB).book_tour("market-food-walk-boston", "2026-11-21T15:00", 1)
        self.assertEqual([b["bookingId"] for b in tools_for(self.store).list_my_bookings()["bookings"]],
                         [self.booking])


class ToolDispatchTest(unittest.TestCase):
    def test_unknown_tool_and_missing_arguments_are_errors(self):
        tools = tools_for(fakes.MemoryStore())
        self.assertIn("error", tools.run("delete_everything", {}))
        self.assertIn("error", tools.run("book_tour", {}))
        self.assertIn("error", tools.run("book_tour", "not an object"))

    def test_every_tool_spec_has_a_handler(self):
        tools = tools_for(fakes.MemoryStore())
        for spec in tours.TOOL_SPECS:
            result = tools.run(spec["toolSpec"]["name"], {})
            self.assertNotIn("There is no tool", result.get("error", ""))

    def test_list_tours_covers_the_catalog(self):
        listed = tools_for(fakes.MemoryStore()).list_tours()["tours"]
        self.assertEqual(len(listed), 12)
        self.assertEqual(Counter(tour["city"] for tour in listed), {"Boston": 6, "Paris": 6})

    def test_tools_say_which_tours_are_specialty_tours(self):
        # Readers quote the newsletter's "small specialty tours" heading.
        tools = tools_for(fakes.MemoryStore())
        specialty = sorted(t["tourId"] for t in tools.list_tours()["tours"]
                           if t["city"] == "Paris" and t["featured"] == "specialty")
        self.assertEqual(specialty, ["private-driver-day-trip-paris", "street-art-small-group-paris"])
        self.assertEqual(tools.get_tour_details("private-driver-day-trip-paris")["featured"], "specialty")


class NewsletterToolTest(unittest.TestCase):
    def setUp(self):
        self.store = fakes.MemoryStore()
        self.store.issues = [fakes.BOSTON_ISSUE]
        self.tools = tools_for(self.store)

    def test_lists_the_published_issues(self):
        self.assertEqual(self.tools.read_newsletter(), {"issues": [
            {"issueId": "boston-01", "issue": 1, "city": "Boston", "title": fakes.BOSTON_ISSUE["title"]}]})

    def test_reads_one_issue_as_text(self):
        result = self.tools.run("read_newsletter", {"issueId": "boston-01"})
        self.assertIn("## The one-day route", result["text"])
        self.assertIn("brick rowhouses", result["text"])

    def test_an_unknown_issue_is_an_error_and_no_table_means_no_issues(self):
        self.assertIn("error", self.tools.read_newsletter("paris-99"))
        self.assertEqual(tools_for(fakes.MemoryStore()).read_newsletter(), {"issues": []})


class CityTimeTest(unittest.TestCase):
    """Each tour's departures are local times in its own city."""

    def setUp(self):
        self.store = fakes.MemoryStore()

    def test_every_tour_has_a_city_and_a_real_time_zone(self):
        for tour in fakes.catalog():
            self.assertTrue(tour["city"], tour["tourId"])
            ZoneInfo(tour["timeZone"])

    def test_the_notice_period_uses_the_tours_city(self):
        # 09:00 in Boston is 15:00 in Paris. With two hours' notice the Boston ride at 14:00
        # is open, and both of Friday's Paris rides have gone.
        boston = tools_for(self.store).check_availability("art-culture-bike-boston", "2026-11-20", 1)
        paris = tools_for(self.store).check_availability("art-culture-bike-paris", "2026-11-20", 1)
        self.assertEqual([d["startsAt"] for d in boston["departures"]], ["2026-11-20T14:00"])
        self.assertEqual(paris["departures"], [])
        self.assertEqual((paris["city"], paris["timeZone"]), ("Paris", "Europe/Paris"))

    def test_today_is_the_date_in_the_tours_city(self):
        # 20:00 Friday in Boston is 02:00 Saturday in Paris, so Friday is past in Paris only.
        evening = datetime(2026, 11, 20, 20, 0, tzinfo=fakes.BOSTON)
        self.assertNotIn("error", tools_for(self.store, now=evening)
                         .check_availability("city-highlights-bus-boston", "2026-11-20", 1))
        self.assertIn("error", tools_for(self.store, now=evening)
                      .check_availability("city-highlights-bus-paris", "2026-11-20", 1))

    def test_a_booking_keeps_its_city_and_time_zone(self):
        result = tools_for(self.store).book_tour("market-food-walk-paris", "2026-11-21T15:00", 2)
        self.assertEqual(result["city"], "Paris")
        stored = self.store.get_booking(result["bookingId"])
        self.assertEqual((stored["city"], stored["timeZone"]), ("Paris", "Europe/Paris"))

    def test_the_same_tour_in_two_cities_is_two_bookings(self):
        boston = tools_for(self.store).book_tour("market-food-walk-boston", "2026-11-21T15:00", 2)
        paris = tools_for(self.store).book_tour("market-food-walk-paris", "2026-11-21T15:00", 2)
        self.assertNotEqual(boston["bookingId"], paris["bookingId"])
        self.assertEqual(self.store.seats("market-food-walk-boston", "2026-11-21T15:00"), 10)
        self.assertEqual(self.store.seats("market-food-walk-paris", "2026-11-21T15:00"), 10)

    def test_a_paris_tour_cannot_be_cancelled_once_it_has_started_in_paris(self):
        booking = tools_for(self.store).book_tour("art-culture-bike-paris", "2026-11-21T10:00", 1)["bookingId"]
        # 04:30 Saturday in Boston is 10:30 in Paris: the ride has started.
        later = datetime(2026, 11, 21, 4, 30, tzinfo=fakes.BOSTON)
        self.assertIn("error", tools_for(self.store, now=later).cancel_booking(booking))
        self.assertEqual(self.store.get_booking(booking)["status"], "CONFIRMED")

    def test_bookings_are_listed_in_the_order_they_happen(self):
        # 15:00 in Paris on Saturday is 09:00 in Boston, before the 10:00 Boston walk.
        tools_for(self.store).book_tour("market-food-walk-boston", "2026-11-21T10:00", 1)
        tools_for(self.store).book_tour("market-food-walk-paris", "2026-11-21T15:00", 1)
        listed = tools_for(self.store).list_my_bookings()["bookings"]
        self.assertEqual([(b["city"], b["startsAt"]) for b in listed],
                         [("Paris", "2026-11-21T15:00"), ("Boston", "2026-11-21T10:00")])

    def test_a_time_without_an_offset_is_refused(self):
        with self.assertRaises(ValueError):
            tours.TourTools(self.store, ANN, "<m1@example.com>", datetime(2026, 11, 20, 9, 0))


class TierTest(unittest.TestCase):
    """The club's perks, applied by the tools from the tier the readers table gives."""

    def setUp(self):
        self.store = fakes.MemoryStore()

    def test_members_book_further_ahead(self):
        # 25 days ahead: inside the members' 30 days and outside everyone else's 21.
        day = "2026-12-15"
        self.assertTrue(tools_for(self.store, tier="member").check_availability("market-food-walk-boston", day, 2)
                        ["departures"])
        refused = tools_for(self.store).check_availability("market-food-walk-boston", day, 2)
        self.assertIn("error", refused)
        self.assertIn("30 days ahead", refused["memberPerk"])
        self.assertNotIn("memberPerk", tools_for(self.store, tier="member")
                         .check_availability("market-food-walk-boston", "2027-01-30", 2))

    def test_members_get_the_discount_on_the_booking(self):
        result = tools_for(self.store, tier="member").book_tour("market-food-walk-boston", "2026-11-21T15:00", 2)
        self.assertEqual((result["totalUsd"], result["memberDiscountPercent"]), ("142.20", 10))
        stored = self.store.get_booking(result["bookingId"])
        self.assertEqual((stored["tier"], stored["totalUsd"], stored["discountPercent"]), ("member", "142.20", 10))

    def test_only_members_book_the_members_only_departures(self):
        for tier in ("subscriber", "guest"):
            with self.subTest(tier=tier):
                refused = tools_for(self.store, tier=tier).book_tour("market-food-walk-boston", "2026-11-21T18:30", 2)
                self.assertTrue(refused["membersOnly"])
                self.assertIn("join the club", refused["joinClub"])
        self.assertEqual(self.store.seats("market-food-walk-boston", "2026-11-21T18:30"), 12)
        booked = tools_for(self.store, tier="member").book_tour("market-food-walk-boston", "2026-11-21T18:30", 2)
        self.assertTrue(booked["booked"])

    def test_tours_and_details_show_the_members_only_times(self):
        tools = tools_for(self.store, tier="guest")
        listed = {tour["tourId"]: tour for tour in tools.list_tours()["tours"]}
        self.assertEqual(listed["market-food-walk-paris"]["membersOnlyTimes"], ["12:00", "18:30"])
        self.assertEqual(listed["city-highlights-bus-boston"]["membersOnlyTimes"], [])
        self.assertEqual(tools.list_tours()["readerTier"], "guest")
        self.assertEqual(tools.get_tour_details("market-food-walk-boston")["membersOnlyTimes"], ["12:00", "18:30"])

    def test_club_perks_lists_the_four_perks(self):
        perks = tools_for(self.store).run("club_perks", {})
        self.assertFalse(perks["isMember"])
        self.assertEqual(len(perks["perks"]), 4)
        self.assertEqual(perks["perks"], tours.member_perks())

    def test_an_unknown_tier_is_refused(self):
        with self.assertRaises(ValueError):
            tools_for(self.store, tier="platinum")


class JoinClubTest(unittest.TestCase):
    def setUp(self):
        self.store = fakes.MemoryStore()
        self.joined = []
        self.tools = tools_for(self.store, tier="guest", membership=self.joined.append)

    def join(self, **changes):
        arguments = {"firstName": "Ann", "homeCity": "Seattle", "interests": ["food", "street art"], "consent": True}
        return self.tools.run("join_club", {**arguments, **changes})

    def test_joining_records_the_profile_and_the_perks_apply_at_once(self):
        self.assertTrue(self.join()["joined"])
        self.assertEqual(self.joined, [{"firstName": "Ann", "homeCity": "Seattle", "interests": ["food", "street art"]}])
        self.assertEqual(self.tools.tier, "member")
        booked = self.tools.book_tour("market-food-walk-boston", "2026-11-21T18:30", 1)
        self.assertEqual(booked["totalUsd"], "71.10")

    def test_no_consent_no_membership(self):
        for consent in (False, "yes", None):
            with self.subTest(consent=consent):
                self.assertIn("consent", self.join(consent=consent)["error"])
        self.assertEqual((self.joined, self.tools.tier), ([], "guest"))

    def test_the_profile_is_checked(self):
        for changes in ({"firstName": ""}, {"firstName": "Ann123"}, {"firstName": "A" * 41},
                        {"homeCity": ""}, {"interests": []}, {"interests": ["x"] * 6}, {"interests": ["y" * 41]}):
            with self.subTest(changes=changes):
                self.assertIn("error", self.join(**changes))
        self.assertEqual(self.joined, [])

    def test_interests_given_as_one_string_are_split(self):
        self.join(interests="food, street art")
        self.assertEqual(self.joined[0]["interests"], ["food", "street art"])

    def test_a_member_joining_again_changes_nothing(self):
        member = tools_for(self.store, tier="member", membership=self.joined.append)
        self.assertTrue(member.run("join_club", {"consent": True})["alreadyMember"])
        self.assertEqual(self.joined, [])

    def test_without_a_membership_callback_joining_is_unavailable(self):
        tools = tools_for(self.store, tier="guest")
        result = tools.run("join_club", {"firstName": "Ann", "homeCity": "Seattle", "interests": ["food"], "consent": True})
        self.assertIn("error", result)
        self.assertEqual(tools.tier, "guest")


class IssueToolsTest(unittest.TestCase):
    def setUp(self):
        self.store = fakes.MemoryStore()
        self.store.issues = [fakes.BOSTON_ISSUE]
        self.sent, self.subscribed = [], []

        def send(issue_id, tier, tour_items):
            self.sent.append((issue_id, tier, len(tour_items)))
            return {"sent": True, "issueId": issue_id}

        self.tools = tours.TourTools(self.store, ANN, "<m1@example.com>", fakes.NOW, tier="guest",
                                     issue_sender=send, subscription=self.subscribed.append,
                                     sender_authenticated=True)

    def test_send_issue_asks_for_a_published_issue_with_the_readers_tier(self):
        self.assertTrue(self.tools.run("send_issue", {"issueId": "boston-01"})["sent"])
        self.assertEqual(self.sent, [("boston-01", "guest", len(fakes.catalog()))])

    def test_send_issue_refuses_an_issue_the_agent_was_not_given(self):
        for arguments in ({"issueId": "paris-02"}, {"issueId": "../boston-01"}, {}, {"issueId": 1}):
            with self.subTest(arguments=arguments):
                self.assertIn("error", self.tools.run("send_issue", arguments))
        self.assertEqual(self.sent, [])

    def test_send_issue_has_no_way_to_name_a_recipient(self):
        spec = next(tool["toolSpec"] for tool in tours.TOOL_SPECS if tool["toolSpec"]["name"] == "send_issue")
        self.assertEqual(set(spec["inputSchema"]["json"]["properties"]), {"issueId"})
        self.tools.run("send_issue", {"issueId": "boston-01", "email": "friend@example.org", "to": "friend@example.org"})
        self.assertEqual(self.sent, [("boston-01", "guest", len(fakes.catalog()))])

    def test_subscribe_makes_a_guest_a_subscriber_for_the_rest_of_the_answer(self):
        self.assertEqual(self.tools.run("subscribe", {}), {"subscribed": True, "tier": "subscriber"})
        self.assertEqual((self.subscribed, self.tools.tier), (["guest"], "subscriber"))

    def test_without_callbacks_the_issue_tools_are_unavailable(self):
        tools = tools_for(self.store, tier="guest")
        self.assertIn("error", tools.run("send_issue", {"issueId": "boston-01"}))
        self.assertIn("error", tools.run("subscribe", {}))
        self.assertEqual(tools.tier, "guest")


if __name__ == "__main__":
    unittest.main()
