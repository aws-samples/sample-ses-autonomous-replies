#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Set up the Amazon Connect instance for the Speedy Delivery runtime's email contacts.

Usage, from the Speedy_Delivery_sample folder, after npx cdk deploy, with credentials for the Amazon Connect
instance's account:
    python scripts/setup_connect.py --connect-profile connect-admin --dry-run
    python scripts/setup_connect.py --connect-profile connect-admin
    python scripts/setup_connect.py --connect-profile connect-admin --teardown

It reads connectInstanceArn, connectRoleArn and callCentreAddress from deployment/cdk.context.json,
and, for a role, the runtime's role from the stack's outputs, with the stack account's credentials
(AWS_PROFILE or --profile).

What it creates, in the instance's account, each tagged, so --teardown removes only what has the
tag:
- Two flows. The handover flow opens the guide, a step-by-step guide that shows the agent the note
  and the conversation so far, then passes the contact to the flow associated with the call-centre
  address. Set connectFlowId to the handover flow's ID, which the script prints, and deploy again.
- With connectRoleArn set, for an instance in another account: the IAM role it names, which only
  the runtime's role may assume, allowed only connect:StartEmailContact on the instance. An
  instance in the stack's own account needs no role: the runtime's own role may start contacts.

The preflight, which creates nothing, also checks what makes an agent's reply reach the customer:
the call-centre address is one of the instance's email addresses, a flow is associated with it, a
queue sends from it, and SES in the instance's Region can send to customers.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys
from dataclasses import dataclass, field

ROOT = pathlib.Path(__file__).resolve().parent.parent
CONTEXT_FILE = ROOT / "deployment" / "cdk.context.json"
sys.path.insert(0, str(ROOT / "source" / "agent-code"))
import handover  # noqa: E402 - the attribute names the guide shows are the runtime's

DEFAULT_STACK = "SpeedyDelivery"
POLICY_NAME = "start-email-contact"
TAG = {"Key": "created-by", "Value": "speedy-delivery-setup-connect"}
# How long the guide may stay open in the agent workspace.
GUIDE_SECONDS = "86400"


class SetupError(RuntimeError):
    """Setup stopped. The message says why and what to do."""


# -- What gets created -----------------------------------------------------------------------

def trust_policy(runtime_role_arn: str) -> dict:
    """Only the runtime's role may assume it."""
    return {"Version": "2012-10-17", "Statement": [{
        "Effect": "Allow",
        "Principal": {"AWS": runtime_role_arn},
        "Action": "sts:AssumeRole",
    }]}


def permissions_policy(instance_arn: str) -> dict:
    """StartEmailContact on the instance, and nothing else. The service authorization reference lists
    the instance's flows as the resource, but IAM checks the instance itself, and with RelatedContactId
    the related contact too (seen 2026-12-02), so all three are granted."""
    return {"Version": "2012-10-17", "Statement": [{
        "Sid": "StartEmailContact",
        "Effect": "Allow",
        "Action": "connect:StartEmailContact",
        "Resource": [instance_arn, f"{instance_arn}/contact-flow/*", f"{instance_arn}/contact/*"],
    }]}


def flow_names(stack_name: str) -> dict:
    return {"guide": f"{stack_name}-handover-guide", "handover": f"{stack_name}-handover"}


def guide_flow(region: str) -> dict:
    """The step-by-step guide: the note and the conversation so far, in the list view. One view for
    each number of earlier messages, because the list shows an item with no text as an empty row.
    The detail view, tried first, put its sections in narrow columns (both seen 2026-12-09)."""
    def show(count: int) -> dict:
        items = [{"Heading": "Summary, with personal details removed", "Description": "$.Attributes.summary"}]
        if count:
            items.append({"Heading": "$.Attributes.history_heading", "Description": ""})
            for n in range(1, count + 1):
                label, text = handover.message_keys(n)
                items.append({"Heading": f"$.Attributes.{label}", "Description": f"$.Attributes.{text}"})
        items.append({"Heading": "What the customer was sent", "Description": "$.Attributes.sent"})
        return {"Identifier": f"show-{count}", "Type": "ShowView",
                "Parameters": {"ViewResource": {"Id": f"arn:aws:connect:{region}:aws:view/list:1"},
                               "InvocationTimeLimitSeconds": GUIDE_SECONDS,
                               "ViewData": {
                                   "Heading": "$.Attributes.note_heading",
                                   "SubHeading": "$.Attributes.why",
                                   "AttributeBar": [
                                       {"Label": "Order", "Value": "$.Attributes.order"},
                                       {"Label": "Credit", "Value": "$.Attributes.credit"},
                                       {"Label": "Category", "Value": "$.Attributes.category_line"},
                                       {"Label": "Customer", "Value": "$.Attributes.customer"},
                                       {"Label": "Received", "Value": "$.Attributes.received"}],
                                   "Items": items,
                                   "Back": {"Label": "Close the note"}}},
                "Transitions": {"NextAction": "end", "Errors": [
                    {"NextAction": "end", "ErrorType": error}
                    for error in ("NoMatchingError", "NoMatchingCondition", "TimeLimitExceeded")]}}

    count = {"Identifier": "count", "Type": "Compare",
             "Parameters": {"ComparisonValue": "$.Attributes.message_count"},
             "Transitions": {"NextAction": "show-0",
                             "Conditions": [{"NextAction": f"show-{n}",
                                             "Condition": {"Operator": "Equals", "Operands": [str(n)]}}
                                            for n in range(1, handover.MESSAGE_SLOTS + 1)],
                             "Errors": [{"NextAction": "show-0", "ErrorType": "NoMatchingCondition"}]}}
    end = {"Identifier": "end", "Type": "DisconnectParticipant", "Parameters": {}, "Transitions": {}}
    return {"Version": "2019-10-30", "StartAction": "count",
            "Actions": [count, *[show(n) for n in range(handover.MESSAGE_SLOTS + 1)], end]}


def handover_flow(guide_arn: str, address_flow_arn: str) -> dict:
    """Opens the guide when an agent accepts the contact, then passes the contact to the address's
    own flow, which routes it to a queue. Neither flow turns flow logging on: the guide's inputs
    hold the customer's text."""
    return {"Version": "2019-10-30", "StartAction": "open-the-guide", "Actions": [
        {"Identifier": "open-the-guide", "Type": "UpdateContactEventHooks",
         "Parameters": {"EventHooks": {"DefaultAgentUI": guide_arn}},
         "Transitions": {"NextAction": "address-flow",
                         "Errors": [{"NextAction": "address-flow", "ErrorType": "NoMatchingError"}]}},
        {"Identifier": "address-flow", "Type": "TransferToFlow",
         "Parameters": {"ContactFlowId": address_flow_arn},
         # Connect refuses the flow without a NextAction here (2026-12-09).
         "Transitions": {"NextAction": "end", "Errors": [{"NextAction": "end", "ErrorType": "NoMatchingError"}]}},
        {"Identifier": "end", "Type": "DisconnectParticipant", "Parameters": {}, "Transitions": {}}]}


# -- Talking to AWS ------------------------------------------------------------------------

def error_code(error) -> str:
    return getattr(error, "response", {}).get("Error", {}).get("Code", "")


def read_context() -> dict:
    try:
        return json.loads(CONTEXT_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise SetupError(f"Could not read {CONTEXT_FILE.relative_to(ROOT)}: {error}") from None


def settings_from(context: dict) -> dict:
    instance, role = str(context.get("connectInstanceArn") or ""), str(context.get("connectRoleArn") or "")
    address = str(context.get("callCentreAddress") or "").lower()
    if not instance:
        raise SetupError("connectInstanceArn isn't set in deployment/cdk.context.json, so the runtime emails the "
                         "call centre and needs nothing in Amazon Connect.")
    parts = instance.split(":")
    stack_name = str(context.get("stackName") or DEFAULT_STACK)
    return {"instanceArn": instance, "instanceId": instance.rsplit("/", 1)[-1], "region": parts[3],
            "account": parts[4], "roleArn": role, "roleName": role.rsplit("/", 1)[-1] if role else "",
            "address": address, "stackName": stack_name, "flows": flow_names(stack_name),
            "flowId": str(context.get("connectFlowId") or "")}


def runtime_role(cloudformation, stack_name: str) -> str:
    from botocore.exceptions import ClientError

    try:
        stack = cloudformation.describe_stacks(StackName=stack_name)["Stacks"][0]
    except ClientError as error:
        raise SetupError(f"Stack {stack_name} wasn't found. Run npx cdk deploy first, with connectRoleArn set.") from error
    outputs = {o["OutputKey"]: o["OutputValue"] for o in stack.get("Outputs", [])}
    if outputs.get("ConnectRoleArn") in (None, "none"):
        raise SetupError(f"Stack {stack_name} was deployed without connectRoleArn. Deploy it again with the setting.")
    return outputs["RuntimeRoleArn"]


@dataclass
class Checked:
    """What the preflight found."""
    address_flow_arn: str
    notes: list[str] = field(default_factory=list)
    # The ARN of each of this script's flows that exists already, by its key in flow_names().
    flows: dict[str, str] = field(default_factory=dict)


def existing_flows(settings: dict, connect) -> dict[str, str]:
    """This script's flows that exist already. Stops on a flow of the same name it didn't create."""
    wanted = {name: key for key, name in settings["flows"].items()}
    found = {}
    for page in connect.get_paginator("list_contact_flows").paginate(InstanceId=settings["instanceId"],
                                                                     ContactFlowTypes=["CONTACT_FLOW"]):
        for flow in page.get("ContactFlowSummaryList", []):
            if flow.get("Name") in wanted:
                found[wanted[flow["Name"]]] = flow["Arn"]
    for key, arn in found.items():
        tags = connect.list_tags_for_resource(resourceArn=arn).get("tags", {})
        if tags.get(TAG["Key"]) != TAG["Value"]:
            raise SetupError(f"Flow {settings['flows'][key]} already exists and this script didn't create it. "
                             "Rename that flow, or use another stackName.")
    return found


def preflight(settings: dict, clients: dict) -> Checked:
    """Stops on anything that would make setup fail or the contacts unanswerable, and notes what
    would stop an agent's reply reaching a customer. Creates nothing."""
    from botocore.exceptions import ClientError

    account = clients["sts"].get_caller_identity()["Account"]
    if account != settings["account"]:
        raise SetupError(f"These credentials are for account {account}, but the Amazon Connect instance is in "
                         f"{settings['account']}. Use --connect-profile with that account's credentials.")
    if settings["roleArn"] and settings["roleArn"].split(":")[4] != settings["account"]:
        raise SetupError(f"connectRoleArn must be in the instance's account, {settings['account']}.")
    connect = clients["connect"]
    try:
        instance = connect.describe_instance(InstanceId=settings["instanceId"])["Instance"]
    except ClientError as error:
        raise SetupError(f"Instance {settings['instanceArn']} wasn't found: {error_code(error)}.") from None
    if instance.get("InstanceStatus") != "ACTIVE":
        raise SetupError(f"Instance {settings['instanceId']} is {instance.get('InstanceStatus')}, not ACTIVE.")

    found = connect.search_email_addresses(InstanceId=settings["instanceId"], MaxResults=100)
    addresses = [a for a in found.get("EmailAddresses", []) if a.get("EmailAddress", "").lower() == settings["address"]]
    if not addresses:
        raise SetupError(f"callCentreAddress {settings['address']} isn't an email address of the instance. Set it to "
                         "one of the instance's addresses, in Channels, Email addresses.")
    address_arn = addresses[0].get("EmailAddressArn", "")
    associations = connect.list_flow_associations(InstanceId=settings["instanceId"], ResourceType="INBOUND_EMAIL")
    address_flow = next((f.get("FlowId", "") for f in associations.get("FlowAssociationSummaryList", [])
                         if f.get("ResourceId") == address_arn), "")
    if not address_flow:
        raise SetupError(f"No flow is associated with {settings['address']}, so a contact would go to no queue. "
                         "Associate an inbound flow with the address.")
    checked = Checked(address_flow_arn=address_flow, flows=existing_flows(settings, connect))
    if address_flow in checked.flows.values():
        raise SetupError(f"{settings['address']} is associated with this script's own flow, which would pass each "
                         "contact to itself. Associate the address with a flow that routes to a queue.")
    for key in checked.flows:
        checked.notes.append(f"Flow {settings['flows'][key]} exists already: its content will be written again.")

    queues = []
    for page in connect.get_paginator("list_queues").paginate(InstanceId=settings["instanceId"], QueueTypes=["STANDARD"]):
        for queue in page["QueueSummaryList"]:
            config = connect.describe_queue(InstanceId=settings["instanceId"], QueueId=queue["Id"])["Queue"]
            if (config.get("OutboundEmailConfig") or {}).get("OutboundEmailAddressId") == addresses[0].get("EmailAddressId"):
                queues.append(queue["Name"])
    if not queues:
        checked.notes.append(f"No queue sends from {settings['address']}. Set it as the queue's outbound email "
                             "address, so agents answer from it, and the engine recognizes mail from it.")

    sending = clients["sesv2"].get_account()
    if not sending.get("ProductionAccessEnabled"):
        checked.notes.append(
            f"SES is in the sandbox in {settings['region']} in this account: agents' replies reach verified addresses "
            f"only, up to {sending.get('SendQuota', {}).get('Max24HourSend', 0):g} a day. Verify your test addresses "
            "there, or request production access.")
    if settings["roleArn"]:
        try:
            role = clients["iam"].get_role(RoleName=settings["roleName"])["Role"]
            tags = clients["iam"].list_role_tags(RoleName=settings["roleName"]).get("Tags", [])
            if TAG not in tags:
                raise SetupError(f"IAM role {settings['roleName']} already exists and this script didn't create it. "
                                 "Choose another name in connectRoleArn.")
            checked.notes.append(f"IAM role {role['RoleName']} exists already: its policies will be written again.")
        except ClientError as error:
            if error_code(error) != "NoSuchEntity":
                raise
    return checked


def write_flow(connect, settings: dict, checked: Checked, key: str, content: dict, description: str) -> str:
    """Creates the flow, or writes an existing one's content again, and returns its ARN."""
    if key in checked.flows:
        arn = checked.flows[key]
        connect.update_contact_flow_content(InstanceId=settings["instanceId"], ContactFlowId=arn.rsplit("/", 1)[-1],
                                            Content=json.dumps(content))
        return arn
    return connect.create_contact_flow(InstanceId=settings["instanceId"], Name=settings["flows"][key],
                                       Type="CONTACT_FLOW", Description=description, Content=json.dumps(content),
                                       Tags={TAG["Key"]: TAG["Value"]})["ContactFlowArn"]


def setup(args, settings: dict, clients: dict, runtime_role_arn: str) -> None:
    checked = preflight(settings, clients)
    for line in checked.notes:
        print(f"Note: {line}")
    print(f"Account {settings['account']}, instance {settings['instanceId']} in {settings['region']}.")
    print(f"Contacts go to {settings['address']}, whose flow is {checked.address_flow_arn.rsplit('/', 1)[-1]}.")
    if settings["roleArn"]:
        print(f"The runtime's role {runtime_role_arn} may assume {settings['roleArn']}.")
    if args.dry_run:
        print(f"Dry run: the checks passed and nothing was created. It would write the flows "
              f"{settings['flows']['guide']} and {settings['flows']['handover']}.")
        if settings["roleArn"]:
            print("The role's policies would be:")
            print(json.dumps({"trust": trust_policy(runtime_role_arn),
                              POLICY_NAME: permissions_policy(settings["instanceArn"])}, indent=2))
        return
    step = 0
    if settings["roleArn"]:
        iam = clients["iam"]
        from botocore.exceptions import ClientError

        try:
            iam.create_role(RoleName=settings["roleName"],
                            AssumeRolePolicyDocument=json.dumps(trust_policy(runtime_role_arn)),
                            Description="Speedy Delivery: start Amazon Connect email contacts for emails that need a person.",
                            MaxSessionDuration=3600, Tags=[TAG])
            print(f"1. IAM role {settings['roleName']}")
        except ClientError as error:
            if error_code(error) != "EntityAlreadyExists":
                raise
            iam.update_assume_role_policy(RoleName=settings["roleName"],
                                          PolicyDocument=json.dumps(trust_policy(runtime_role_arn)))
            print(f"1. IAM role {settings['roleName']}, trust policy written again")
        iam.put_role_policy(RoleName=settings["roleName"], PolicyName=POLICY_NAME,
                            PolicyDocument=json.dumps(permissions_policy(settings["instanceArn"])))
        print(f"2. Its policy {POLICY_NAME}: connect:StartEmailContact on the instance")
        step = 2
    connect = clients["connect"]
    guide = write_flow(connect, settings, checked, "guide", guide_flow(settings["region"]),
                       "Speedy Delivery: shows the agent the handover note and the conversation so far.")
    print(f"{step + 1}. Flow {settings['flows']['guide']}, the guide")
    flow = write_flow(connect, settings, checked, "handover", handover_flow(guide, checked.address_flow_arn),
                      "Speedy Delivery: opens the guide, then passes the contact to the address's flow.")
    flow_id = flow.rsplit("/", 1)[-1]
    print(f"{step + 2}. Flow {settings['flows']['handover']}, which opens the guide and passes the contact on")
    if settings["flowId"] == flow_id:
        print("\nDone. connectFlowId is set already. Try flow C in source/test/email-test-plan.html.")
    else:
        print(f"\nDone. Set connectFlowId to {flow_id} in deployment/cdk.context.json, with "
              f"scripts/configure.py --no-input --set connectFlowId={flow_id}, then run npx cdk deploy. Until then, contacts "
              "start in the address's flow, without the guide.")


def teardown(settings: dict, clients: dict) -> None:
    from botocore.exceptions import ClientError

    connect = clients["connect"]
    flows = existing_flows(settings, connect)
    if settings["flowId"] and any(arn.endswith(f"/{settings['flowId']}") for arn in flows.values()):
        print("Note: connectFlowId names a flow this removes. Until you deploy without it, contacts fail to start.")
    # The handover flow first: it names the guide.
    for key in ("handover", "guide"):
        if key in flows:
            connect.delete_contact_flow(InstanceId=settings["instanceId"], ContactFlowId=flows[key].rsplit("/", 1)[-1])
            print(f"Removed flow {settings['flows'][key]}")
        else:
            print(f"Already gone: flow {settings['flows'][key]}")
    if not settings["roleArn"]:
        return
    iam = clients["iam"]
    try:
        tags = iam.list_role_tags(RoleName=settings["roleName"]).get("Tags", [])
    except ClientError as error:
        if error_code(error) == "NoSuchEntity":
            print(f"Already gone: IAM role {settings['roleName']}")
            return
        raise
    if TAG not in tags:
        raise SetupError(f"IAM role {settings['roleName']} wasn't created by this script, so it was left alone.")
    try:
        iam.delete_role_policy(RoleName=settings["roleName"], PolicyName=POLICY_NAME)
    except ClientError as error:
        if error_code(error) != "NoSuchEntity":
            raise
    iam.delete_role(RoleName=settings["roleName"])
    print(f"Removed IAM role {settings['roleName']}. The runtime can't start contacts until you deploy without "
          "connectInstanceArn, or run this script again.")


# -- Command line ----------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--profile", help="The stack account's profile. Default: AWS_PROFILE.")
    parser.add_argument("--region", help="The stack's Region. Default: AWS_DEFAULT_REGION.")
    parser.add_argument("--connect-profile", help="The Amazon Connect instance account's profile. Default: --profile.")
    parser.add_argument("--dry-run", action="store_true", help="Run the checks and say what would be written. Create nothing.")
    parser.add_argument("--teardown", action="store_true", help="Remove the flows and the role this script created.")
    args = parser.parse_args()

    import boto3

    try:
        settings = settings_from(read_context())
        connect_session = boto3.Session(profile_name=args.connect_profile or args.profile, region_name=settings["region"])
        clients = {name: connect_session.client(name) for name in ("sts", "iam", "connect", "sesv2")}
        if args.teardown:
            teardown(settings, clients)
            return
        runtime_role_arn = ""
        if settings["roleArn"]:
            stack_session = boto3.Session(profile_name=args.profile, region_name=args.region)
            if not stack_session.region_name:
                parser.error("Set AWS_DEFAULT_REGION, or --region, to the stack's Region.")
            runtime_role_arn = runtime_role(stack_session.client("cloudformation"), settings["stackName"])
        setup(args, settings, clients, runtime_role_arn)
    except SetupError as error:
        sys.exit(f"Stopped: {error}")


if __name__ == "__main__":
    main()
