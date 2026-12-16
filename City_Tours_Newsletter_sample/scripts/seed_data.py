#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Load the tour catalog, create departures and add readers to a deployed stack.

Usage, from the City_Tours_Newsletter_sample folder:
    python3 scripts/seed_data.py --members ~/city-tours-readers/members.csv \\
        --subscribers ~/city-tours-readers/newsletter_subscribers.csv \\
        --guests ~/city-tours-readers/guests.csv [--days 30] [--dry-run]

Readers come from three CSV files, one per tier, with a header row. They hold real addresses, so
keep them in a folder outside the repository, such as ~/city-tours-readers.

    members.csv                 email,first_name,home_city,interests     (interests separated by ";")
    newsletter_subscribers.csv  email,first_name
    guests.csv                  email,first_name                          (first_name may be empty)

Club members and newsletter subscribers get the newsletter. Guests don't, but the agent answers
them and they can book the standard tours. data/examples/ has a template of each file.

An address in more than one file keeps the highest tier: member, then subscriber, then guest.
Run it again at any time. Tours are rewritten from data/tours.json. Departures that already
exist are kept, so booked seats stay. An existing reader is never moved to a lower tier, and
keeps their conversation, so a reader who joined the club by email stays a member. Members
are also added to the stack's Mail Manager members address list.
"""

from __future__ import annotations

import argparse
import csv
import json
import pathlib
import re
import secrets
import sys
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

ROOT = pathlib.Path(__file__).resolve().parent.parent
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
TIER_ORDER = {"member": 3, "subscriber": 2, "guest": 1}
EMAIL = re.compile(r"[^@\s,;<>\"]+@[^@\s,;<>\"]+\.[A-Za-z]{2,}")


class BadReaders(ValueError):
    """A readers file cannot be loaded as it is."""


def departures_for(tour: dict, first: date, days: int):
    """Every departure of a bookable tour from first for days, members-only ones marked."""
    for offset in range(days + 1):
        day = first + timedelta(days=offset)
        if WEEKDAYS[day.weekday()] not in tour["days"]:
            continue
        for start, members_only in [(time, False) for time in tour["times"]] + \
                                   [(time, True) for time in tour.get("memberTimes", [])]:
            departure = {"tourId": tour["tourId"], "startsAt": f"{day.isoformat()}T{start}",
                         "capacity": tour["capacity"], "seatsLeft": tour["capacity"]}
            if members_only:
                departure["membersOnly"] = True
            yield departure


def read_readers(path: pathlib.Path, tier: str) -> list[dict]:
    """The readers in one CSV file, checked."""
    with path.open(newline="", encoding="utf-8-sig") as handle:
        rows = list(csv.DictReader(handle))
    readers = []
    for line, row in enumerate(rows, start=2):
        row = {(key or "").strip().lower(): (value or "").strip() for key, value in row.items()}
        address = row.get("email", "").lower()
        if not EMAIL.fullmatch(address):
            raise BadReaders(f"{path.name} line {line}: {address!r} is not one email address.")
        first_name = row.get("first_name", "")
        if tier != "guest" and not first_name:
            raise BadReaders(f"{path.name} line {line}: {tier}s need a first_name.")
        reader = {"email": address, "tier": tier, "firstName": first_name[:40]}
        if tier == "member":
            interests = [topic.strip()[:40] for topic in row.get("interests", "").split(";") if topic.strip()][:5]
            if not row.get("home_city") or not interests:
                raise BadReaders(f"{path.name} line {line}: members need a home_city and interests.")
            reader.update(homeCity=row["home_city"][:60], interests=interests)
        readers.append(reader)
    return readers


def merge_readers(*groups: list[dict]) -> tuple[list[dict], list[str]]:
    """One reader per address, the highest tier winning, and a note for each address merged."""
    chosen: dict[str, dict] = {}
    notes = []
    for reader in (reader for group in groups for reader in group):
        existing = chosen.get(reader["email"])
        if existing is None:
            chosen[reader["email"]] = reader
            continue
        notes.append(f"{reader['email']} is in more than one file: kept as a "
                     f"{max(existing, reader, key=lambda r: TIER_ORDER[r['tier']])['tier']}.")
        if TIER_ORDER[reader["tier"]] > TIER_ORDER[existing["tier"]]:
            chosen[reader["email"]] = reader
    return sorted(chosen.values(), key=lambda reader: reader["email"]), notes


def reader_item(reader: dict, now: datetime) -> dict:
    """A new readers-table item."""
    item = {
        "email": reader["email"],
        "readerId": f"rd-{secrets.token_hex(8)}",
        "tier": reader["tier"],
        "firstName": reader["firstName"],
        "newsletter": reader["tier"] in ("member", "subscriber"),
        "optedOut": False,
        "createdAt": now.isoformat(timespec="seconds"),
        "source": "seed",
    }
    if reader["tier"] == "member":
        item.update(homeCity=reader["homeCity"], interests=reader["interests"],
                    joinedAt=now.isoformat(timespec="seconds"))
    return item


def upgrade_fields(existing: dict, reader: dict, now: datetime) -> dict:
    """What to change on an existing reader: a higher tier and its profile, or nothing."""
    if TIER_ORDER[reader["tier"]] <= TIER_ORDER.get(existing.get("tier", "guest"), 1):
        return {}
    fields = {"tier": reader["tier"], "newsletter": True}
    if reader["firstName"] and not existing.get("firstName"):
        fields["firstName"] = reader["firstName"]
    if reader["tier"] == "member":
        fields.update(homeCity=reader["homeCity"], interests=reader["interests"],
                      joinedAt=now.isoformat(timespec="seconds"))
    return fields


def put_if_absent(table, item: dict, key: str) -> bool:
    """Writes the item unless one with its key exists. True when it wrote."""
    from botocore.exceptions import ClientError

    try:
        table.put_item(Item=item, ConditionExpression="attribute_not_exists(#key)",
                       ExpressionAttributeNames={"#key": key})
    except ClientError as error:
        if error.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return False
        raise
    return True


def save_reader(readers_table, reader: dict, now: datetime) -> str:
    """Adds a reader, or moves an existing one to a higher tier: "added", "upgraded" or "kept".
    scripts/console.py adds subscribers the same way."""
    if put_if_absent(readers_table, reader_item(reader, now), "email"):
        return "added"
    existing = readers_table.get_item(Key={"email": reader["email"]}, ConsistentRead=True).get("Item", {})
    fields = upgrade_fields(existing, reader, now)
    if not fields:
        return "kept"
    names = {f"#{index}": key for index, key in enumerate(fields)}
    values = {f":{index}": value for index, value in enumerate(fields.values())}
    readers_table.update_item(
        Key={"email": reader["email"]},
        UpdateExpression="SET " + ", ".join(f"#{index} = :{index}" for index in range(len(fields))),
        ExpressionAttributeNames=names, ExpressionAttributeValues=values)
    return "upgraded"


def stack_outputs(stack_name: str) -> dict[str, str]:
    import boto3

    stack = boto3.client("cloudformation").describe_stacks(StackName=stack_name)["Stacks"][0]
    return {output["OutputKey"]: output["OutputValue"] for output in stack.get("Outputs", [])}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--stack-name", default="CityTours")
    parser.add_argument("--days", type=int, default=30, help="How many days of departures, from today in each city.")
    parser.add_argument("--members", type=pathlib.Path, help="members.csv")
    parser.add_argument("--subscribers", type=pathlib.Path, help="newsletter_subscribers.csv")
    parser.add_argument("--guests", type=pathlib.Path, help="guests.csv")
    parser.add_argument("--dry-run", action="store_true", help="Check the files and show what would change.")
    args = parser.parse_args()

    groups = []
    for path, tier in ((args.members, "member"), (args.subscribers, "subscriber"), (args.guests, "guest")):
        if path:
            groups.append(read_readers(path, tier))
    readers, notes = merge_readers(*groups)
    for note in notes:
        print(f"Note: {note}")
    counts = {tier: sum(reader["tier"] == tier for reader in readers) for tier in TIER_ORDER}
    print(f"Readers in the files: {counts['member']} members, {counts['subscriber']} subscribers, {counts['guest']} guests.")

    catalog = json.loads((ROOT / "data" / "tours.json").read_text(encoding="utf-8"))["tours"]
    for tour in catalog:
        if not tour.get("city") or not tour.get("timeZone"):
            raise SystemExit(f"Tour {tour.get('tourId')!r} needs a city and a timeZone.")
        ZoneInfo(tour["timeZone"])  # raises for a time zone that does not exist
    if args.dry_run:
        print(f"Dry run: {len(catalog)} tours, departures for {args.days} days. Nothing written.")
        return

    import boto3

    outputs = stack_outputs(args.stack_name)
    dynamodb = boto3.resource("dynamodb")
    tours_table = dynamodb.Table(outputs["ToursTableName"])
    departures_table = dynamodb.Table(outputs["DeparturesTableName"])
    readers_table = dynamodb.Table(outputs["ReadersTableName"])

    created = 0
    for tour in catalog:
        tours_table.put_item(Item=tour)
        if tour.get("bookable"):
            # Departures start on today's date in the tour's own city.
            today = datetime.now(ZoneInfo(tour["timeZone"])).date()
            for departure in departures_for(tour, today, args.days):
                created += put_if_absent(departures_table, departure, "tourId")
    print(f"Wrote {len(catalog)} tours and {created} new departures.")

    now = datetime.now(timezone.utc)
    mailmanager = boto3.client("mailmanager")
    saved = {"added": 0, "upgraded": 0, "kept": 0}
    for reader in readers:
        saved[save_reader(readers_table, reader, now)] += 1
        if reader["tier"] == "member":
            mailmanager.register_member_to_address_list(AddressListId=outputs["MembersAddressListId"],
                                                        Address=reader["email"])
    print(f"Readers: {saved['added']} added, {saved['upgraded']} moved to a higher tier, "
          f"{saved['kept']} kept as they were.")
    if counts["member"]:
        print(f"{counts['member']} members are in the members address list.")


if __name__ == "__main__":
    try:
        main()
    except BadReaders as error:
        sys.exit(f"Not loaded: {error}")
