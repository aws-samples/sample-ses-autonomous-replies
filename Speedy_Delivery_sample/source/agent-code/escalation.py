# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Which emails go to a person in the call centre.

The fixed rules are here, in code: which categories the AI may answer, the subcategories that always
go to a person, how confident a classification must be, and what the order tools' results mean.
The model judges only what code can't: whether the text describes harm, a threat, legal action,
fraud, a data breach, an allergen or a health concern (prompts/forwarder.txt). An email goes to a
person if any reason applies.
"""
from __future__ import annotations

import json
from pathlib import Path

HERE = Path(__file__).parent

# The only categories the AI answers. Each has order data the answer can use; an email in any other
# category goes to a person, so the AI never writes an answer it has no data for.
ANSWERED_CATEGORIES = ("Order Status", "Missing or Wrong Item", "Damaged Item")

# The categories where code may give a credit, within limits.py, for a delivered order.
CREDIT_CATEGORIES = ("Missing or Wrong Item", "Damaged Item")

# Emails in these subcategories always go to a person, as (category, subcategory) from
# sub_categories.json. Edit this list when you change the categories.
ALWAYS_TO_A_PERSON = (
    ("Order Status", "Marked delivered, not received"),
    ("Safety or Health", "Allergen exposure"),
    ("Safety or Health", "Illness or injury"),
    ("Safety or Health", "Foreign object"),
    ("Safety or Health", "Medication error"),
    ("Courier Incident", "Accident"),
    ("Courier Incident", "Property damage"),
    ("Courier Incident", "Conduct complaint"),
    ("Billing", "Unauthorized charge"),
)

# A classification less confident than this goes to a person.
MIN_CONFIDENCE = 0.6

# Credit denials that need a person, by the reason code tools.issue_credit returns. The engine
# doesn't argue with the customer: a person decides.
CREDIT_DENIALS_FOR_A_PERSON = {
    "already_credited": "The order was credited before.",
    "item_not_on_order": "The customer names an item that isn't on the order.",
    "over_limit": "The credit would be over the limit an automatic answer may give.",
    "no_items": "The AI couldn't tell which item on the order had the problem.",
}

_NO_ANSWER = {"", "unknown", "n/a", "none", "null"}


def _key(category, subcategory) -> tuple[str, str]:
    return str(category or "").strip().lower(), str(subcategory or "").strip().lower()


def check_categories(categories: list[dict], subcategories: list[dict]) -> None:
    """Raise if a list here names a category or subcategory the classifier can never return."""
    known = {c["Category"].lower() for c in categories}
    missing = [c for c in ANSWERED_CATEGORIES + CREDIT_CATEGORIES if c.lower() not in known]
    pairs = {_key(s["Category"], s["Subcategory"]) for s in subcategories}
    missing += [pair for pair in ALWAYS_TO_A_PERSON if _key(*pair) not in pairs]
    if missing:
        raise ValueError(f"escalation.py names categories or subcategories the JSON files don't have: {missing}")


def reasons_for_a_person(*, category, subcategory, confidence, out_of_scope: bool,
                         content_flagged: bool) -> list[str]:
    """Why this email goes to a person, from its classification. An empty list means the AI may answer."""
    reasons = []
    key = _key(category, subcategory)
    if out_of_scope:
        reasons.append("The email is outside the categories this service handles.")
    else:
        if key in {_key(*pair) for pair in ALWAYS_TO_A_PERSON}:
            reasons.append(f"Emails about {key[1]} always go to a person.")
        elif key[0] not in {c.lower() for c in ANSWERED_CATEGORIES} and key[0] not in _NO_ANSWER:
            reasons.append(f"Emails about {key[0]} always go to a person.")
        if key[0] in _NO_ANSWER or key[1] in _NO_ANSWER:
            reasons.append("The email couldn't be classified.")
        if not isinstance(confidence, (int, float)) or isinstance(confidence, bool) or confidence < MIN_CONFIDENCE:
            reasons.append("The classification isn't confident enough.")
    if content_flagged:
        reasons.append("The email describes something a person must handle, such as harm, a health concern or "
                       "legal action.")
    return reasons


def reasons_from_orders(*, order_found: bool, asked_before: bool, credit: dict | None) -> list[str]:
    """Why this email goes to a person, from what the order tools returned."""
    reasons = []
    if not order_found and asked_before:
        reasons.append("The order couldn't be identified, after asking the customer once.")
    if credit and credit.get("result") == "denied" and credit.get("reason_code") in CREDIT_DENIALS_FOR_A_PERSON:
        reasons.append(CREDIT_DENIALS_FOR_A_PERSON[credit["reason_code"]])
    return reasons


check_categories(json.loads((HERE / "main_categories.json").read_text()),
                 json.loads((HERE / "sub_categories.json").read_text()))
