# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Offline tests of scripts/setup_connect.py: the flows and the role it creates, and the preflight
that stops it first."""
import importlib.util
import json
import re
import sys
from argparse import Namespace
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
_spec = importlib.util.spec_from_file_location("setup_connect", ROOT / "scripts" / "setup_connect.py")
setup_connect = importlib.util.module_from_spec(_spec)
sys.modules["setup_connect"] = setup_connect
_spec.loader.exec_module(setup_connect)

# The example account numbers from the AWS documentation.
INSTANCE = "arn:aws:connect:us-east-1:444455556666:instance/11111111-2222-3333-4444-555555555555"
ROLE = "arn:aws:iam::444455556666:role/SpeedyDelivery-connect-handover"
RUNTIME_ROLE = "arn:aws:iam::111122223333:role/SpeedyDelivery-AgentCoreRole"
ADDRESS = "support@example.my.connect.aws"
ADDRESS_ARN = f"{INSTANCE}/email-address/a-1"
ADDRESS_FLOW = f"{INSTANCE}/contact-flow/f-1"
CONTEXT = {"connectInstanceArn": INSTANCE, "connectRoleArn": ROLE, "callCentreAddress": ADDRESS.upper()}
SAME_ACCOUNT = {**CONTEXT, "connectRoleArn": ""}


def test_only_the_runtimes_role_may_assume_it():
    [statement] = setup_connect.trust_policy(RUNTIME_ROLE)["Statement"]
    assert statement["Principal"] == {"AWS": RUNTIME_ROLE} and statement["Action"] == "sts:AssumeRole"


def test_it_may_only_start_email_contacts_on_the_instance():
    [statement] = setup_connect.permissions_policy(INSTANCE)["Statement"]
    assert statement["Action"] == "connect:StartEmailContact"
    assert statement["Resource"] == [INSTANCE, f"{INSTANCE}/contact-flow/*", f"{INSTANCE}/contact/*"]


def test_the_settings_come_from_the_cdk_context():
    settings = setup_connect.settings_from(CONTEXT)
    assert (settings["instanceId"], settings["region"], settings["account"]) == (
        "11111111-2222-3333-4444-555555555555", "us-east-1", "444455556666")
    assert (settings["roleName"], settings["address"], settings["stackName"]) == (
        "SpeedyDelivery-connect-handover", ADDRESS, "SpeedyDelivery")
    assert settings["flows"] == {"guide": "SpeedyDelivery-handover-guide", "handover": "SpeedyDelivery-handover"}


def test_without_an_instance_there_is_nothing_to_create():
    with pytest.raises(setup_connect.SetupError, match="emails the call centre"):
        setup_connect.settings_from({**CONTEXT, "connectInstanceArn": ""})


def test_an_instance_in_the_stacks_account_needs_no_role():
    settings = setup_connect.settings_from(SAME_ACCOUNT)
    assert (settings["roleArn"], settings["roleName"]) == ("", "")


class Stub:
    def __init__(self, **calls):
        self.__dict__.update(calls)


class FakeConnect(Stub):
    """The Amazon Connect calls the script makes, with the instance's flows in `flows`: {name: (arn, tags)}."""

    def __init__(self, *, status="ACTIVE", addresses=(ADDRESS,), flow=True, queue=True, flows=None):
        self.flows = dict(flows or {})
        self.written = []
        super().__init__(
            describe_instance=lambda InstanceId: {"Instance": {"InstanceStatus": status}},
            search_email_addresses=lambda **_: {"EmailAddresses": [
                {"EmailAddress": a, "EmailAddressId": "a-1", "EmailAddressArn": ADDRESS_ARN} for a in addresses]},
            list_flow_associations=lambda **_: {"FlowAssociationSummaryList": [
                {"ResourceId": ADDRESS_ARN, "FlowId": ADDRESS_FLOW}] if flow else []},
            describe_queue=lambda **_: {"Queue": {"OutboundEmailConfig": {"OutboundEmailAddressId": "a-1"} if queue else {}}})

    def get_paginator(self, name):
        pages = {"list_queues": [{"QueueSummaryList": [{"Id": "q-1", "Name": "BasicQueue"}]}],
                 "list_contact_flows": [{"ContactFlowSummaryList": [
                     {"Name": name, "Arn": arn} for name, (arn, _tags) in self.flows.items()]}]}[name]
        return Stub(paginate=lambda **_: pages)

    def list_tags_for_resource(self, resourceArn):
        return {"tags": next(tags for arn, tags in self.flows.values() if arn == resourceArn)}

    def create_contact_flow(self, **request):
        arn = f"{INSTANCE}/contact-flow/new-{len(self.written) + 1}"
        self.written.append(("create", arn, request))
        return {"ContactFlowArn": arn, "ContactFlowId": arn.rsplit("/", 1)[-1]}

    def update_contact_flow_content(self, **request):
        self.written.append(("update", request["ContactFlowId"], request))

    def delete_contact_flow(self, **request):
        self.written.append(("delete", request["ContactFlowId"], request))


TAGGED = {setup_connect.TAG["Key"]: setup_connect.TAG["Value"]}


def clients(*, caller="444455556666", sandbox=False, role=None, **connect):
    from botocore.exceptions import ClientError

    def get_role(RoleName):
        if role is None:
            raise ClientError({"Error": {"Code": "NoSuchEntity"}}, "GetRole")
        return {"Role": {"RoleName": RoleName}}

    return {
        "sts": Stub(get_caller_identity=lambda: {"Account": caller}),
        "connect": FakeConnect(**connect),
        "sesv2": Stub(get_account=lambda: {"ProductionAccessEnabled": not sandbox, "SendQuota": {"Max24HourSend": 200}}),
        "iam": Stub(get_role=get_role, list_role_tags=lambda RoleName: {"Tags": role or []}),
    }


def test_a_ready_instance_passes_with_no_notes():
    checked = setup_connect.preflight(setup_connect.settings_from(CONTEXT), clients())
    assert (checked.notes, checked.address_flow_arn, checked.flows) == ([], ADDRESS_FLOW, {})


def test_the_preflight_notes_what_would_stop_a_reply_reaching_the_customer():
    notes = setup_connect.preflight(setup_connect.settings_from(CONTEXT), clients(queue=False, sandbox=True)).notes
    assert any("No queue sends from" in n for n in notes) and any("sandbox" in n for n in notes)


@pytest.mark.parametrize("overrides, words", [
    ({"caller": "111122223333"}, "--connect-profile"),
    ({"status": "CREATION_IN_PROGRESS"}, "not ACTIVE"),
    ({"addresses": ("other@example.my.connect.aws",)}, "isn't an email address of the instance"),
    ({"flow": False}, "No flow is associated"),
    ({"role": [{"Key": "owner", "Value": "someone"}]}, "didn't create it"),
    ({"flows": {"SpeedyDelivery-handover": (f"{INSTANCE}/contact-flow/x", {})}}, "didn't create it"),
    ({"flows": {"SpeedyDelivery-handover": (ADDRESS_FLOW, TAGGED)}}, "pass each contact to itself"),
])
def test_the_preflight_stops_before_anything_is_created(overrides, words):
    with pytest.raises(setup_connect.SetupError, match=words):
        setup_connect.preflight(setup_connect.settings_from(CONTEXT), clients(**overrides))


def test_a_role_this_script_made_is_written_again():
    notes = setup_connect.preflight(setup_connect.settings_from(CONTEXT), clients(role=[setup_connect.TAG])).notes
    assert any("exists already" in n for n in notes)


def test_an_instance_in_the_stacks_account_is_checked_without_iam():
    fake = clients()
    fake["iam"] = Stub()  # any IAM call fails
    assert setup_connect.preflight(setup_connect.settings_from(SAME_ACCOUNT), fake).notes == []


def guide_references(content) -> set:
    return set(re.findall(r"\$\.Attributes\.(\w+)", json.dumps(content)))


def test_every_attribute_the_guide_shows_is_one_the_runtime_sets():
    import handover

    connect = Stub(requests=[])
    connect.start_email_contact = lambda **request: connect.requests.append(request) or {"ContactId": "c-1"}
    handover.ConnectHandover(INSTANCE, ADDRESS, "help@help.example.com", client=connect, flow_id="").send(
        customer="a@example.com", subject="s", reasons=["r"], text="t", message_id="m", received_at="")
    shown = guide_references(setup_connect.guide_flow("us-east-1"))
    assert shown and shown <= set(connect.requests[0]["Attributes"])


def test_the_guide_shows_exactly_as_many_messages_as_the_contact_has():
    import handover

    actions = {a["Identifier"]: a for a in setup_connect.guide_flow("us-east-1")["Actions"]}
    count = actions["count"]
    assert count["Parameters"] == {"ComparisonValue": "$.Attributes.message_count"}
    assert {c["Condition"]["Operands"][0]: c["NextAction"] for c in count["Transitions"]["Conditions"]} == {
        str(n): f"show-{n}" for n in range(1, handover.MESSAGE_SLOTS + 1)}
    assert count["Transitions"]["Errors"] == [{"NextAction": "show-0", "ErrorType": "NoMatchingCondition"}]
    for n in range(handover.MESSAGE_SLOTS + 1):
        view = actions[f"show-{n}"]["Parameters"]
        assert view["ViewResource"] == {"Id": "arn:aws:connect:us-east-1:aws:view/list:1"}
        assert guide_references(view) & {f"message_{i}" for i in range(1, 9)} == {f"message_{i}" for i in range(1, n + 1)}
        assert ("history_heading" in guide_references(view)) == (n > 0)


def test_the_handover_flow_opens_the_guide_then_passes_the_contact_to_the_addresss_flow():
    flow = setup_connect.handover_flow("guide-arn", ADDRESS_FLOW)
    actions = {a["Identifier"]: a for a in flow["Actions"]}
    assert flow["StartAction"] == "open-the-guide"
    assert actions["open-the-guide"]["Parameters"] == {"EventHooks": {"DefaultAgentUI": "guide-arn"}}
    assert actions["address-flow"]["Parameters"] == {"ContactFlowId": ADDRESS_FLOW}
    # Connect refused the flow without it: "Action is missing required property. Path:
    # Actions[1].Transitions.NextAction" (2026-12-09).
    assert actions["address-flow"]["Transitions"]["NextAction"] == "end"
    # Flow logs would hold the guide's inputs, the customer's text.
    for content in (flow, setup_connect.guide_flow("us-east-1")):
        assert "UpdateFlowLoggingBehavior" not in json.dumps(content)


def test_setup_writes_the_guide_then_the_flow_that_opens_it_and_prints_the_flow_id(capsys):
    fake = clients()
    setup_connect.setup(Namespace(dry_run=False), setup_connect.settings_from(SAME_ACCOUNT), fake, "")
    [(_, guide_arn, guide), (_, flow_arn, flow)] = fake["connect"].written
    assert (guide["Name"], flow["Name"]) == ("SpeedyDelivery-handover-guide", "SpeedyDelivery-handover")
    assert guide["Tags"] == flow["Tags"] == TAGGED
    assert json.loads(flow["Content"])["Actions"][0]["Parameters"]["EventHooks"]["DefaultAgentUI"] == guide_arn
    assert "Set connectFlowId to new-2" in capsys.readouterr().out


def test_setup_writes_its_own_flows_again_and_a_dry_run_writes_nothing():
    flows = {"SpeedyDelivery-handover-guide": (f"{INSTANCE}/contact-flow/g-1", TAGGED),
             "SpeedyDelivery-handover": (f"{INSTANCE}/contact-flow/h-1", TAGGED)}
    fake = clients(flows=flows)
    setup_connect.setup(Namespace(dry_run=True), setup_connect.settings_from(SAME_ACCOUNT), fake, "")
    assert fake["connect"].written == []
    setup_connect.setup(Namespace(dry_run=False), setup_connect.settings_from(SAME_ACCOUNT), fake, "")
    assert [(what, flow_id) for what, flow_id, _ in fake["connect"].written] == [("update", "g-1"), ("update", "h-1")]


def test_teardown_removes_its_flows_the_one_that_names_the_guide_first():
    flows = {"SpeedyDelivery-handover-guide": (f"{INSTANCE}/contact-flow/g-1", TAGGED),
             "SpeedyDelivery-handover": (f"{INSTANCE}/contact-flow/h-1", TAGGED)}
    fake = clients(flows=flows)
    setup_connect.teardown(setup_connect.settings_from(SAME_ACCOUNT), fake)
    assert [(what, flow_id) for what, flow_id, _ in fake["connect"].written] == [("delete", "h-1"), ("delete", "g-1")]


def test_teardown_leaves_a_role_it_didnt_create():
    with pytest.raises(setup_connect.SetupError, match="left alone"):
        setup_connect.teardown(setup_connect.settings_from(CONTEXT), clients(role=[{"Key": "owner", "Value": "someone"}]))
