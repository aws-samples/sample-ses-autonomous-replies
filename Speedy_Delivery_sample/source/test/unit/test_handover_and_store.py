# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

import time
from decimal import Decimal

import pytest

import handover as handover_module
from handover import ConnectHandover, Handover
from store import ComplaintsStore


class FakeSes:
    def __init__(self):
        self.requests = []

    def send_email(self, **request):
        self.requests.append(request)


def send(handover, **overrides):
    email = {"customer": "customer@example.com", "subject": "Slow internet", "reasons": ["Because."],
             "text": "It's slow.", "message_id": "ses-1", "received_at": "2026-11-22T10:00:00+00:00",
             "category": "Billing", "subcategory": "Overcharges", "summary": "<summary>x</summary>",
             "sent_to_customer": "Hello"}
    return handover.send(**{**email, **overrides})


def test_the_handover_goes_to_the_call_centre_with_the_customer_as_reply_to():
    ses = FakeSes()
    assert send(Handover("complaints@example.com", "callcentre@example.com", client=ses)) is True
    [request] = ses.requests
    assert request["Destination"] == {"ToAddresses": ["callcentre@example.com"]}
    assert request["ReplyToAddresses"] == ["customer@example.com"]
    assert request["FromEmailAddress"].endswith("<complaints@example.com>")
    assert "ConfigurationSetName" not in request
    text = request["Content"]["Simple"]["Body"]["Text"]["Data"]
    assert "- Because." in text and "> It's slow." in text and "> Hello" in text and "Billing / Overcharges" in text
    # Amazon Connect ignores Reply-To, so the email tells the person how to reach the customer.
    assert "write to the customer at the address above" in text
    assert "Mail to complaints@example.com from this address isn't answered or passed on." in text


def test_the_handover_email_has_the_conversation_so_far_before_the_customers_new_text():
    ses = FakeSes()
    send(Handover("a@example.com", "b@example.com", client=ses), follow_up=True,
         earlier=[("The customer wrote, 2026-11-22 09:00 UTC", "Where is it?\nStill waiting."),
                  ("The AI answered", "It's on its way.")])
    text = ses.requests[0]["Content"]["Simple"]["Body"]["Text"]["Data"]
    assert text.startswith("A reply in a conversation the AI was answering.")
    assert ("Earlier in this conversation, oldest first:\n\nThe customer wrote, 2026-11-22 09:00 UTC:\n"
            "> Where is it?\n> Still waiting.\n\nThe AI answered:\n> It's on its way.") in text
    assert text.index("It's on its way.") < text.index("What the customer wrote:")


def test_a_subject_cannot_add_a_header():
    ses = FakeSes()
    send(Handover("a@example.com", "b@example.com", client=ses), subject="Hi\r\nBcc: x@example.com")
    assert "\n" not in ses.requests[0]["Content"]["Simple"]["Subject"]["Data"]


def test_without_a_single_sender_there_is_no_reply_to():
    ses = FakeSes()
    send(Handover("a@example.com", "b@example.com", client=ses), customer="", sent_to_customer="")
    assert "ReplyToAddresses" not in ses.requests[0]
    assert "The customer was sent nothing." in ses.requests[0]["Content"]["Simple"]["Body"]["Text"]["Data"]


def test_without_addresses_nothing_is_sent():
    ses = FakeSes()
    assert send(Handover("", "b@example.com", client=ses)) is False
    assert send(Handover("a@example.com", "", client=ses)) is False
    assert ses.requests == []


def test_an_unauthenticated_sender_is_marked_in_the_handover_email():
    ses = FakeSes()
    send(Handover("a@example.com", "b@example.com", client=ses), authenticated=False)
    assert "customer@example.com (its domain didn't pass DMARC)" in \
        ses.requests[0]["Content"]["Simple"]["Body"]["Text"]["Data"]


# -- Amazon Connect ------------------------------------------------------------------------

INSTANCE = "arn:aws:connect:us-east-1:111122223333:instance/11111111-2222-3333-4444-555555555555"


class FakeConnect:
    def __init__(self, errors=()):
        self.requests = []
        self.errors = list(errors)

    def start_email_contact(self, **request):
        import copy

        self.requests.append(copy.deepcopy(request))
        if self.errors:
            raise self.errors.pop(0)
        return {"ContactId": f"contact-{len(self.requests)}"}


def connect_error(code, message):
    from botocore.exceptions import ClientError

    return ClientError({"Error": {"Code": code, "Message": message}}, "StartEmailContact")


def connect_handover(**kwargs):
    client = FakeConnect()
    kwargs.setdefault("flow_id", "")
    return ConnectHandover(INSTANCE, "support@example.my.connect.aws", "help@help.example.com", client=client,
                           **kwargs), client


def test_the_contact_is_from_the_customer_so_an_agents_reply_reaches_them():
    handover, connect = connect_handover()
    assert send(handover) == "contact-1"
    [request] = connect.requests
    assert request["InstanceId"] == "11111111-2222-3333-4444-555555555555"
    assert request["FromEmailAddress"] == {"EmailAddress": "customer@example.com"}
    assert request["DestinationEmailAddress"] == "support@example.my.connect.aws"
    assert request["ClientToken"] == "ses-1" and "RelatedContactId" not in request and "ContactFlowId" not in request
    # The email is the customer's own text: an agent's reply quotes nothing the customer wasn't meant to see.
    assert request["EmailMessage"] == {"MessageSourceType": "RAW", "RawMessage": {
        "Subject": "Slow internet", "Body": "It's slow.", "ContentType": "text/plain"}}


def test_what_the_agent_needs_is_in_the_attributes_the_guide_shows():
    handover, connect = connect_handover()
    send(handover, order="SD-104520 from Lotus Noodle House", credit="denied (credited_before)")
    [request] = connect.requests
    description = request["Description"]
    assert "- Because." in description and "Billing / Overcharges" in description and "> Hello" in description
    assert "<summary>x</summary>" in description and "It's slow." not in description
    attributes = request["Attributes"]
    assert {key: attributes[key] for key in ("reasons", "category", "subcategory", "order", "credit",
                                             "ses_message_id", "follow_up")} == {
        "reasons": "Because.", "category": "Billing", "subcategory": "Overcharges",
        "order": "SD-104520 from Lotus Noodle House", "credit": "denied (credited_before)",
        "ses_message_id": "ses-1", "follow_up": "false"}
    assert {key: attributes[key] for key in ("note_heading", "why", "customer", "received", "category_line",
                                             "summary", "sent", "message_count")} == {
        "note_heading": "An email that needs a person", "why": "Why: Because.", "customer": "customer@example.com",
        "received": "2026-11-22 10:00 UTC", "category_line": "Billing / Overcharges",
        "summary": "<summary>x</summary>", "sent": "Hello", "message_count": "0"}


def test_every_attribute_is_set_so_a_linked_contact_shows_nothing_of_the_earlier_one():
    # Connect starts a contact linked with RelatedContactId with the earlier contact's attributes.
    handover, connect = connect_handover()
    send(handover, category="", subcategory="", summary="", sent_to_customer="", authenticated=False)
    attributes = connect.requests[0]["Attributes"]
    assert [attributes[key] for key in ("category", "subcategory", "order", "credit", "category_line", "summary")] == [
        "none"] * 6
    assert attributes["sent"] == "Nothing."
    assert attributes["customer"] == "customer@example.com (its domain didn't pass DMARC)"
    assert all(attributes[key] == "" for n in range(1, handover_module.MESSAGE_SLOTS + 1)
               for key in handover_module.message_keys(n))


@pytest.mark.parametrize("follow_up, person_has_it, heading", [
    (False, False, "An email that needs a person"),
    (True, False, "A reply in a conversation the AI was answering"),
    (True, True, "A follow-up in a conversation a person is handling"),
])
def test_the_heading_says_whose_conversation_it_is(follow_up, person_has_it, heading):
    handover, connect = connect_handover()
    send(handover, follow_up=follow_up, person_has_it=person_has_it)
    [request] = connect.requests
    assert request["Attributes"]["note_heading"] == heading and request["Description"].startswith(f"{heading}.")


def test_the_conversation_so_far_fills_the_guides_slots_oldest_first():
    handover, connect = connect_handover()
    send(handover, earlier=[("The customer wrote, 2026-11-22 09:00 UTC", "Where is it?\n\nStill waiting."),
                            ("The AI answered", "It's on its way."), ("The customer wrote, 2026-11-22 09:30 UTC", "")])
    attributes = connect.requests[0]["Attributes"]
    assert attributes["message_count"] == "3"
    assert attributes["history_heading"] == "Earlier in this conversation, oldest first"
    assert [attributes[key] for n in (1, 2, 3, 4) for key in handover_module.message_keys(n)] == [
        "The customer wrote, 2026-11-22 09:00 UTC", "Where is it? Still waiting.",
        "The AI answered", "It's on its way.",
        "The customer wrote, 2026-11-22 09:30 UTC", "(no text)", "", ""]


def test_the_newest_messages_that_fit_the_guide_are_kept():
    handover, connect = connect_handover()
    # Two bytes a character: the 16 KB is in bytes.
    earlier = [(f"Message {n}", f"{n} " + "é" * 3000) for n in range(1, 13)]
    send(handover, earlier=earlier)
    attributes = connect.requests[0]["Attributes"]
    count = int(attributes["message_count"])
    assert 0 < count < handover_module.MESSAGE_SLOTS
    assert sum(len(k.encode()) + 2 * len(v.encode()) for k, v in attributes.items()) <= handover_module.MAX_GUIDE_BYTES
    label, text = handover_module.message_keys(count)
    assert attributes[label] == "Message 12" and len(attributes[text]) == handover_module.MAX_MESSAGE
    assert attributes[text].endswith("…")
    assert attributes["history_heading"].endswith(f"({12 - count} earlier messages left out)")
    assert attributes[handover_module.message_keys(1)[0]] == f"Message {13 - count}"


def test_at_most_eight_earlier_messages_are_shown():
    handover, connect = connect_handover()
    send(handover, earlier=[(f"Message {n}", "Short.") for n in range(1, 11)])
    attributes = connect.requests[0]["Attributes"]
    assert attributes["message_count"] == "8" and attributes["message_8_label"] == "Message 10"
    assert attributes["history_heading"].endswith("(2 earlier messages left out)")


def test_the_customers_message_id_puts_the_agents_reply_in_their_thread():
    handover, connect = connect_handover()
    send(handover, header_message_id="<c1@mail.example.com>")
    assert connect.requests[0]["EmailMessage"]["RawMessage"]["Headers"] == {"MESSAGE_ID": "<c1@mail.example.com>"}


@pytest.mark.parametrize("header", ["", "c1@mail.example.com", "<c1 @mail.example.com>", "<a@b> <c@d>",
                                    "<" + "x" * 997 + ">"])
def test_a_header_that_isnt_one_message_id_is_left_out(header):
    handover, connect = connect_handover()
    send(handover, header_message_id=header)
    assert "Headers" not in connect.requests[0]["EmailMessage"]["RawMessage"]


def test_a_message_id_connect_has_a_contact_for_is_left_out():
    client = FakeConnect([connect_error("InvalidRequestException", "Contact for this email messageID already exists")])
    handover = ConnectHandover(INSTANCE, "support@example.my.connect.aws", "help@help.example.com", client=client)
    assert send(handover, header_message_id="<c1@mail.example.com>") == "contact-2"
    first, second = client.requests
    assert "Headers" in first["EmailMessage"]["RawMessage"] and "Headers" not in second["EmailMessage"]["RawMessage"]
    assert first["ClientToken"] == second["ClientToken"] == "ses-1"


@pytest.mark.parametrize("error", [connect_error("InvalidRequestException", "Something else"),
                                   connect_error("ThrottlingException", "already exists")])
def test_other_errors_are_raised(error):
    client = FakeConnect([error])
    handover = ConnectHandover(INSTANCE, "support@example.my.connect.aws", "help@help.example.com", client=client)
    with pytest.raises(type(error)):
        send(handover, header_message_id="<c1@mail.example.com>")
    assert len(client.requests) == 1


def test_the_contact_starts_in_the_flow_that_opens_the_guide():
    handover, connect = connect_handover(flow_id="22222222-3333-4444-5555-666666666666")
    send(handover)
    assert connect.requests[0]["ContactFlowId"] == "22222222-3333-4444-5555-666666666666"


def test_a_follow_up_joins_the_earlier_contacts_chain():
    handover, connect = connect_handover()
    send(handover, follow_up=True, related_contact_id="contact-0")
    assert connect.requests[0]["RelatedContactId"] == "contact-0"
    assert connect.requests[0]["Attributes"]["follow_up"] == "true"


@pytest.mark.parametrize("overrides", [{"authenticated": False}, {"customer": ""}])
def test_a_sender_who_may_be_forged_never_becomes_the_contacts_customer(overrides):
    handover, connect = connect_handover()
    send(handover, **overrides)
    assert connect.requests[0]["FromEmailAddress"] == {"EmailAddress": "help@help.example.com"}


def test_a_long_note_and_a_subject_with_line_breaks_fit_the_limits():
    handover, connect = connect_handover()
    send(handover, summary="x" * 5000, subject="Hi\r\nBcc: x@example.com")
    [request] = connect.requests
    assert len(request["Description"]) == 4096 and request["Description"].endswith("…")
    assert len(request["Attributes"]["summary"]) == handover_module.MAX_SUMMARY
    assert "\n" not in request["Name"] and "\n" not in request["EmailMessage"]["RawMessage"]["Subject"]


def test_without_an_instance_or_address_no_contact_starts():
    connect = FakeConnect()
    assert send(ConnectHandover("", "support@example.my.connect.aws", client=connect)) == ""
    assert send(ConnectHandover(INSTANCE, "", client=connect)) == ""
    assert connect.requests == []


def test_a_role_in_the_instances_account_is_assumed_for_each_contact(monkeypatch):
    import boto3

    assumed, made = [], []

    class FakeSts:
        def assume_role(self, **request):
            assumed.append(request)
            return {"Credentials": {"AccessKeyId": "AKIA", "SecretAccessKey": "secret", "SessionToken": "token"}}

    def client(service, **kwargs):
        made.append((service, kwargs))
        return FakeConnect()

    monkeypatch.setattr(boto3, "client", client)
    role = "arn:aws:iam::111122223333:role/SpeedyDelivery-connect-handover"
    handover = ConnectHandover(INSTANCE, "support@example.my.connect.aws", "help@help.example.com", role_arn=role,
                               sts=FakeSts())
    send(handover)
    send(handover)
    assert [a["RoleArn"] for a in assumed] == [role, role]
    service, kwargs = made[0]
    config = kwargs.pop("config")
    assert (service, kwargs) == ("connect", {"region_name": "us-east-1", "aws_access_key_id": "AKIA",
                                             "aws_secret_access_key": "secret", "aws_session_token": "token"})
    assert (config.read_timeout, config.retries["total_max_attempts"]) == (10, 3)


def test_the_handover_email_is_sent_with_one_attempt(monkeypatch):
    # A retried SendEmail that timed out may send the call centre the email twice.
    import boto3

    made = []
    monkeypatch.setattr(boto3, "client", lambda service, **kwargs: made.append((service, kwargs)) or FakeSes())
    send(Handover("help@help.example.com", "callcentre@example.com"))
    [(service, kwargs)] = made
    assert service == "sesv2" and kwargs["config"].retries["total_max_attempts"] == 1
    assert (kwargs["config"].connect_timeout, kwargs["config"].read_timeout) == (5, 10)


def test_the_runtime_uses_connect_when_an_instance_is_set(monkeypatch):
    monkeypatch.setattr(handover_module, "CONNECT_INSTANCE_ARN", "")
    assert isinstance(handover_module.from_environment(), Handover)
    monkeypatch.setattr(handover_module, "CONNECT_INSTANCE_ARN", INSTANCE)
    assert isinstance(handover_module.from_environment(), ConnectHandover)


class FakeTable:
    def __init__(self, pages=None):
        self.put = []
        self.pages = pages or []

    def put_item(self, Item):
        self.put.append(Item)

    def query(self, **kwargs):
        return self.pages.pop(0)


def test_floats_are_stored_as_decimals_and_items_expire():
    table = FakeTable()
    ComplaintsStore(table).save({"Sender": "a", "MessageId": "m", "Confidence": 0.85, "Reasons": ["x"], "Summary": None})
    [item] = table.put
    assert item["Confidence"] == Decimal("0.85") and "Summary" not in item
    assert item["ExpiresAt"] > time.time() + 179 * 24 * 3600


class CountingTable:
    """update_item as DynamoDB runs a daily count's conditional update."""

    def __init__(self):
        self.items, self.requests = {}, []

    def update_item(self, **request):
        from botocore.exceptions import ClientError

        self.requests.append(request)
        key = (request["Key"]["Sender"], request["Key"]["MessageId"])
        values, item = request["ExpressionAttributeValues"], self.items.get(key)
        if item and (item["Handovers"] >= values[":limit"] or values[":id"] in item["MessageIds"]):
            raise ClientError({"Error": {"Code": "ConditionalCheckFailedException"},
                               "Item": {"MessageIds": {"SS": sorted(item["MessageIds"])}}}, "UpdateItem")
        item = self.items.setdefault(key, {"Handovers": 0, "MessageIds": set()})
        item["Handovers"] += 1
        item["MessageIds"] |= values[":ids"]


def test_handovers_are_counted_per_sender_and_day_and_an_email_counts_once():
    table = CountingTable()
    store = ComplaintsStore(table)
    assert [store.reserve_handover("a@example.com", "2026-12-08", f"m{n}", 2) for n in (1, 1, 2, 3)] == [
        True, True, True, False]
    assert store.reserve_handover("a@example.com", "2026-12-08", "m1", 2) is True
    assert store.reserve_handover("a@example.com", "2026-12-08", "m4", 2, authenticated=False) is True
    assert sorted(table.items) == [("a@example.com", "#handovers#2026-12-08"),
                                   ("a@example.com", "#handovers-unauthenticated#2026-12-08")]
    request = table.requests[0]
    assert request["ExpressionAttributeValues"][":expires"] < time.time() + 3 * 24 * 3600
    assert request["ReturnValuesOnConditionCheckFailure"] == "ALL_OLD"


def test_answers_are_counted_per_sender_and_for_the_account_in_their_own_items():
    from store import ACCOUNT

    table = CountingTable()
    store = ComplaintsStore(table)
    assert [store.reserve_answer("a@example.com", "2026-12-08", f"m{n}", 2) for n in (1, 1, 2, 3)] == [
        True, True, True, False]
    assert store.reserve_answer(ACCOUNT, "2026-12-08", "m1", 1000) is True
    assert sorted(table.items) == [("#account", "#answers#2026-12-08"), ("a@example.com", "#answers#2026-12-08")]
    assert table.requests[0]["UpdateExpression"].startswith("ADD Answers :one")
    # The handover count keeps the attribute it had before the answer count existed.
    store.reserve_handover("a@example.com", "2026-12-08", "m1", 5)
    assert table.requests[-1]["UpdateExpression"].startswith("ADD Handovers :one")


def test_a_table_error_other_than_the_limit_is_raised():
    from botocore.exceptions import ClientError

    class Throttled:
        def update_item(self, **request):
            raise ClientError({"Error": {"Code": "ProvisionedThroughputExceededException"}}, "UpdateItem")

    with pytest.raises(ClientError):
        ComplaintsStore(Throttled()).reserve_handover("a@example.com", "2026-12-08", "m1", 5)


def test_history_leaves_out_the_handover_counts():
    table = FakeTable([{"Items": [{"MessageId": "#handovers#2026-12-08", "Handovers": 1},
                                  {"MessageId": "ses-1", "ReceivedAt": "1"}]}])
    assert [i["MessageId"] for i in ComplaintsStore(table).history("a")] == ["ses-1"]


def test_history_reads_every_page_oldest_first():
    table = FakeTable([{"Items": [{"ReceivedAt": "2"}], "LastEvaluatedKey": {"k": 1}},
                       {"Items": [{"ReceivedAt": "1"}]}])
    assert [i["ReceivedAt"] for i in ComplaintsStore(table).history("a")] == ["1", "2"]
