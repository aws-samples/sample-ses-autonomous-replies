# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

import json
import time
from datetime import datetime, timezone

import pytest

import inbound
from contract import ignored_context_entries, response_errors
from fakes import ANSWER, MISSING, FakeHandover, FakeModel, FakeStore, ses_event
from inbound import ACKNOWLEDGEMENT, AI_NOTICE, APOLOGY, acknowledgement, handle, handle_safely, latest_text, parse_message
from ledger import MemoryLedger
from orders import Orders
from pipeline import Pipeline
from tools import Tools


def run(event, model=None, store=None, handover=None, tools=None, **kwargs):
    model = model or FakeModel()
    store = store if store is not None else FakeStore()
    handover = handover or FakeHandover()
    tools = tools or Tools(Orders(aliases={}), MemoryLedger())
    response = handle(event, pipeline=Pipeline(call=model, tools=tools, **kwargs.pop("pipeline_args", {})),
                      store=store, handover=handover, **kwargs)
    if response["disposition"] == "REPLY":
        assert response_errors(response, len(json.dumps(response).encode())) == []
        assert ignored_context_entries(response) == []
        assert response["body"]["text"].endswith(AI_NOTICE)
    return response, model, store, handover


def body(response):
    return response["body"]["text"].removesuffix(f"\n\n{AI_NOTICE}")


# -- New emails ----------------------------------------------------------------------------

ALLERGEN = {"main": json.dumps({"categories": ["Safety or Health"]}),
            "sub": json.dumps({"category": "Safety or Health", "subcategory": "Allergen exposure",
                               "classification_confidence": 0.9})}


def test_an_order_status_email_gets_the_answer():
    response, model, store, handover = run(ses_event())
    assert body(response) == ANSWER
    assert response["context"] == {"route": "automatic", "kind": "complaint", "category": "Order Status"}
    assert sorted(model.steps()) == ["answer", "check", "main", "pii", "sub", "summary"]
    assert handover.sent == []


def test_an_email_is_stored_with_its_classification_and_order():
    response, _, store, _ = run(ses_event())
    item = store.get("ana@example.com", "ses-1")
    assert (item["Kind"], item["Category"], item["Subcategory"], item["Escalated"], item["OrderId"]) == (
        "complaint", "Order Status", "Late order", False, "SD-104512")
    assert item["Summary"] == "Customer [NAME] asks where order SD-104512 is."
    assert json.loads(item["Response"]) == response


def test_a_listed_subcategory_gets_the_urgent_acknowledgement_and_goes_to_a_person():
    response, model, store, handover = run(ses_event(), model=FakeModel(ALLERGEN))
    assert body(response) == acknowledgement("Safety or Health") and "emergency services" in body(response)
    assert response["context"]["route"] == "person"
    assert "answer" not in model.steps()
    [sent] = handover.sent
    assert sent["reasons"] == ["Emails about allergen exposure always go to a person."]
    assert (sent["customer"], sent["follow_up"], sent["order"]) == ("ana@example.com", False,
                                                                    "SD-104512 from Greenleaf Market")
    assert store.get("ana@example.com", "ses-1")["Escalated"] is True


def test_the_plain_acknowledgement_has_no_emergency_line():
    assert "emergency" not in acknowledgement("Missing or Wrong Item") and acknowledgement("") == ACKNOWLEDGEMENT


def test_text_that_needs_a_person_goes_to_one():
    response, _, _, handover = run(ses_event(), model=FakeModel({"check": json.dumps({"NeedsForward": True})}))
    assert body(response) == ACKNOWLEDGEMENT
    assert "health concern" in handover.sent[0]["reasons"][0]


def test_an_unreadable_check_goes_to_a_person():
    response, _, _, handover = run(ses_event(), model=FakeModel({"check": "I think it's fine"}))
    assert body(response) == ACKNOWLEDGEMENT and handover.sent


def test_low_confidence_goes_to_a_person():
    model = FakeModel({"sub": json.dumps({"category": "Order Status", "subcategory": "Late order",
                                          "classification_confidence": 0.4})})
    response, _, _, handover = run(ses_event(), model=model)
    assert handover.sent[0]["reasons"] == ["The classification isn't confident enough."]


def test_out_of_scope_goes_to_a_person_without_the_subcategory_or_an_answer():
    model = FakeModel({"main": json.dumps({"categories": [], "out_of_scope": True})})
    response, model, store, handover = run(ses_event(), model=model)
    assert body(response) == ACKNOWLEDGEMENT
    assert model.steps() == ["main", "summary", "pii"]
    assert store.get("ana@example.com", "ses-1")["OutOfScope"] is True


def test_an_empty_answer_goes_to_a_person():
    response, _, _, handover = run(ses_event(), model=FakeModel({"answer": "  "}))
    assert body(response) == ACKNOWLEDGEMENT
    assert handover.sent[0]["reasons"] == ["The AI wrote no answer."]


# -- Which order -----------------------------------------------------------------------------

def farah(text="Where is my order?", **kwargs):
    return ses_event(sender="farah@example.com", text=text, **kwargs)


def test_an_email_without_its_order_gets_one_question_listing_the_recent_orders():
    response, model, store, handover = run(farah())
    text = body(response)
    assert "SD-104517 from Sunrise Bakery" in text and "SD-104518 from Harbor Street Pharmacy" in text
    assert "answer" not in model.steps() and handover.sent == []
    assert store.get("farah@example.com", "ses-1")["AskedForOrder"] is True


def test_another_customers_order_number_is_not_found_and_not_described():
    response, *_ = run(ses_event(text="Where is SD-104514?"))
    text = body(response)
    assert "couldn't find order SD-104514" in text and "Greenleaf Market, placed" in text
    assert "Free-range eggs" not in text and "carla" not in text


def test_the_reply_with_the_order_number_gets_the_answer():
    store = FakeStore()
    run(farah(), store=store)
    response, model, _, handover = run(reply_event(text="It's SD-104517.", sender="farah@example.com"), store=store)
    assert body(response) == ANSWER and handover.sent == []
    assert json.loads(model.user_text("answer"))["order"]["status"] == "being prepared by the merchant"
    assert store.get("farah@example.com", "ses-2")["OrderId"] == "SD-104517"


def test_a_reply_that_still_names_no_order_goes_to_a_person():
    store = FakeStore()
    run(farah(), store=store)
    response, _, _, handover = run(reply_event(text="I don't know the number.", sender="farah@example.com"),
                                   store=store)
    assert body(response) == ACKNOWLEDGEMENT
    assert handover.sent[0]["reasons"] == ["The order couldn't be identified, after asking the customer once."]


# -- Credits ---------------------------------------------------------------------------------

def carla(**kwargs):
    return ses_event(sender="carla@example.com", text="SD-104514: the oat milk wasn't in my bag.", **kwargs)


def test_a_missing_item_gets_a_credit_that_the_answer_reports():
    tools = Tools(Orders(aliases={}), MemoryLedger())
    response, _, store, handover = run(carla(), model=FakeModel(MISSING), tools=tools)
    assert "We have added a credit of $3.49 to your account for Oat milk, 1 litre" in body(response)
    item = store.get("carla@example.com", "ses-1")
    assert item["Credit"]["result"] == "granted" and item["CreditItems"] == ["I1"] and "customer_message" not in item["Credit"]
    assert handover.sent == [] and tools.ledger.items["SD-104514"]["MessageId"] == "ses-1"


def test_a_duplicate_delivery_gets_the_same_credit_once():
    tools, store = Tools(Orders(aliases={}), MemoryLedger()), FakeStore()
    first, *_ = run(carla(), model=FakeModel(MISSING), tools=tools, store=store)
    store.items.clear()  # as if the first run timed out before it stored its response
    second, *_ = run(carla(), model=FakeModel(MISSING), tools=tools, store=store)
    assert body(second) == body(first) and len(tools.ledger.items) == 1


def test_a_second_credit_for_the_order_goes_to_a_person():
    tools, store = Tools(Orders(aliases={}), MemoryLedger()), FakeStore()
    run(carla(), model=FakeModel(MISSING), tools=tools, store=store)
    again = FakeModel({**MISSING, "remedy": json.dumps({"items": ["I1", "I4"], "problem": "missing"})})
    response, _, _, handover = run(reply_event(text="The bananas were missing too.", sender="carla@example.com",
                                               in_reply_to="<c1@mail.example.com>"),
                                   model=again, tools=tools, store=store)
    assert body(response) == ACKNOWLEDGEMENT
    [sent] = handover.sent
    assert sent["reasons"] == ["The order was credited before."] and sent["credit"] == "denied (already_credited)"


def test_a_credit_over_the_limit_goes_to_a_person_with_the_amount():
    event = ses_event(sender="emma@example.com", text="The peony bouquet from SD-104516 was missing.")
    response, _, _, handover = run(event, model=FakeModel(MISSING))
    assert body(response) == ACKNOWLEDGEMENT
    assert handover.sent[0]["credit"] == "denied (over_limit, 32.00)"


# -- Mail that isn't answered automatically --------------------------------------------------

@pytest.mark.parametrize("kwargs", [
    {"extra_headers": "Auto-Submitted: auto-replied\r\n"},
    {"extra_headers": "Precedence: bulk\r\n"},
    {"extra_headers": "X-Autoreply: yes\r\n"},
    {"extra_headers": "X-SES-Auto-Reply: true\r\n"},
    {"extra_headers": "X-Auto-Response-Suppress: All\r\n"},
    {"extra_headers": "List-Id: Offers <offers.example.com>\r\n"},
    {"extra_headers": "List-Unsubscribe: <mailto:unsubscribe@example.com>\r\n"},
    {"source": "<>"},
    {"sender": "MAILER-DAEMON@example.com"},
])
def test_automated_mail_gets_no_reply(kwargs):
    response, model, store, handover = run(ses_event(**kwargs))
    assert response == {"disposition": "NO_REPLY"}
    assert model.calls == [] and handover.sent == [] and store.items == {}


@pytest.mark.parametrize("dmarc", ["PASS", "FAIL"])
@pytest.mark.parametrize("sender", ["callcentre@example.com", "Complaints@Example.com"])
def test_mail_from_the_call_centre_or_the_complaints_address_gets_no_reply(sender, dmarc):
    # A failed DMARC check would otherwise send the call centre's own email back to it.
    never = frozenset({"callcentre@example.com", "complaints@example.com"})
    response, model, store, handover = run(ses_event(sender=sender, dmarc=dmarc), never_answer=never)
    assert response == {"disposition": "NO_REPLY"}
    assert model.calls == [] and handover.sent == [] and store.items == {}


def test_the_addresses_never_answered_come_from_the_settings():
    assert inbound.NEVER_ANSWER == frozenset(
        a.lower() for a in (inbound.CALL_CENTRE_ADDRESS, inbound.HANDOVER_FROM) if a)


@pytest.mark.parametrize("dmarc", ["FAIL", "GRAY", "PROCESSING_FAILED", ""])
def test_a_sender_without_dmarc_pass_goes_to_a_person_and_gets_no_reply(dmarc):
    response, model, store, handover = run(ses_event(dmarc=dmarc))
    assert response == {"disposition": "NO_REPLY"}
    assert model.calls == [] and store.items == {}
    [sent] = handover.sent
    assert "DMARC" in sent["reasons"][0] and sent["sent_to_customer"] == ""
    assert sent["authenticated"] is False


def test_with_dmarc_turned_off_a_person_answers_and_the_ai_uses_no_orders(monkeypatch):
    monkeypatch.setattr(inbound, "REQUIRE_DMARC", False)
    response, model, store, handover = run(ses_event(dmarc="FAIL"))
    assert body(response) == ACKNOWLEDGEMENT and model.calls == []
    [sent] = handover.sent
    assert "DMARC" in sent["reasons"][0] and sent["authenticated"] is False and sent["order"] == ""
    item = store.get("ana@example.com", "ses-1")
    assert item["Escalated"] is True and "OrderId" not in item


def test_the_tools_refuse_a_sender_whose_domain_didnt_pass_dmarc():
    from tools import NotAuthenticated, OrderContext

    tools = Tools(Orders(aliases={}), MemoryLedger())
    order = tools.orders.get("carla@example.com", "SD-104514")
    context = OrderContext("carla@example.com", "m1")
    with pytest.raises(NotAuthenticated):
        tools.facts(context, order)
    with pytest.raises(NotAuthenticated):
        tools.issue_credit(context, order, ["I1"], "missing")


def test_two_from_addresses_go_to_a_person_and_get_no_reply():
    event = ses_event(from_header="a@example.com, b@example.com")
    response, model, _, handover = run(event)
    assert response == {"disposition": "NO_REPLY"} and model.calls == []
    assert handover.sent[0]["customer"] == ""


@pytest.mark.parametrize("reply_to", ["carla@example.com", "Ana <ana@example.com>, carla@example.com"])
def test_a_reply_to_another_address_goes_to_a_person_for_the_from_address_and_gets_no_reply(reply_to):
    # The engine can't choose where SES sends the answer, and the customer may want it at the Reply-To.
    response, model, store, handover = run(ses_event(extra_headers=f"Reply-To: {reply_to}\r\n"))
    assert response == {"disposition": "NO_REPLY"} and model.calls == []
    [sent] = handover.sent
    assert sent["customer"] == "ana@example.com" and sent["authenticated"] is True
    assert "Reply-To" in sent["reasons"][0] and sent["sent_to_customer"] == ""
    item = store.get("ana@example.com", "ses-1")
    assert item["Escalated"] is True and json.loads(item["Response"]) == {"disposition": "NO_REPLY"}


@pytest.mark.parametrize("reply_to", ["ana@example.com", "Ana Example <ANA@Example.com>"])
def test_a_reply_to_the_from_address_is_answered(reply_to):
    response, _, _, handover = run(ses_event(extra_headers=f"Reply-To: {reply_to}\r\n"))
    assert body(response) == ANSWER and handover.sent == []


def test_a_duplicate_with_another_reply_to_is_handed_over_once():
    store, handover = FakeStore(), FakeHandover()
    event = ses_event(extra_headers="Reply-To: carla@example.com\r\n")
    run(event, store=store, handover=handover)
    second, model, _, _ = run(event, store=store, handover=handover)
    assert second == {"disposition": "NO_REPLY"} and model.calls == [] and len(handover.sent) == 1


def test_a_reply_after_a_reply_to_elsewhere_goes_to_the_person():
    store, handover = FakeStore(), FakeHandover()
    run(ses_event(extra_headers="Reply-To: carla@example.com\r\n"), store=store, handover=handover)
    response, model, _, _ = run(ses_event(message_id="ses-2", header_id="<c2@mail.example.com>",
                                          in_reply_to="<c1@mail.example.com>", text="Still not here."),
                                store=store, handover=handover)
    assert response == {"disposition": "NO_REPLY"} and model.calls == []
    assert handover.sent[-1]["follow_up"] is True


def test_a_duplicate_gets_the_same_response_without_the_model():
    store = FakeStore()
    first, *_ = run(ses_event(), store=store)
    second, model, _, handover = run(ses_event(), store=store)
    assert second == first and model.calls == [] and handover.sent == []


# -- Follow-ups ------------------------------------------------------------------------------

def reply_event(text="Still not here.\r\n\r\nOn Mon, 1 Dec 2026, Support wrote:\r\n> It's on its way.",
                in_reply_to="<c1@mail.example.com>", message_id="ses-2", **kwargs):
    return ses_event(subject="Re: Where is my order?", text=text, message_id=message_id,
                     header_id=f"<{message_id}@mail.example.com>", in_reply_to=in_reply_to, **kwargs)


def test_a_reply_to_an_answered_email_is_answered_with_the_conversation_and_the_order():
    store = FakeStore()
    run(ses_event(), store=store)
    response, model, _, handover = run(reply_event(), store=store, model=FakeModel({"answer": "It's nearly there."}))
    assert body(response) == "It's nearly there."
    assert response["context"] == {"route": "automatic", "kind": "follow-up"}
    assert sorted(model.steps()) == ["answer", "check"]
    prompt = json.loads(model.user_text("answer"))
    conversation = prompt["customer_email"]
    assert "My order SD-104512 was due at 6:30." in conversation and ANSWER in conversation
    assert "Still not here." in conversation and "It's on its way." not in conversation.split("new message")[1]
    assert prompt["order"]["order_id"] == "SD-104512"
    item = store.get("ana@example.com", "ses-2")
    assert (item["Kind"], item["ComplaintId"], item["Category"], item["OrderId"]) == (
        "follow-up", "ses-1", "Order Status", "SD-104512")
    assert handover.sent == []


def test_an_empty_answer_to_a_reply_goes_to_a_person():
    store = FakeStore()
    run(ses_event(), store=store)
    response, _, _, handover = run(reply_event(), store=store, model=FakeModel({"answer": "  "}))
    assert body(response) == ACKNOWLEDGEMENT
    [sent] = handover.sent
    assert sent["reasons"] == ["The AI wrote no answer."] and sent["follow_up"] is True
    assert sent["order"].startswith("SD-104512")


def test_a_reply_to_an_escalated_complaint_goes_to_the_person_and_gets_no_reply():
    store = FakeStore()
    run(ses_event(), store=store, model=FakeModel({"check": json.dumps({"NeedsForward": True})}))
    response, model, _, handover = run(reply_event(), store=store)
    assert response == {"disposition": "NO_REPLY"}
    assert model.calls == []
    [sent] = handover.sent
    assert sent["follow_up"] is True and sent["text"] == "Still not here."
    assert sent["reasons"] == ["A person is already handling this conversation."]


def test_a_reply_whose_text_needs_a_person_is_escalated_and_the_next_reply_goes_to_the_person():
    store = FakeStore()
    run(ses_event(), store=store)
    response, _, _, handover = run(reply_event(text="I'm calling my lawyer."), store=store,
                                   model=FakeModel({"check": json.dumps({"NeedsForward": True})}))
    assert body(response) == ACKNOWLEDGEMENT and handover.sent[0]["follow_up"] is True
    later, model, _, handover = run(reply_event(text="Any news?", message_id="ses-3"), store=store)
    assert later == {"disposition": "NO_REPLY"} and model.calls == [] and handover.sent


def test_an_escalated_reply_takes_the_conversation_so_far_to_the_person():
    store = FakeStore()
    run(ses_event(), store=store)
    run(reply_event(text="I'm calling my lawyer."), store=store, handover=(handover := FakeHandover()),
        model=FakeModel({"check": json.dumps({"NeedsForward": True})}))
    [sent] = handover.sent
    (first_label, first_text), answered = sent["earlier"]
    assert first_label.startswith("The customer wrote, ") and first_label.endswith(" UTC")
    assert first_text == "My order SD-104512 was due at 6:30." and answered == ("The AI answered", ANSWER)
    assert sent["person_has_it"] is False and sent["header_message_id"] == "<ses-2@mail.example.com>"


def test_a_reply_a_person_has_takes_the_whole_conversation_and_says_a_person_has_it():
    store = FakeStore()
    run(ses_event(), store=store, model=FakeModel({"check": json.dumps({"NeedsForward": True})}))
    run(reply_event(text="Any news?"), store=store)
    _, _, _, handover = run(reply_event(text="Hello?", message_id="ses-3"), store=store)
    [sent] = handover.sent
    assert sent["person_has_it"] is True
    assert [(label.split(",")[0], text) for label, text in sent["earlier"]] == [
        ("The customer wrote", "My order SD-104512 was due at 6:30."), ("The customer was sent", ACKNOWLEDGEMENT),
        ("The customer wrote", "Any news?")]


def test_a_new_email_has_no_earlier_messages():
    _, _, _, handover = run(ses_event(), model=FakeModel(ALLERGEN))
    [sent] = handover.sent
    assert sent["earlier"] == () and sent["header_message_id"] == "<c1@mail.example.com>"


def test_the_question_asking_which_order_is_not_labelled_as_the_ais():
    thread = [{"ReceivedAt": "2026-12-09T16:28:03+00:00", "Text": "Where is it?", "AskedForOrder": True,
               "Reply": "Which order?"},
              {"ReceivedAt": "2026-12-09T16:30:00+00:00", "Text": "SD-1", "Escalated": False, "Reply": "On its way."}]
    assert inbound.conversation_so_far(thread) == [
        ("The customer wrote, 2026-12-09 16:28 UTC", "Where is it?"), ("The customer was sent", "Which order?"),
        ("The customer wrote, 2026-12-09 16:30 UTC", "SD-1"), ("The AI answered", "On its way.")]


def test_an_amazon_connect_contact_is_kept_and_a_later_reply_joins_its_chain():
    store = FakeStore()
    flagged = FakeModel({"check": json.dumps({"NeedsForward": True})})
    run(ses_event(), store=store, model=flagged, handover=FakeHandover(contacts=["contact-1"]))
    assert store.get("ana@example.com", "ses-1")["ContactId"] == "contact-1"
    assert run(ses_event(), store=store, model=flagged)[3].sent == [], "a repeated delivery starts no contact"

    response, _, _, handover = run(reply_event(), store=store, handover=FakeHandover(contacts=["contact-2"]))
    assert response == {"disposition": "NO_REPLY"}
    assert handover.sent[0]["related_contact_id"] == "contact-1"
    assert store.get("ana@example.com", "ses-2")["ContactId"] == "contact-2"
    _, _, _, handover = run(reply_event(text="Any news?", message_id="ses-3"), store=store)
    assert handover.sent[0]["related_contact_id"] == "contact-2"


def test_a_handover_email_records_no_contact():
    store = FakeStore()
    run(ses_event(), store=store, model=FakeModel({"check": json.dumps({"NeedsForward": True})}))
    item = store.get("ana@example.com", "ses-1")
    assert item["Escalated"] is True and "ContactId" not in item
    assert run(reply_event(), store=store)[3].sent[0]["related_contact_id"] == ""


def test_a_reply_belongs_to_the_complaint_it_references():
    store = FakeStore()
    run(ses_event(), store=store)
    billing = FakeModel({"main": json.dumps({"categories": ["Billing"]}),
                         "sub": json.dumps({"category": "Billing", "subcategory": "Charge question",
                                            "classification_confidence": 0.9})})
    run(ses_event(message_id="ses-5", header_id="<c5@mail.example.com>", subject="My bill"), store=store,
        model=billing, now=datetime(2030, 1, 1, tzinfo=timezone.utc))
    run(reply_event(in_reply_to="<c1@mail.example.com>", message_id="ses-6"), store=store)
    assert store.get("ana@example.com", "ses-6")["ComplaintId"] == "ses-1"


def conversation(conversation_id):
    return f"X-SES-CONVERSATION-ID: {conversation_id}\r\n"


def test_a_reply_belongs_to_the_complaint_of_its_ses_conversation_first():
    store = FakeStore()
    run(ses_event(extra_headers=conversation("conv1")), store=store)
    run(ses_event(message_id="ses-5", header_id="<c5@mail.example.com>", subject="Another order",
                  extra_headers=conversation("conv5")), store=store, now=datetime(2030, 1, 1, tzinfo=timezone.utc))
    # A mail app that kept only the answer's Message-ID in References.
    run(reply_event(in_reply_to="<answer@amazonses.com>", message_id="ses-6", extra_headers=conversation("conv1")),
        store=store, now=datetime(2030, 1, 2, tzinfo=timezone.utc))
    assert store.get("ana@example.com", "ses-6")["ComplaintId"] == "ses-1"
    assert store.get("ana@example.com", "ses-6")["ConversationId"] == "conv1"
    # A later reply in the same conversation matches through the follow-up, without References.
    run(reply_event(in_reply_to=None, message_id="ses-7", extra_headers=conversation("conv1")), store=store,
        now=datetime(2030, 1, 3, tzinfo=timezone.utc))
    assert store.get("ana@example.com", "ses-7")["ComplaintId"] == "ses-1"


def test_without_a_known_conversation_id_a_reply_is_matched_by_its_references():
    store = FakeStore()
    run(ses_event(), store=store)
    run(reply_event(extra_headers=conversation("unknown")), store=store)
    assert store.get("ana@example.com", "ses-2")["ComplaintId"] == "ses-1"


def test_a_reply_with_no_earlier_complaint_is_a_new_complaint():
    response, model, store, _ = run(reply_event())
    assert "main" in model.steps()
    assert store.get("ana@example.com", "ses-2")["Kind"] == "complaint"


# -- The daily handover limit ----------------------------------------------------------------

NEEDS_A_PERSON = {"check": json.dumps({"NeedsForward": True})}
TODAY = datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc)


def needs_a_person(store, handover, *, sender="ana@example.com", message_id, now=TODAY, **kwargs):
    event = ses_event(sender=sender, message_id=message_id, **kwargs)
    response, *_ = run(event, model=FakeModel(NEEDS_A_PERSON), store=store, handover=handover, now=now)
    return response


def test_a_sender_gets_five_handovers_a_day_then_no_reply():
    store, handover = FakeStore(), FakeHandover()
    responses = [needs_a_person(store, handover, message_id=f"ses-{n}") for n in range(6)]
    assert [body(r) for r in responses[:5]] == [ACKNOWLEDGEMENT] * 5
    assert responses[5] == {"disposition": "NO_REPLY"} and len(handover.sent) == 5
    item = store.get("ana@example.com", "ses-5")
    assert item["Escalated"] is True and item["HandoverCapped"] is True and "Reply" not in item
    assert "HandoverCapped" not in store.get("ana@example.com", "ses-4")


def test_the_limit_is_per_sender_and_per_utc_day():
    store, handover = FakeStore(), FakeHandover()
    for n in range(5):
        needs_a_person(store, handover, message_id=f"ses-{n}")
    assert body(needs_a_person(store, handover, sender="ben@example.com", message_id="ses-ben")) == ACKNOWLEDGEMENT
    tomorrow = datetime(2026, 12, 9, 0, 1, tzinfo=timezone.utc)
    assert body(needs_a_person(store, handover, message_id="ses-next", now=tomorrow)) == ACKNOWLEDGEMENT
    assert len(handover.sent) == 7


def test_mail_that_isnt_authenticated_doesnt_use_up_the_senders_handovers():
    # A forged From address would otherwise stop the real customer's emails reaching a person.
    store, handover = FakeStore(), FakeHandover()
    for n in range(6):
        needs_a_person(store, handover, message_id=f"forged-{n}", dmarc="FAIL")
    assert len(handover.sent) == 5
    assert body(needs_a_person(store, handover, message_id="ses-real")) == ACKNOWLEDGEMENT


def test_past_the_limit_a_failure_gets_no_apology():
    # The apology says the support team has the email.
    store, handover = FakeStore(), FakeHandover()
    for n in range(5):
        needs_a_person(store, handover, message_id=f"ses-{n}")
    response, *_ = run(ses_event(message_id="ses-fail"), model=FakeModel(fail="sub"), store=store,
                       handover=handover, now=TODAY)
    assert response == {"disposition": "NO_REPLY"} and len(handover.sent) == 5
    assert store.get("ana@example.com", "ses-fail")["HandoverCapped"] is True


def test_past_the_limit_a_reply_to_elsewhere_is_stored_as_capped():
    store, handover = FakeStore(), FakeHandover()
    for n in range(5):
        needs_a_person(store, handover, message_id=f"ses-{n}")
    response = needs_a_person(store, handover, message_id="ses-6", extra_headers="Reply-To: carla@example.com\r\n")
    assert response == {"disposition": "NO_REPLY"} and len(handover.sent) == 5
    assert store.get("ana@example.com", "ses-6")["HandoverCapped"] is True


# -- The daily answer limits ----------------------------------------------------------------

def test_past_the_senders_answer_limit_an_email_goes_to_a_person(monkeypatch):
    monkeypatch.setattr(inbound, "ANSWERS_PER_SENDER_PER_DAY", 2)
    store, handover = FakeStore(), FakeHandover()
    responses = [run(ses_event(message_id=f"ses-{n}"), store=store, handover=handover, now=TODAY)[0]
                 for n in range(3)]
    assert [body(r) for r in responses] == [ANSWER, ANSWER, ACKNOWLEDGEMENT]
    [sent] = handover.sent
    assert "2 emails from this sender today" in sent["reasons"][0]
    # Another sender, and the next UTC day, are counted afresh.
    ben, *_ = run(ses_event(sender="ben@example.com", message_id="ses-ben"), store=store, now=TODAY)
    assert ben["context"]["route"] == "automatic"
    tomorrow = datetime(2026, 12, 9, 0, 1, tzinfo=timezone.utc)
    assert body(run(ses_event(message_id="ses-next"), store=store, now=tomorrow)[0]) == ANSWER


def test_past_the_accounts_answer_limit_an_email_gets_no_reply_and_a_line_for_the_alarm(monkeypatch, caplog):
    monkeypatch.setattr(inbound, "ANSWERS_PER_ACCOUNT_PER_DAY", 2)
    store, handover = FakeStore(), FakeHandover()
    senders = ["ana@example.com", "ben@example.com", "carla@example.com"]
    responses = [run(ses_event(sender=s, message_id=f"ses-{n}"), store=store, handover=handover, now=TODAY)[0]
                 for n, s in enumerate(senders)]
    assert responses[2] == {"disposition": "NO_REPLY"} and handover.sent == []
    assert store.get("carla@example.com", "ses-2")["AnswerCapped"] is True
    assert "Daily answer limit: NO_REPLY to ses-2" in caplog.text


def test_a_sender_past_their_own_limit_uses_none_of_the_accounts(monkeypatch):
    monkeypatch.setattr(inbound, "ANSWERS_PER_SENDER_PER_DAY", 1)
    store = FakeStore()
    for n in range(4):
        run(ses_event(message_id=f"ses-{n}"), store=store, now=TODAY)
    assert store.answers[("#account", "2026-12-08")] == {"ses-0"}


def test_a_redelivered_email_is_counted_once():
    store = FakeStore(fail_save=True)
    for _ in range(2):
        run(ses_event(), store=store, now=TODAY)
    assert store.answers[("ana@example.com", "2026-12-08")] == {"ses-1"}


# -- Failures --------------------------------------------------------------------------------

class ClientErrorHandover:
    def send(self, **email):
        from botocore.exceptions import ClientError

        raise ClientError({"Error": {"Code": "MessageRejected",
                                     "Message": "Email address is not verified: ana@example.com"}}, "SendEmail")


def test_a_failure_is_logged_by_its_class_and_code_without_its_message(caplog):
    model = FakeModel(NEEDS_A_PERSON | {"sub": "ana@example.com"}, fail="summary")
    run(ses_event(), model=model, handover=ClientErrorHandover())
    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert "Could not answer ses-1: RuntimeError" in logged
    assert "Could not hand ses-1 to a person: ClientError MessageRejected" in logged
    assert "ana@example.com" not in logged and "model call failed" not in logged

def test_running_out_of_time_sends_an_apology_and_the_email_to_a_person():
    started = time.monotonic()
    response, _, store, handover = run(ses_event(), model=FakeModel(delays={"summary": 2}),
                                       deadline_seconds=0.5, pipeline_args={"call_seconds": 0.1})
    assert time.monotonic() - started < 1.5
    assert body(response) == APOLOGY and response["context"]["route"] == "person"
    assert handover.sent[0]["sent_to_customer"] == APOLOGY
    assert store.get("ana@example.com", "ses-1")["Escalated"] is True


def test_a_model_failure_sends_an_apology_and_the_email_to_a_person():
    response, _, _, handover = run(ses_event(), model=FakeModel(fail="sub"))
    assert body(response) == APOLOGY and handover.sent


def test_a_handover_failure_still_answers_the_customer():
    model = FakeModel({"check": json.dumps({"NeedsForward": True})})
    response, *_ = run(ses_event(), model=model, handover=FakeHandover(fail=True))
    assert body(response) == ACKNOWLEDGEMENT


def test_a_store_failure_still_answers_the_customer():
    response, *_ = run(ses_event(), store=FakeStore(fail_save=True))
    assert body(response) == ANSWER


@pytest.mark.parametrize("event", [{}, {"Records": []}, {"Records": [{"ses": {"content": 42}}]}, "text"])
def test_an_event_that_cannot_be_read_gets_no_reply(event):
    assert handle_safely(event, pipeline=Pipeline(call=FakeModel()), store=FakeStore(),
                         handover=FakeHandover()) == {"disposition": "NO_REPLY"}


def test_a_long_answer_is_cut_before_the_ai_notice():
    response, *_ = run(ses_event(), model=FakeModel({"answer": "é" * 200_000}))
    assert len(response["body"]["text"].encode()) <= 256 * 1024


# -- Reading the email -----------------------------------------------------------------------

@pytest.mark.parametrize("quoted", [
    "On Mon, 1 Dec 2026 at 09:00, Support <s@example.com> wrote:\r\n> earlier",
    "> earlier\r\n> text",
    "-----Original Message-----\r\nFrom: Support",
    "________________________________\r\nFrom: Support\r\nSent: Monday",
    "From: Support <s@example.com>\r\nSent: Monday, 1 December 2026 09:00",
])
def test_quoted_earlier_messages_are_cut(quoted):
    event = ses_event(text=f"New text here.\r\n\r\n{quoted}")
    message = parse_message(event["Records"][0]["ses"]["content"])
    assert latest_text(message) == "New text here."


@pytest.mark.parametrize("text, expected", [
    # iCloud Mail on the web: the attribution and the quote on the same line.
    ("Still nothing. On Nov 30, 2026, at 13:46, AnyCompany <help@help.example.com> wrote: It's on its way.",
     "Still nothing."),
    # A customer's own line starting "On", above the real attribution.
    ("Hi,\r\nOn Saturday my parcel didn't come.\r\n\r\nOn Mon, 1 Dec 2026, Support <s@example.com> wrote:\r\n> x",
     "Hi,\r\nOn Saturday my parcel didn't come."),
    # A cut that leaves nothing passes the text uncut.
    ("> Only a quote, nothing new.", "> Only a quote, nothing new."),
])
def test_quoted_text_is_cut_where_the_quote_starts(text, expected):
    event = ses_event(text=text)
    assert latest_text(parse_message(event["Records"][0]["ses"]["content"])) == expected


def test_quoted_text_is_searched_in_linear_time():
    started = time.monotonic()
    event = ses_event(text="Hi On <" + "@" * 200_000)
    latest_text(parse_message(event["Records"][0]["ses"]["content"]))
    assert time.monotonic() - started < 0.5


def test_non_ascii_text_survives():
    event = ses_event(text="Mon débit est très lent.")
    assert latest_text(parse_message(event["Records"][0]["ses"]["content"])) == "Mon débit est très lent."


def test_html_only_email_is_read_as_text():
    content = ("From: c@example.com\r\nSubject: Hi\r\nMessage-ID: <h@x>\r\nContent-Type: text/html; charset=utf-8\r\n\r\n"
               "<p>My <b>router</b> keeps dropping.</p>\r\n")
    assert " ".join(latest_text(parse_message(content)).split()) == "My router keeps dropping."
