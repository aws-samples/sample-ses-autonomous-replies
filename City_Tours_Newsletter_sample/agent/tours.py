# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Tour catalog, availability, bookings and the club for the City Tours agent.

The model chooses the tool, the tour, the date and the departure. The code here checks each
choice before acting on it. The reader a booking belongs to, and their tier, always come from
the readers table, never from the model or the email.

Readers have one of three tiers. Club members get the perks in MEMBER_PERKS, which these
tools enforce: a discount, a longer booking window and members-only departures. Newsletter
subscribers and guests get the standard tours, prices and window.

Each tour runs in one city and has that city's IANA time zone. Departure times are local
wall-clock times in the tour's city, written as "YYYY-MM-DDTHH:MM" with no offset, so every
comparison with the current time is made in the tour's time zone.
"""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

DATE_FORMAT = re.compile(r"\d{4}-\d{2}-\d{2}")
STARTS_AT_FORMAT = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}")
BOOKING_ID_FORMAT = re.compile(r"BK-[0-9A-F]{10}")

CONFIRMED = "CONFIRMED"
CANCELLED = "CANCELLED"

BOOKED = "BOOKED"
ALREADY_BOOKED = "ALREADY_BOOKED"
NOT_ENOUGH_SEATS = "NOT_ENOUGH_SEATS"

MAX_DEPARTURES_RETURNED = 6


def _setting(name: str, default: int) -> int:
    return int(os.environ.get(name, str(default)))


# Subscribers and guests book up to this many days ahead. Members get MEMBER_PERKS["daysAhead"].
DAYS_AHEAD = _setting("DAYS_AHEAD", 21)
MIN_NOTICE_HOURS = _setting("MIN_NOTICE_HOURS", 2)

MEMBER = "member"
SUBSCRIBER = "subscriber"
GUEST = "guest"

# The club's perks, kept here so the tools that enforce them and the newsletter that lists
# them read the same values. Members-only departures are the catalog's "memberTimes".
MEMBER_PERKS = {
    "discountPercent": _setting("MEMBER_DISCOUNT_PERCENT", 10),
    "daysAhead": _setting("MEMBER_DAYS_AHEAD", 30),
}

NAME_FORMAT = re.compile(r"[^\W\d_](?:[^\W\d_]|[ '.-]){0,39}")

# The tools that change a reader's bookings or record, or email them. Both engines run them only for a
# sender whose From domain passed DMARC, whatever requireSenderAuth says: TourTools.run below, and the
# before_tool_call hook in agent/harness_hooks.py. With requireSenderAuth off, any other sender is still
# answered, and these tools return NOT_AUTHENTICATED, which the model can pass on. Both engines give the
# model the contact address it names: agent/main.py in the prompt, start_email in the harness.
ACTING_TOOLS = frozenset({"book_tour", "cancel_booking", "join_club", "send_issue", "subscribe", "unsubscribe"})
NOT_AUTHENTICATED = ("We couldn't confirm that this email came from the address it shows, so this can't be done "
                     "by email. Tell the reader so, and that they can write to the contact address and the team "
                     "will help.")
# What consulted records for a call NOT_AUTHENTICATED refused, so the log shows why nothing happened.
# inbound.REFUSED_UNSUBSCRIBE repeats it, to hand a refused unsubscribe to a person.
REFUSED = " (refused: no DMARC pass)"


def plain(value: Any) -> Any:
    """DynamoDB returns numbers as Decimal, which json cannot write."""
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {key: plain(item) for key, item in value.items()}
    if isinstance(value, list):
        return [plain(item) for item in value]
    return value


def booking_id(reader_id: str, tour_id: str, starts_at: str) -> str:
    """One booking per reader per departure, so a retried or repeated request finds it."""
    digest = hashlib.sha256(f"{reader_id}|{tour_id}|{starts_at}".encode("utf-8"))
    return f"BK-{digest.hexdigest()[:10].upper()}"


class DynamoStore:
    """Reads and writes the four tables. Every change of seats happens in a transaction."""

    def __init__(self, resource=None, client=None):
        import boto3

        self._resource = resource or boto3.resource("dynamodb")
        # The transactions below pass DynamoDB's typed values, such as {"N": "2"}, so they need
        # a plain client: the resource's own client would wrap each value again, as a map.
        self._client = client or boto3.client("dynamodb")
        self._tours = self._resource.Table(os.environ["TOURS_TABLE"])
        self._departures = self._resource.Table(os.environ["DEPARTURES_TABLE"])
        self._bookings = self._resource.Table(os.environ["BOOKINGS_TABLE"])
        issues = os.environ.get("ISSUES_TABLE")
        self._issues = self._resource.Table(issues) if issues else None
        knowledge = os.environ.get("KNOWLEDGE_TABLE")
        self._knowledge = self._resource.Table(knowledge) if knowledge else None

    def list_tours(self) -> list[dict]:
        # The catalog is a handful of items, so one page of Scan holds all of it.
        return plain(self._tours.scan().get("Items", []))

    def list_issues(self) -> list[dict]:
        """The newsletter issues send_newsletter.py has published, a handful of items."""
        return plain(self._issues.scan().get("Items", [])) if self._issues else []

    def list_knowledge(self) -> list[dict]:
        """The knowledge files upload_knowledge.py has uploaded: notes about tours and cities."""
        if not self._knowledge:
            return []
        items, kwargs = [], {}
        while True:
            page = self._knowledge.scan(**kwargs)
            items += page.get("Items", [])
            if "LastEvaluatedKey" not in page:
                return plain(items)
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    def get_tour(self, tour_id: str) -> dict | None:
        item = self._tours.get_item(Key={"tourId": tour_id}).get("Item")
        return plain(item) if item else None

    def departures(self, tour_id: str, day: str) -> list[dict]:
        from boto3.dynamodb.conditions import Key

        response = self._departures.query(
            KeyConditionExpression=Key("tourId").eq(tour_id) & Key("startsAt").begins_with(day),
            ConsistentRead=True,
        )
        return plain(response.get("Items", []))

    def get_departure(self, tour_id: str, starts_at: str) -> dict | None:
        item = self._departures.get_item(
            Key={"tourId": tour_id, "startsAt": starts_at}, ConsistentRead=True
        ).get("Item")
        return plain(item) if item else None

    def get_booking(self, booking: str) -> dict | None:
        item = self._bookings.get_item(Key={"bookingId": booking}, ConsistentRead=True).get("Item")
        return plain(item) if item else None

    def bookings_for(self, reader_id: str) -> list[dict]:
        from boto3.dynamodb.conditions import Key

        response = self._bookings.query(
            IndexName="byReader",
            KeyConditionExpression=Key("readerId").eq(reader_id),
        )
        return plain(response.get("Items", []))

    def reserve(self, booking: dict) -> str:
        """Writes the booking and takes its seats together, or neither."""
        from botocore.exceptions import ClientError

        try:
            self._client.transact_write_items(TransactItems=[
                {
                    "Put": {
                        "TableName": self._bookings.name,
                        "Item": _serialize(booking),
                        # A cancelled booking for the same departure can be booked again.
                        "ConditionExpression": "attribute_not_exists(bookingId) OR #status = :cancelled",
                        "ExpressionAttributeNames": {"#status": "status"},
                        "ExpressionAttributeValues": {":cancelled": {"S": CANCELLED}},
                    }
                },
                {
                    "Update": {
                        "TableName": self._departures.name,
                        "Key": {"tourId": {"S": booking["tourId"]}, "startsAt": {"S": booking["startsAt"]}},
                        "UpdateExpression": "SET seatsLeft = seatsLeft - :seats",
                        "ConditionExpression": "seatsLeft >= :seats",
                        "ExpressionAttributeValues": {":seats": {"N": str(booking["partySize"])}},
                    }
                },
            ])
        except ClientError as error:
            if error.response["Error"]["Code"] != "TransactionCanceledException":
                raise
            codes = [reason.get("Code", "") for reason in error.response.get("CancellationReasons", [])]
            if codes and codes[0] == "ConditionalCheckFailed":
                return ALREADY_BOOKED
            if len(codes) > 1 and codes[1] == "ConditionalCheckFailed":
                return NOT_ENOUGH_SEATS
            raise
        return BOOKED

    def release(self, booking: dict, reader_id: str, cancelled_at: str) -> bool:
        """Cancels a confirmed booking the reader owns and gives its seats back."""
        from botocore.exceptions import ClientError

        try:
            self._client.transact_write_items(TransactItems=[
                {
                    "Update": {
                        "TableName": self._bookings.name,
                        "Key": {"bookingId": {"S": booking["bookingId"]}},
                        "UpdateExpression": "SET #status = :cancelled, cancelledAt = :at",
                        "ConditionExpression": "readerId = :me AND #status = :confirmed",
                        "ExpressionAttributeNames": {"#status": "status"},
                        "ExpressionAttributeValues": {
                            ":cancelled": {"S": CANCELLED},
                            ":confirmed": {"S": CONFIRMED},
                            ":me": {"S": reader_id},
                            ":at": {"S": cancelled_at},
                        },
                    }
                },
                {
                    "Update": {
                        "TableName": self._departures.name,
                        "Key": {"tourId": {"S": booking["tourId"]}, "startsAt": {"S": booking["startsAt"]}},
                        "UpdateExpression": "SET seatsLeft = seatsLeft + :seats",
                        "ConditionExpression": "attribute_exists(tourId)",
                        "ExpressionAttributeValues": {":seats": {"N": str(booking["partySize"])}},
                    }
                },
            ])
        except ClientError as error:
            if error.response["Error"]["Code"] == "TransactionCanceledException":
                return False
            raise
        return True


def issue_text(issue: dict) -> str:
    """A published issue as the model reads it: the subtitle, then each section."""
    lines = [issue.get("subtitle", "")]
    for section in issue.get("sections", []):
        lines += ["", f"## {section['heading']}", section["text"]]
    return "\n".join(lines).strip()


def _serialize(item: dict) -> dict:
    from boto3.dynamodb.types import TypeSerializer

    serializer = TypeSerializer()
    return {key: serializer.serialize(value) for key, value in item.items() if value is not None}


TIERS = (MEMBER, SUBSCRIBER, GUEST)


def member_perks() -> list[str]:
    """The club's perks as readers see them. The tools below enforce each one."""
    return [
        f"{MEMBER_PERKS['discountPercent']}% off every tour booked by email",
        f"Booking up to {MEMBER_PERKS['daysAhead']} days ahead, instead of {DAYS_AHEAD}",
        "Members-only lunch and dinner departures of the Market Food Walk, at 12:00 and 18:30",
        "Priority follow-up from our team when a person needs to help",
    ]


def price_for(tour: dict, size: int, tier: str) -> tuple[str, int]:
    """The total in USD with cents, and the discount applied, for the reader's tier."""
    discount = MEMBER_PERKS["discountPercent"] if tier == MEMBER else 0
    total = Decimal(str(tour["priceUsd"])) * size * (100 - discount) / 100
    return f"{total.quantize(Decimal('0.01'))}", discount


class TourTools:
    """The tools the model can call, bound to one reader, their tier and one moment in time.

    The reader id and the tier come from the readers table, by the email's From address, never
    from the model or the email's text, so a reader cannot book for someone else or take a
    member's perk by asking. The tools in ACTING_TOOLS run only when that address passed DMARC.
    """

    def __init__(self, store, reader_id: str, message_id: str, now: datetime, tier: str = GUEST,
                 membership: Callable[[dict], dict] | None = None,
                 issue_sender: Callable[[str, str, list[dict]], dict] | None = None,
                 subscription: Callable[[str], None] | None = None,
                 unsubscription: Callable[[], None] | None = None, sender_authenticated: bool = False):
        """membership makes the reader a club member, issue_sender sends them an issue (issueId, tier,
        tours), subscription signs them up for the newsletter (tier), and unsubscription stops it. Each
        acts on the reader bound by the caller's code, never on anyone the model names.
        sender_authenticated is True only when the email's From domain passed DMARC."""
        if now.tzinfo is None:
            raise ValueError("now must carry a UTC offset: tours run in more than one time zone.")
        if tier not in TIERS:
            raise ValueError(f"tier must be one of {', '.join(TIERS)}.")
        self.store = store
        self.reader_id = reader_id
        self.message_id = message_id
        self.tier = tier
        self.membership = membership
        self.issue_sender = issue_sender
        self.subscription = subscription
        self.unsubscription = unsubscription
        self.sender_authenticated = sender_authenticated
        self.now = now.astimezone(timezone.utc).replace(second=0, microsecond=0)
        self.booking_ids: list[str] = []
        # Every tool call and what it read, such as "get_tour_details:market-food-walk-boston",
        # so each answer can be logged with what it was built from.
        self.consulted: list[str] = []

    # -- helpers -------------------------------------------------------------------------

    @property
    def is_member(self) -> bool:
        return self.tier == MEMBER

    def _local_now(self, time_zone: str) -> datetime:
        """The current wall-clock time in a tour's city, comparable with its departure times."""
        return self.now.astimezone(ZoneInfo(time_zone)).replace(tzinfo=None)

    def _instant(self, starts_at: str, time_zone: str) -> datetime:
        """A departure time as an instant, so departures in different cities sort correctly."""
        return datetime.fromisoformat(starts_at).replace(tzinfo=ZoneInfo(time_zone))

    def _bookable_tour(self, tour_id: Any) -> tuple[dict | None, dict | None]:
        if not isinstance(tour_id, str) or not tour_id:
            return None, {"error": "Give a tourId from list_tours."}
        tour = self.store.get_tour(tour_id)
        if tour is None:
            return None, {"error": f"There is no tour {tour_id!r}. Use list_tours."}
        if not tour.get("bookable", False):
            return None, {"error": f"{tour['name']} cannot be booked by email. A person quotes it.",
                          "handOff": True}
        return tour, None

    def _party_size(self, tour: dict, party_size: Any) -> tuple[int, dict | None]:
        if isinstance(party_size, bool) or not isinstance(party_size, int):
            return 0, {"error": "partySize must be a whole number of people."}
        limit = int(tour.get("maxPartySize", 1))
        if party_size < 1 or party_size > limit:
            return 0, {"error": f"{tour['name']} takes between 1 and {limit} people per booking."}
        return party_size, None

    def _window(self, tour: dict) -> tuple[date, datetime, date]:
        """Today, the earliest bookable departure and the last bookable day, in the tour's city."""
        local_now = self._local_now(tour["timeZone"])
        days = MEMBER_PERKS["daysAhead"] if self.is_member else DAYS_AHEAD
        return (local_now.date(), local_now + timedelta(hours=MIN_NOTICE_HOURS),
                local_now.date() + timedelta(days=days))

    def _window_error(self, tour: dict, today: date, last_day: date) -> dict:
        error = {"error": f"Bookings in {tour['city']} are open from {today.isoformat()} "
                          f"to {last_day.isoformat()}, in {tour['city']} time."}
        if not self.is_member:
            error["memberPerk"] = f"Club members can book up to {MEMBER_PERKS['daysAhead']} days ahead."
        return error

    # -- tools ---------------------------------------------------------------------------

    def list_tours(self) -> dict:
        tours = sorted(self.store.list_tours(), key=lambda tour: tour["tourId"])
        return {"readerTier": self.tier, "tours": [
            {
                "tourId": tour["tourId"],
                "city": tour["city"],
                "timeZone": tour["timeZone"],
                # The newsletter groups tours under these headings, and readers quote them.
                "featured": tour.get("featured", ""),
                "name": tour["name"],
                "kind": tour["kind"],
                "theme": tour["theme"],
                "summary": tour["summary"],
                "durationMinutes": tour["durationMinutes"],
                "priceUsd": tour["priceUsd"],
                "days": tour["days"],
                "times": tour["times"],
                "membersOnlyTimes": tour.get("memberTimes", []),
                "bookableByEmail": tour.get("bookable", False),
            }
            for tour in tours
        ]}

    def get_tour_details(self, tour_id: Any) -> dict:
        tour = self.store.get_tour(tour_id) if isinstance(tour_id, str) and tour_id else None
        if tour is None:
            return {"error": f"There is no tour {tour_id!r}. Use list_tours."}
        details = dict(tour)
        details["bookableByEmail"] = details.pop("bookable", False)
        details["membersOnlyTimes"] = details.pop("memberTimes", [])
        notes = [document for document in self.store.list_knowledge() if tour["tourId"] in document.get("tours", [])]
        details["notes"] = [{"docId": document["docId"], "title": document["title"], "text": document["text"]}
                            for document in sorted(notes, key=lambda document: document["docId"])]
        self.consulted += [f"notes:{document['docId']}" for document in details["notes"]]
        return details

    def check_availability(self, tour_id: Any, day: Any, party_size: Any) -> dict:
        tour, error = self._bookable_tour(tour_id)
        if error:
            return error
        size, error = self._party_size(tour, party_size)
        if error:
            return error
        if not isinstance(day, str) or not DATE_FORMAT.fullmatch(day):
            return {"error": "date must be YYYY-MM-DD."}
        try:
            wanted = date.fromisoformat(day)
        except ValueError:
            return {"error": f"{day} is not a date."}

        today, earliest, last_day = self._window(tour)
        if wanted < today or wanted > last_day:
            return self._window_error(tour, today, last_day)

        departures = []
        for departure in sorted(self.store.departures(tour["tourId"], day), key=lambda d: d["startsAt"]):
            if departure["seatsLeft"] < size or datetime.fromisoformat(departure["startsAt"]) < earliest:
                continue
            entry = {"startsAt": departure["startsAt"], "seatsLeft": departure["seatsLeft"]}
            if departure.get("membersOnly"):
                # Shown to everyone, so the agent can mention them, and booked only by members.
                entry.update(membersOnly=True, bookableByThisReader=self.is_member)
            departures.append(entry)
        unit_price, discount = price_for(tour, 1, self.tier)
        return {
            "tourId": tour["tourId"],
            "city": tour["city"],
            "timeZone": tour["timeZone"],
            "date": day,
            "partySize": size,
            "readerTier": self.tier,
            "pricePerPersonUsd": unit_price,
            "memberDiscountPercent": discount,
            "departures": departures[:MAX_DEPARTURES_RETURNED],
        }

    def book_tour(self, tour_id: Any, starts_at: Any, party_size: Any) -> dict:
        tour, error = self._bookable_tour(tour_id)
        if error:
            return error
        size, error = self._party_size(tour, party_size)
        if error:
            return error
        if not isinstance(starts_at, str) or not STARTS_AT_FORMAT.fullmatch(starts_at):
            return {"error": "startsAt must be YYYY-MM-DDTHH:MM, as check_availability returns it."}

        today, earliest, last_day = self._window(tour)
        try:
            start = datetime.fromisoformat(starts_at)
        except ValueError:
            return {"error": f"{starts_at} is not a date and time."}
        if start.date() > last_day:
            return self._window_error(tour, today, last_day)
        if start < earliest:
            return {"error": "That departure is too soon to book. Use check_availability."}
        departure = self.store.get_departure(tour["tourId"], starts_at)
        if departure is None:
            return {"error": f"{tour['name']} has no departure at {starts_at}. Use check_availability."}
        if departure.get("membersOnly") and not self.is_member:
            return {"error": f"The {starts_at[11:]} {tour['name']} is for club members only.",
                    "membersOnly": True,
                    "joinClub": "The reader can join the club by email: reply 'join the club'."}

        total, discount = price_for(tour, size, self.tier)
        reference = booking_id(self.reader_id, tour["tourId"], starts_at)
        result = self.store.reserve({
            "bookingId": reference,
            "readerId": self.reader_id,
            "tier": self.tier,
            "tourId": tour["tourId"],
            # Kept on the booking so a cancellation and the booking list need no tour lookup.
            "city": tour["city"],
            "timeZone": tour["timeZone"],
            "startsAt": starts_at,
            "partySize": size,
            "totalUsd": total,
            "discountPercent": discount,
            "status": CONFIRMED,
            "bookedAt": self.now.isoformat(timespec="minutes"),
            "messageId": self.message_id,
        })
        if result == NOT_ENOUGH_SEATS:
            return {"error": f"{tour['name']} at {starts_at} no longer has {size} seats. Offer other times."}

        if result == ALREADY_BOOKED:
            # A repeat of the same request, or a second request for a departure already
            # booked. The existing booking stands and no seats change.
            existing = self.store.get_booking(reference) or {}
            self.booking_ids.append(reference)
            return {
                "alreadyBooked": True,
                "bookingId": reference,
                "tourName": tour["name"],
                "city": tour["city"],
                "startsAt": starts_at,
                "partySize": existing.get("partySize", size),
                "totalUsd": existing.get("totalUsd", total),
                "meetingPoint": tour["meetingPoint"],
            }

        self.booking_ids.append(reference)
        return {
            "booked": True,
            "bookingId": reference,
            "tourName": tour["name"],
            "city": tour["city"],
            "startsAt": starts_at,
            "partySize": size,
            "totalUsd": total,
            "memberDiscountPercent": discount,
            "meetingPoint": tour["meetingPoint"],
            "payment": "Paid on the day, to the guide.",
        }

    def cancel_booking(self, booking: Any) -> dict:
        not_found = {"error": "No upcoming booking with that reference was found for this reader."}
        if not isinstance(booking, str) or not BOOKING_ID_FORMAT.fullmatch(booking):
            return not_found
        record = self.store.get_booking(booking)
        # Someone else's booking gets the same answer as a missing one, so a reader cannot
        # learn which references exist.
        if not record or record.get("readerId") != self.reader_id or record.get("status") != CONFIRMED:
            return not_found
        if datetime.fromisoformat(record["startsAt"]) <= self._local_now(record["timeZone"]):
            return {"error": "That tour has already started, so it cannot be cancelled by email."}
        if not self.store.release(record, self.reader_id, self.now.isoformat(timespec="minutes")):
            return not_found
        self.booking_ids.append(booking)
        return {"cancelled": True, "bookingId": booking, "tourId": record["tourId"],
                "city": record["city"], "startsAt": record["startsAt"]}

    def list_my_bookings(self) -> dict:
        upcoming = [
            booking for booking in self.store.bookings_for(self.reader_id)
            if booking.get("status") == CONFIRMED
            and datetime.fromisoformat(booking["startsAt"]) > self._local_now(booking["timeZone"])
        ]
        upcoming.sort(key=lambda booking: self._instant(booking["startsAt"], booking["timeZone"]))
        return {"bookings": [
            {key: booking.get(key) for key in ("bookingId", "tourId", "city", "startsAt", "partySize", "totalUsd")}
            for booking in upcoming
        ]}

    def club_perks(self) -> dict:
        return {"readerTier": self.tier, "isMember": self.is_member, "perks": member_perks(),
                "howToJoin": "Reply 'join the club' and give a first name, home city and interests."}

    def join_club(self, first_name: Any, home_city: Any, interests: Any, consent: Any) -> dict:
        if self.is_member:
            return {"alreadyMember": True, "perks": member_perks()}
        if consent is not True:
            return {"error": "Ask the reader to agree that we keep their first name, home city and interests "
                             "for the club, then call join_club with consent true."}
        name = first_name.strip() if isinstance(first_name, str) else ""
        city = home_city.strip() if isinstance(home_city, str) else ""
        if isinstance(interests, str):
            interests = [part for part in re.split(r"[,;]", interests)]
        topics = [topic.strip() for topic in interests if isinstance(topic, str) and topic.strip()] \
            if isinstance(interests, list) else []
        if not NAME_FORMAT.fullmatch(name) or not 1 <= len(city) <= 60 or not 1 <= len(topics) <= 5 \
                or any(len(topic) > 40 for topic in topics):
            return {"error": "Ask the reader for a first name (letters, up to 40), a home city (up to 60 "
                             "characters) and one to five interests, each up to 40 characters."}
        if self.membership is None:
            return {"error": "Joining the club by email isn't available right now. A member of the team can help."}
        self.membership({"firstName": name, "homeCity": city, "interests": topics})
        # The rest of this answer, a booking included, already gets the member's perks.
        self.tier = MEMBER
        return {"joined": True, "perks": member_perks()}

    def read_newsletter(self, issue_id: Any = None) -> dict:
        issues = sorted(self.store.list_issues(), key=lambda issue: int(issue.get("issue", 0)))
        if not issue_id:
            return {"issues": [{key: issue[key] for key in ("issueId", "issue", "city", "title")} for issue in issues]}
        for issue in issues:
            if issue["issueId"] == issue_id:
                return {"issueId": issue["issueId"], "issue": issue["issue"], "city": issue["city"],
                        "title": issue["title"], "text": issue_text(issue)}
        return {"error": f"There is no newsletter issue {issue_id!r}. Call read_newsletter with no issueId to list them."}

    def send_issue(self, issue_id: Any) -> dict:
        """Sends one published issue to the reader, through the caller's issue_sender."""
        published = {issue["issueId"] for issue in self.store.list_issues()}
        if not isinstance(issue_id, str) or issue_id not in published:
            return {"error": "Give an issueId from read_newsletter."}
        if self.issue_sender is None:
            return {"error": "Sending an issue by email isn't available right now. A member of the team can help."}
        return self.issue_sender(issue_id, self.tier, self.store.list_tours())

    def subscribe(self) -> dict:
        if self.subscription is None:
            return {"error": "Subscribing by email isn't available right now. A member of the team can help."}
        self.subscription(self.tier)
        if self.tier == GUEST:
            self.tier = SUBSCRIBER
        return {"subscribed": True, "tier": self.tier}

    def unsubscribe(self) -> dict:
        if self.unsubscription is None:
            return {"error": "Unsubscribing by email isn't available right now. A member of the team can help."}
        self.unsubscription()
        return {"unsubscribed": True}

    def read_notes(self, doc_id: Any = None) -> dict:
        documents = sorted(self.store.list_knowledge(), key=lambda document: document["docId"])
        if not doc_id:
            return {"notes": [{key: document.get(key) for key in ("docId", "kind", "title", "city", "tours")}
                              for document in documents]}
        for document in documents:
            if document["docId"] == doc_id:
                return {key: document.get(key) for key in ("docId", "kind", "title", "city", "tours", "text", "sources")}
        return {"error": f"There are no notes {doc_id!r}. Call read_notes with no docId to list them."}

    def run(self, name: str, arguments: dict) -> dict:
        """Runs one tool call from the model. Unknown tools and bad arguments become errors."""
        arguments = arguments if isinstance(arguments, dict) else {}
        target = next((arguments[key] for key in ("tourId", "docId", "issueId", "bookingId")
                       if isinstance(arguments.get(key), str)), "")
        entry = f"{name}:{target}" if target else name
        if name in ACTING_TOOLS and not self.sender_authenticated:
            self.consulted.append(entry + REFUSED)
            return {"error": NOT_AUTHENTICATED}
        self.consulted.append(entry)
        if name == "list_tours":
            return self.list_tours()
        if name == "get_tour_details":
            return self.get_tour_details(arguments.get("tourId"))
        if name == "check_availability":
            return self.check_availability(arguments.get("tourId"), arguments.get("date"), arguments.get("partySize"))
        if name == "book_tour":
            return self.book_tour(arguments.get("tourId"), arguments.get("startsAt"), arguments.get("partySize"))
        if name == "cancel_booking":
            return self.cancel_booking(arguments.get("bookingId"))
        if name == "list_my_bookings":
            return self.list_my_bookings()
        if name == "club_perks":
            return self.club_perks()
        if name == "join_club":
            return self.join_club(arguments.get("firstName"), arguments.get("homeCity"),
                                  arguments.get("interests"), arguments.get("consent"))
        if name == "read_newsletter":
            return self.read_newsletter(arguments.get("issueId"))
        if name == "read_notes":
            return self.read_notes(arguments.get("docId"))
        if name == "send_issue":
            return self.send_issue(arguments.get("issueId"))
        if name == "subscribe":
            return self.subscribe()
        if name == "unsubscribe":
            return self.unsubscribe()
        return {"error": f"There is no tool named {name!r}."}


def _schema(properties: dict, required: list[str]) -> dict:
    return {"json": {"type": "object", "properties": properties, "required": required}}


TOUR_ID = {"type": "string", "description": "A tourId from list_tours."}
PARTY_SIZE = {"type": "integer", "description": "How many people, children included."}

TOOL_SPECS = [
    {"toolSpec": {
        "name": "list_tours",
        "description": "Lists every tour: id, city and time zone, featured (popular or specialty, the groups the newsletter lists them under as 'most popular' and 'small specialty tours'), name, kind, theme, summary, duration, price per person, the days and local start times it runs, any membersOnlyTimes only club members can book, and whether it can be booked by email. Also gives the reader's tier. Tours with the same name run in different cities under different ids.",
        "inputSchema": _schema({}, []),
    }},
    {"toolSpec": {
        "name": "get_tour_details",
        "description": "Full details of one tour: description, meeting point, accessibility, dietary and age notes, party size limit, and any guide notes the team has uploaded for it.",
        "inputSchema": _schema({"tourId": TOUR_ID}, ["tourId"]),
    }},
    {"toolSpec": {
        "name": "check_availability",
        "description": "Departures of one tour on one date that still have room for the party, with the price per person for this reader. A departure marked membersOnly can only be booked by a club member: bookableByThisReader says whether this reader can.",
        "inputSchema": _schema({
            "tourId": TOUR_ID,
            "date": {"type": "string", "description": "YYYY-MM-DD, a date in the tour's city."},
            "partySize": PARTY_SIZE,
        }, ["tourId", "date", "partySize"]),
    }},
    {"toolSpec": {
        "name": "book_tour",
        "description": "Books one departure for the reader, at their tier's price. Only call it when the reader has clearly chosen this tour, this departure and this number of people.",
        "inputSchema": _schema({
            "tourId": TOUR_ID,
            "startsAt": {"type": "string", "description": "YYYY-MM-DDTHH:MM, local time in the tour's city, exactly as check_availability returned it."},
            "partySize": PARTY_SIZE,
        }, ["tourId", "startsAt", "partySize"]),
    }},
    {"toolSpec": {
        "name": "cancel_booking",
        "description": "Cancels one of the reader's own upcoming bookings. Only call it when the reader has clearly asked to cancel that booking.",
        "inputSchema": _schema({
            "bookingId": {"type": "string", "description": "The booking reference, such as BK-1A2B3C4D5E."},
        }, ["bookingId"]),
    }},
    {"toolSpec": {
        "name": "list_my_bookings",
        "description": "The reader's own upcoming bookings.",
        "inputSchema": _schema({}, []),
    }},
    {"toolSpec": {
        "name": "club_perks",
        "description": "The reader's tier (member, subscriber or guest), the club's member perks, and how to join.",
        "inputSchema": _schema({}, []),
    }},
    {"toolSpec": {
        "name": "join_club",
        "description": "Makes the reader a club member. Only call it when the reader has asked to join, has given their first name, home city and interests, and has agreed that we keep them for the club. The perks apply from this answer on.",
        "inputSchema": _schema({
            "firstName": {"type": "string", "description": "The reader's first name, as they wrote it."},
            "homeCity": {"type": "string", "description": "The city the reader lives in, as they wrote it."},
            "interests": {"type": "array", "items": {"type": "string"}, "description": "One to five interests the reader named, such as food or street art."},
            "consent": {"type": "boolean", "description": "True only when the reader has agreed that we keep these details for the club."},
        }, ["firstName", "homeCity", "interests", "consent"]),
    }},
    {"toolSpec": {
        "name": "read_newsletter",
        "description": "Our newsletter issues, which give general advice about each city. With no issueId, lists every issue sent so far: id, number, city and title. With an issueId, returns that issue's text. Use it when the reader asks about something a newsletter said. It is not a source of tour facts.",
        "inputSchema": _schema({
            "issueId": {"type": "string", "description": "An issueId from read_newsletter, such as boston-01."},
        }, []),
    }},
    {"toolSpec": {
        "name": "read_notes",
        "description": "The team's knowledge files: guide notes about tours and cities. With no docId, lists them: id, kind, title, city and tours. With a docId, returns its text. Use it for questions the tour details and the newsletter do not answer, such as a city we write about.",
        "inputSchema": _schema({
            "docId": {"type": "string", "description": "A docId from read_notes."},
        }, []),
    }},
    # No address argument: the issue always goes to the reader who wrote.
    {"toolSpec": {
        "name": "send_issue",
        "description": "Emails one newsletter issue to the reader who wrote, to their own address, as a separate email. It cannot send to anyone else. Only call it when the reader has asked for an issue. Use read_newsletter for the issueId. At most one issue a day goes to each reader, and none to a reader who unsubscribed.",
        "inputSchema": _schema({
            "issueId": {"type": "string", "description": "An issueId from read_newsletter, such as boston-01."},
        }, ["issueId"]),
    }},
    {"toolSpec": {
        "name": "subscribe",
        "description": "Signs the reader up for every future issue of the newsletter, and ends an earlier unsubscribe. Only call it when the reader has asked to get the newsletter, for example by replying \"subscribe\". Asking for one issue is not asking to subscribe.",
        "inputSchema": _schema({}, []),
    }},
    {"toolSpec": {
        "name": "unsubscribe",
        "description": "Stops the newsletter for the reader who wrote, at once: no more issues, and none they ask for, until they reply \"subscribe\". Call it whenever the reader asks for no more newsletters, whatever else they ask. If they also ask for an issue, call send_issue first.",
        "inputSchema": _schema({}, []),
    }},
]
