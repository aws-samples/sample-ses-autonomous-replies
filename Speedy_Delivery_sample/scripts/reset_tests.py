#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Remove what tests by email left in the deployed stack, so that the tests and demos work again.

Usage, from the Speedy_Delivery_sample folder:
    python scripts/reset_tests.py --dry-run     # lists what it would delete
    python scripts/reset_tests.py               # lists it, then asks before deleting
    python scripts/reset_tests.py --yes         # for an AI coding agent, once the person has said yes

For each test address in customerAliases (deployment/cdk.context.json), or each --address, it deletes:
    - the credits its emails got, from the credits table. A credit never expires, and an order gets one,
      so until it's gone, the next email about a missing item on that order goes to a person;
    - its daily counts, from the messages table: after five handovers in a UTC day, an email that
      needs a person gets no answer, and after 20 emails the AI worked on, the next goes to a person;
    - its stored emails, from the messages table: the conversations the engine reads.

It changes nothing else, and the archive keeps every email. The console's Clean up and
test_complaints.py already remove what they created; this is for what you sent from your own mail client.

It deletes only for a test address in customerAliases or a sample customer in source/agent-code/orders.json,
so it never deletes a real customer's emails from a deployment that receives them.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
CONTEXT_FILE = ROOT / "deployment" / "cdk.context.json"
ORDERS_FILE = ROOT / "source" / "agent-code" / "orders.json"
DEFAULT_STACK = "SpeedyDelivery"
# The messages table's daily counts have a MessageId that starts with this (store.py, COUNTER_PREFIX).
COUNTER_PREFIX = "#"


def error_code(error: Exception) -> str:
    response = getattr(error, "response", None)
    return (response or {}).get("Error", {}).get("Code") or type(error).__name__


def read_context() -> dict:
    try:
        value = json.loads(CONTEXT_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError) as error:
        raise SystemExit(f"Could not read {CONTEXT_FILE.relative_to(ROOT)}: {error}") from None
    return value if isinstance(value, dict) else {}


def sample_data() -> tuple[set[str], str]:
    data = json.loads(ORDERS_FILE.read_text(encoding="utf-8"))
    return {order["customer"].lower() for order in data["orders"]}, data.get("currency_symbol", "$")


def pages(call, **kwargs):
    """Every item of a Query or a Scan."""
    while True:
        page = call(**kwargs)
        yield from page.get("Items", [])
        if not page.get("LastEvaluatedKey"):
            return
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def find(messages, credits, address: str) -> dict:
    """What the address left: its credits, its daily counts and its stored emails, by key."""
    stored = list(pages(messages.query, KeyConditionExpression="#s = :s", ExpressionAttributeNames={"#s": "Sender"},
                        ExpressionAttributeValues={":s": address}, ProjectionExpression="#s, MessageId"))
    granted = list(pages(credits.scan, FilterExpression="#c = :c", ExpressionAttributeNames={"#c": "Customer"},
                         ExpressionAttributeValues={":c": address}, ProjectionExpression="OrderId, AmountCents"))
    return {"credits": sorted(granted, key=lambda item: item["OrderId"]),
            "counts": [item for item in stored if str(item["MessageId"]).startswith(COUNTER_PREFIX)],
            "emails": [item for item in stored if not str(item["MessageId"]).startswith(COUNTER_PREFIX)]}


def describe(address: str, found: dict, currency: str) -> str:
    credits = ", ".join(f"{item['OrderId']} {currency}{int(item.get('AmountCents', 0)) / 100:.2f}"
                        for item in found["credits"])
    return (f"{address}: {plural(len(found['credits']), 'credit')}{f' ({credits})' if credits else ''}, "
            f"{plural(len(found['counts']), 'daily count')}, {plural(len(found['emails']), 'stored email')}")


def plural(count: int, noun: str) -> str:
    return f"{count} {noun}{'' if count == 1 else 's'}"


def delete(messages, credits, address: str, found: dict) -> tuple[dict, list[str]]:
    """Deletes what find() listed. A credit is deleted only while it's still the address's."""
    deleted, failed = {"credits": 0, "counts": 0, "emails": 0}, []
    for item in found["credits"]:
        try:
            credits.delete_item(Key={"OrderId": item["OrderId"]}, ConditionExpression="#c = :c",
                                ExpressionAttributeNames={"#c": "Customer"}, ExpressionAttributeValues={":c": address})
            deleted["credits"] += 1
        except Exception as error:  # reported, and the rest still deleted
            if error_code(error) != "ConditionalCheckFailedException":
                failed.append(f"credit {item['OrderId']}: {error_code(error)}")
    for kind in ("counts", "emails"):
        for item in found[kind]:
            try:
                messages.delete_item(Key={"Sender": address, "MessageId": item["MessageId"]})
                deleted[kind] += 1
            except Exception as error:
                failed.append(f"{address} {item['MessageId']}: {error_code(error)}")
    return deleted, failed


def argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--address", action="append", default=[], metavar="ADDRESS",
                        help="A test address or sample customer to reset. Repeat for each. Default: every test "
                             "address in customerAliases.")
    parser.add_argument("--stack-name", help=f"The CDK stack. Default: stackName in {CONTEXT_FILE.relative_to(ROOT)}, "
                                             f"or {DEFAULT_STACK}.")
    parser.add_argument("--profile", help="The AWS profile. Default: AWS_PROFILE.")
    parser.add_argument("--region", help="The stack's Region. Default: AWS_DEFAULT_REGION.")
    parser.add_argument("--dry-run", action="store_true", help="List what it would delete. Delete nothing.")
    parser.add_argument("--yes", action="store_true", help="Delete without asking. For an agent, once the person agreed.")
    return parser


def tables(session, stack: str):
    outputs = {o["OutputKey"]: o["OutputValue"]
               for o in session.client("cloudformation").describe_stacks(StackName=stack)["Stacks"][0].get("Outputs", [])}
    dynamodb = session.resource("dynamodb")
    return dynamodb.Table(outputs["MessagesTableName"]), dynamodb.Table(outputs["CreditsTableName"])


def main(argv: list[str] | None = None, *, session=None) -> int:
    parser = argument_parser()
    args = parser.parse_args(argv)
    context = read_context()
    aliases = {str(address).strip().lower() for address in (context.get("customerAliases") or {})}
    customers, currency = sample_data()
    addresses = list(dict.fromkeys(address.strip().lower() for address in args.address)) or sorted(aliases)
    if not addresses:
        parser.error(f"customerAliases in {CONTEXT_FILE.relative_to(ROOT)} has no test address. Name one with --address.")
    refused = [address for address in addresses if address not in aliases | customers]
    if refused:
        parser.error(f"{', '.join(refused)} isn't a test address in customerAliases or a sample customer. This script "
                     "deletes only test data.")
    if not args.dry_run and not args.yes and not sys.stdin.isatty():
        parser.error("Standard input isn't a terminal. Ask the person, then pass --yes, or use --dry-run.")

    if session is None:
        try:
            import boto3
        except ImportError:
            raise SystemExit("boto3 isn't installed: follow step 1 of Deploy in the README.") from None
        session = boto3.Session(profile_name=args.profile, region_name=args.region)
    stack = args.stack_name or str(context.get("stackName") or DEFAULT_STACK)
    try:
        messages, credits = tables(session, stack)
        found = {address: find(messages, credits, address) for address in addresses}
    except Exception as error:  # botocore's errors, reported by code: a message can hold addresses
        raise SystemExit(f"Could not read the stack {stack}'s tables in {session.region_name}: {error_code(error)}.") from None

    print(f"In the stack {stack}, in {session.region_name}:")
    for address in addresses:
        print(f"  {describe(address, found[address], currency)}")
    if not any(any(items for items in result.values()) for result in found.values()):
        print("Nothing to delete.")
        return 0
    if args.dry_run:
        print("Dry run: deleted nothing.")
        return 0
    if not args.yes and input("Delete these? The archive keeps the emails. [y/N]: ").strip().lower() not in ("y", "yes"):
        print("Deleted nothing.")
        return 0

    totals, problems = {"credits": 0, "counts": 0, "emails": 0}, []
    for address in addresses:
        deleted, failed = delete(messages, credits, address, found[address])
        totals = {kind: totals[kind] + deleted[kind] for kind in totals}
        problems += failed
    print(f"Deleted {plural(totals['credits'], 'credit')}, {plural(totals['counts'], 'daily count')} and "
          f"{plural(totals['emails'], 'stored email')}.")
    for problem in problems:
        print(f"  Not deleted: {problem}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
