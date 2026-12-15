# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

import json
from pathlib import Path

import pytest

import escalation
from escalation import (ALWAYS_TO_A_PERSON, ANSWERED_CATEGORIES, CREDIT_DENIALS_FOR_A_PERSON, check_categories,
                        reasons_for_a_person, reasons_from_orders)

SOURCE = Path(__file__).resolve().parents[2]
CATEGORIES = json.loads((SOURCE / "agent-code" / "main_categories.json").read_text())
SUBCATEGORIES = json.loads((SOURCE / "agent-code" / "sub_categories.json").read_text())


def reasons(category="Order Status", subcategory="Late order", confidence=0.85, out_of_scope=False,
            content_flagged=False):
    return reasons_for_a_person(category=category, subcategory=subcategory, confidence=confidence,
                                out_of_scope=out_of_scope, content_flagged=content_flagged)


def test_a_confident_order_status_email_can_be_answered():
    assert reasons() == []


@pytest.mark.parametrize("category, subcategory", ALWAYS_TO_A_PERSON)
def test_each_listed_subcategory_goes_to_a_person(category, subcategory):
    assert reasons(category, subcategory) == [f"Emails about {subcategory.lower()} always go to a person."]


@pytest.mark.parametrize("category", [c["Category"] for c in CATEGORIES if c["Category"] not in ANSWERED_CATEGORIES])
def test_every_category_without_order_data_goes_to_a_person(category):
    # A subcategory that isn't on ALWAYS_TO_A_PERSON, so only the category's rule applies.
    assert reasons(category, "Something else") == [f"Emails about {category.lower()} always go to a person."]


def test_the_categories_the_ai_answers_are_the_ones_with_order_data():
    assert ANSWERED_CATEGORIES == ("Order Status", "Missing or Wrong Item", "Damaged Item")
    assert set(escalation.CREDIT_CATEGORIES) <= set(ANSWERED_CATEGORIES)


def test_the_list_ignores_case_and_spaces():
    assert reasons(" safety or health ", "ALLERGEN EXPOSURE ") != []


@pytest.mark.parametrize("confidence, goes", [(0.59, True), (0.6, False), (0.95, False),
                                              (None, True), ("0.9", True), (True, True)])
def test_low_or_missing_confidence_goes_to_a_person(confidence, goes):
    assert bool(reasons(confidence=confidence)) is goes


@pytest.mark.parametrize("category, subcategory", [("Order Status", "Unknown"), ("", "Late order"),
                                                   ("Order Status", None), ("unknown", "unknown")])
def test_an_unclassified_email_goes_to_a_person(category, subcategory):
    assert "The email couldn't be classified." in reasons(category, subcategory)


def test_out_of_scope_goes_to_a_person():
    assert reasons("Out of Scope", "N/A", confidence=1.0, out_of_scope=True) == [
        "The email is outside the categories this service handles."]


def test_flagged_content_goes_to_a_person():
    assert len(reasons(content_flagged=True)) == 1


def test_every_listed_category_and_subcategory_exists():
    check_categories(CATEGORIES, SUBCATEGORIES)


@pytest.mark.parametrize("name, value", [
    ("ALWAYS_TO_A_PERSON", ALWAYS_TO_A_PERSON + (("Billing", "Refunds"),)),
    ("ANSWERED_CATEGORIES", ANSWERED_CATEGORIES + ("Returns",)),
])
def test_a_name_the_json_files_do_not_have_is_refused(monkeypatch, name, value):
    monkeypatch.setattr(escalation, name, value)
    with pytest.raises(ValueError, match="Refunds|Returns"):
        escalation.check_categories(CATEGORIES, SUBCATEGORIES)


# -- What the order tools returned ----------------------------------------------------------

@pytest.mark.parametrize("code", sorted(CREDIT_DENIALS_FOR_A_PERSON))
def test_each_credit_denial_that_needs_a_person_has_a_reason(code):
    assert reasons_from_orders(order_found=True, asked_before=False,
                               credit={"result": "denied", "reason_code": code}) == [CREDIT_DENIALS_FOR_A_PERSON[code]]


@pytest.mark.parametrize("credit", [None, {"result": "granted", "reason_code": "granted"},
                                    {"result": "denied", "reason_code": "not_delivered"}])
def test_a_granted_credit_or_no_credit_needs_no_person(credit):
    assert reasons_from_orders(order_found=True, asked_before=False, credit=credit) == []


def test_an_order_not_found_after_asking_once_goes_to_a_person():
    assert reasons_from_orders(order_found=False, asked_before=False, credit=None) == []
    assert reasons_from_orders(order_found=False, asked_before=True, credit=None) == [
        "The order couldn't be identified, after asking the customer once."]


@pytest.mark.parametrize("case", json.loads((SOURCE / "test" / "test_complaints.json").read_text()),
                         ids=lambda case: case["name"])
def test_the_test_file_agrees_with_the_rules(case):
    """A case expected to go to a person by its classification must get a reason from the rules."""
    if case.get("automated") or case["expected_category"] is None or case.get("route_reason") != "classification":
        return
    out_of_scope = case["expected_category"] == "Out of Scope"
    got = reasons(case["expected_category"], case["expected_subcategory"], confidence=0.85,
                  out_of_scope=out_of_scope, content_flagged=case.get("expected_content_flagged", False))
    assert bool(got) is (case["expected_route"] == "person")
