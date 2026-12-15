# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

import json
from datetime import datetime, timezone

import pytest

import pipeline
from fakes import MISSING, FakeModel
from ledger import MemoryLedger
from orders import Orders
from pipeline import Classification, DeadlineExceeded, Pipeline, parse_main, parse_sub
from tools import OrderContext, Tools

NOW = datetime(2026, 12, 10, 18, 45, tzinfo=timezone.utc)


def tools():
    return Tools(Orders(clock=lambda: NOW, aliases={}), MemoryLedger())


def complaint(model, deadline=60.0, sender="ana@example.com", text="Where is SD-104512?", tool_set=None, **kwargs):
    t = tool_set or tools()
    p = Pipeline(call=model, tools=t, **kwargs)
    context = OrderContext(sender, "m1", t.orders.identify(sender, text), dmarc_passed=True)
    return p.new_complaint(subject="Order", text=text, deadline=p.clock() + deadline, context=context)


def test_stages_run_in_order_and_steps_in_a_stage_run_together():
    model = FakeModel(delays={"sub": 0.3, "summary": 0.3, "pii": 0.3, "check": 0.3, "answer": 0.3})
    complaint(model)
    started = {step: at for step, _, _, at in model.calls}
    assert started["main"] < started["sub"]
    assert abs(started["sub"] - started["summary"]) < 0.1
    assert max(started["pii"], started["check"], started["answer"]) - min(started["pii"], started["check"], started["answer"]) < 0.1
    assert started["pii"] - started["sub"] >= 0.3


def test_an_order_status_answer_gets_the_order_facts_and_no_credit():
    model = FakeModel()
    result = complaint(model)
    facts = json.loads(model.user_text("answer"))
    assert facts["order"]["courier"] == "Sam" and facts["order"]["late"] is True and facts["outcome"] is None
    assert "remedy" not in model.steps() and result.credit is None and result.order_id == "SD-104512"


def test_pii_redaction_runs_on_the_summary_as_plain_text():
    model = FakeModel()
    result = complaint(model)
    assert model.user_text("pii") == "Customer Ann Lee asks where order SD-104512 is."
    assert result.summary == "Customer [NAME] asks where order SD-104512 is."


def test_an_out_of_scope_email_gets_the_same_summary():
    result = complaint(FakeModel({"main": json.dumps({"categories": []})}))
    assert result.classification.out_of_scope and result.summary == "Customer [NAME] asks where order SD-104512 is."


# -- A missing or damaged item --------------------------------------------------------------

def carla(model, **kwargs):
    return complaint(model, sender="carla@example.com", text="SD-104514: the oat milk wasn't in my bag.", **kwargs)


def test_a_missing_item_gets_a_credit_after_the_check_and_an_answer_that_reports_it():
    model = FakeModel(MISSING, delays={"check": 0.2})
    result = carla(model)
    assert result.credit["result"] == "granted" and result.credit["amount_cents"] == 349
    started = {step: at for step, _, _, at in model.calls}
    assert started["answer"] - started["check"] >= 0.2  # the answer waits for the check and the credit
    answer_input = json.loads(model.user_text("answer"))
    assert answer_input["outcome"]["sentence"] == result.credit["customer_message"]
    assert set(answer_input["order"]) == {"order_id", "merchant", "status", "delivered"}
    # The fake answer leaves the sentence out, so code puts it before the signature.
    assert result.answer == ("Hello,\n\nSorry the oat milk was missing.\n\n" + result.credit["customer_message"]
                             + "\n\nAnyCompany Speedy Delivery")


def test_no_credit_is_given_when_the_check_needs_a_person():
    t = tools()
    result = carla(FakeModel({**MISSING, "check": json.dumps({"NeedsForward": True})}), tool_set=t)
    assert result.content_flagged and result.credit is None and result.answer is None and t.ledger.items == {}


def test_a_denied_credit_writes_no_answer():
    model = FakeModel({**MISSING, "remedy": json.dumps({"items": ["I9"], "problem": "missing"})})
    result = carla(model)
    assert result.credit["reason_code"] == "item_not_on_order" and "answer" not in model.steps()


def test_the_remedy_step_names_items_but_never_an_amount():
    model = FakeModel({**MISSING, "remedy": json.dumps({"items": ["I1"], "problem": "missing", "amount_cents": 10000})})
    assert carla(model).credit["amount_cents"] == 349
    assert json.loads(model.user_text("remedy"))["order_items"][0] == {"item_id": "I1", "name": "Oat milk, 1 litre",
                                                                       "quantity": 1}


def test_a_missing_item_on_an_order_not_yet_delivered_gets_the_status_instead():
    model = FakeModel(MISSING)
    result = complaint(model, text="SD-104512 is missing the oat milk")
    assert "remedy" not in model.steps() and result.credit is None and result.answer


def test_without_an_order_there_is_no_answer_and_the_engine_asks():
    model = FakeModel()
    result = complaint(model, sender="farah@example.com", text="Where is my order?")
    assert result.needs_order and result.answer is None and sorted(model.steps()) == ["check", "main", "pii", "sub", "summary"]


def test_a_follow_up_does_not_credit_the_same_item_twice():
    t = tools()
    carla(FakeModel(MISSING), tool_set=t)
    model = FakeModel(MISSING)
    p = Pipeline(call=model, tools=t)
    context = OrderContext("carla@example.com", "m2", t.orders.identify("carla@example.com", "Thanks!", "SD-104514"),
                           dmarc_passed=True)
    earlier = [{"Text": "the oat milk wasn't in my bag", "CreditItems": ["I1"], "OrderId": "SD-104514"}]
    result = p.follow_up(subject="Re: Order", text="Thanks!", complaint={"Category": "Missing or Wrong Item"},
                         earlier=earlier, deadline=p.clock() + 60, context=context)
    assert result.credit is None and result.answer


@pytest.mark.parametrize("answer, expected", [
    ("Hi,\n\nSorry.\n\nAnyCompany", "Hi,\n\nSorry.\n\nDONE.\n\nAnyCompany"),
    ("Hi, sorry. DONE. Bye", "Hi, sorry. DONE. Bye"),
    ("One long paragraph with no signature at the end of it at all", "One long paragraph with no signature at the end of it at all\n\nDONE."),
])
def test_the_outcome_sentence_is_kept_or_put_back(answer, expected):
    assert pipeline.with_outcome(answer, "DONE.") == expected


# -- The summary and its redaction ----------------------------------------------------------

SUMMARY = ("<summary>\nAnn Lee reports 50 Mbps on a 500 Mbps plan.\n</summary>\n\n<key_points>\n- Account: 78234561\n"
           "- Since 2026-11-20, at $49.99 a month\n</key_points>\n\n"
           "<resolution_recommendations>\n- Run line diagnostics\n</resolution_recommendations>")


def test_the_summary_sections_become_plain_text():
    assert pipeline.summary_text(SUMMARY) == (
        "Ann Lee reports 50 Mbps on a 500 Mbps plan.\n\nKey points:\n- Account: 78234561\n- Since 2026-11-20, at $49.99 a month"
        "\n\nRecommendations:\n- Run line diagnostics")


def test_a_summary_without_sections_loses_only_stray_tags():
    assert pipeline.summary_text("Customer gets 50 Mbps.</summary>") == "Customer gets 50 Mbps."


# What the PII step returned instead of the summary when it rewrote it: 8 of 27 runs on 2026-11-25
# added a preamble, refused, dropped the sections or wrapped the text in a code block.
@pytest.mark.parametrize("reply", [
    "I can't sanitize this as-is because the input is a summary and key points rather than the original customer complaint text.",
    "The input you sent is already a summary, key points, and resolution recommendations rather than a raw customer "
    "complaint, but I've applied the redaction to it as requested. Here is the sanitized text:\n<summary>Customer</summary>",
    "```\nCustomer reports frequent WiFi signal drops from ISP-provided router.\n```",
    "",
])
def test_nothing_the_pii_step_writes_reaches_the_summary(reply):
    text = pipeline.summary_text(SUMMARY)
    assert pipeline.redact(text, reply, backstop=False) == text


def test_the_personal_data_found_is_replaced_by_placeholders():
    text = "Ann Lee asked about the Annual plan. Ann Lee lives at 1 High St. Ref [ACCOUNT_ID], code ZX-99."
    reply = "Here it is: " + json.dumps({"found": [
        {"text": "Ann Lee", "type": "name"}, {"text": "Ann", "type": "NAME"}, {"text": "1 High St", "type": "ADDRESS"},
        {"text": "[ACCOUNT_ID]", "type": "ACCOUNT_ID"}, {"text": "Bob", "type": "NAME"}, {"text": "St", "type": "OTHER"},
        {"text": "ZX-99", "type": "POSTCODE"}, "Ann", {"type": "NAME"}]})
    assert pipeline.redact(text, reply, backstop=False) == (
        "[NAME] asked about the Annual plan. [NAME] lives at [ADDRESS]. Ref [ACCOUNT_ID], code [REDACTED].")


def test_the_backstop_removes_what_the_model_missed_and_keeps_dates_and_prices():
    text = ("Mail ann@example.com, or call 555-123-4567 or +44 20 7946 0958. Account 78234561. On 2026-11-25 it cost "
            "$1,049.99 for 500 Mbps over 3 days.")
    assert pipeline.redact(text, json.dumps({"found": []})) == (
        "Mail [EMAIL], or call [PHONE] or [PHONE]. Account [NUMBER]. On 2026-11-25 it cost $1,049.99 for 500 Mbps over 3 days.")


def test_the_summary_is_cut_to_its_limit():
    assert len(pipeline.redact("x" * 5000, "")) == pipeline.MAX_SUMMARY_CHARS


def test_the_categories_are_in_the_main_prompt():
    assert '"Category": "Safety or Health"' in pipeline.PROMPTS["main"]
    assert "{COMPANY}" not in pipeline.PROMPTS["answer"] and "AnyCompany Speedy Delivery" in pipeline.PROMPTS["answer"]


def test_the_subcategory_prompt_lists_only_the_chosen_categories():
    prompt = pipeline.sub_prompt(["Billing"])
    assert "Unauthorized charge" in prompt and "Late order" not in prompt


def test_categories_not_on_the_list_make_the_complaint_out_of_scope():
    c = parse_main(json.dumps({"categories": ["Travel"], "out_of_scope": False}))
    assert c.out_of_scope and c.category == "Out of Scope"


def test_an_unparseable_main_answer_is_out_of_scope():
    assert parse_main("no idea").out_of_scope


def test_a_subcategory_not_on_the_list_is_unknown():
    c = Classification(categories=["Billing"], category="Billing")
    parse_sub(json.dumps({"category": "Billing", "subcategory": "Refunds", "classification_confidence": 0.9}), c)
    assert c.subcategory == "Unknown" and c.confidence == 0.9


def test_a_subcategory_is_matched_ignoring_case():
    c = Classification(categories=["Billing"], category="Billing")
    parse_sub(json.dumps({"category": "billing", "subcategory": "unauthorized CHARGE", "classification_confidence": 0.7}), c)
    assert (c.category, c.subcategory) == ("Billing", "Unauthorized charge")


@pytest.mark.parametrize("value", ["0.9", None, True, [0.9]])
def test_a_confidence_that_is_not_a_number_is_none(value):
    c = Classification(categories=["Billing"], category="Billing")
    parse_sub(json.dumps({"category": "Billing", "subcategory": "Charge question", "classification_confidence": value}), c)
    assert c.confidence is None


def test_no_answer_is_written_when_the_subcategory_goes_to_a_person():
    model = FakeModel({"main": json.dumps({"categories": ["Safety or Health"]}),
                       "sub": json.dumps({"category": "Safety or Health", "subcategory": "Allergen exposure",
                                          "classification_confidence": 0.9})})
    result = complaint(model)
    assert "answer" not in model.steps() and result.answer is None


def test_a_stage_does_not_start_without_time_for_a_model_call():
    model = FakeModel()
    with pytest.raises(DeadlineExceeded):
        complaint(model, deadline=0.05, call_seconds=0.1)
    assert model.calls == []


def test_a_stage_that_runs_past_the_deadline_stops_waiting():
    with pytest.raises(DeadlineExceeded, match="answer"):
        complaint(FakeModel(delays={"answer": 1.0}), deadline=0.4, call_seconds=0.05)


def test_the_small_steps_use_the_small_model():
    assert set(pipeline.SMALL_STEPS) == {"main", "sub", "pii", "check", "remedy"}


def test_structure_tags_are_removed_from_an_answer():
    raw = "<greeting>Dear customer,</greeting>\n\n<Acknowledgment>Sorry.</Acknowledgment>\n\n\n<closing>Customer Service Support</closing>"
    assert pipeline.clean_answer(raw) == "Dear customer,\n\nSorry.\n\nCustomer Service Support"


def test_other_angle_brackets_are_kept():
    assert pipeline.clean_answer("Speeds are <50 Mbps, see <https://example.com>.") == "Speeds are <50 Mbps, see <https://example.com>."
