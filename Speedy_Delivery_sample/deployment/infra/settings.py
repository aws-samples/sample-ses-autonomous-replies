# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""The deployment's settings, read from CDK context.

Put them in deployment/cdk.context.json, which git ignores, or pass them with
`cdk deploy -c key=value`. Never add these keys to cdk.json: a key there wins over
cdk.context.json. AGENTS.md explains each setting and how to check it.
"""
from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass

# Addresses and domains are checked a part at a time, so that no pattern repeats a group holding a
# quantifier, which Semgrep's regex_dos rule flags. A DNS label is 1 to 63 characters (RFC 1035).
LOCAL_PART = re.compile(r"[A-Za-z0-9._%+-]+")
LABEL = re.compile(r"[A-Za-z0-9-]{1,63}")
# The company name is the display name of the answers' and handovers' From header, written
# unquoted. In an unquoted display name, RFC 5322 doesn't allow these characters, and a comma can
# split one From address into two, which SES refuses.
NAME = re.compile(r"^[^\"\\<>\r\n,;:@()\[\]]{1,64}$")
STACK_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9-]{0,63}$")
CONNECT_INSTANCE = re.compile(r"^arn:aws:connect:([a-z0-9-]+):(\d{12}):instance/([0-9a-f-]{36})$")
ROLE = re.compile(r"^arn:aws:iam::(\d{12}):role/[A-Za-z0-9+=,.@_-]{1,64}$")
FLOW_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
# The inference-profile prefixes whose model ID is the profile ID without the prefix. The
# runtime role's foundation-model grant is derived that way.
PROFILE_PREFIXES = ("us", "eu", "apac", "jp", "au", "global")
REGION_PREFIX = {"us": "us", "ca": "us", "eu": "eu", "ap": "apac"}
DEFAULT_STACK = "SpeedyDelivery"
SMALL_MODEL = "anthropic.claude-haiku-5-5"
LARGE_MODEL = "anthropic.claude-opus-4-5-20251101-v1:0"


@dataclass(frozen=True)
class Settings:
    stack_name: str
    account: str
    region: str
    support_address: str
    call_centre_address: str
    ses_identity: str
    company_name: str
    small_model_id: str
    large_model_id: str
    small_model_thinking: str
    require_dmarc: bool
    # Test addresses that act as the sample's customers: {"you@example.org": ["ana@example.com"]},
    # or ["*"] for every one.
    customer_aliases: dict
    # A mailbox a person on the team reads: the alarms, and the headers of emails too large for
    # the Reply action, reach it through an SNS topic.
    alert_address: str
    # The Amazon Connect instance that gets each email that needs a person, as an email contact,
    # and the role in the instance's account that the runtime assumes when that account isn't the
    # stack's. Without an instance, the runtime emails the call-centre address instead. The flow,
    # which scripts/setup_connect.py creates, opens the guide that shows the agent the note.
    connect_instance_arn: str = ""
    connect_role_arn: str = ""
    connect_flow_id: str = ""

    @property
    def runtime_name(self) -> str:
        return re.sub(r"[^A-Za-z0-9_]", "_", self.stack_name)[:48]

    @property
    def connect_region(self) -> str:
        return self.connect_instance_arn.split(":")[3] if self.connect_instance_arn else ""

    @property
    def connect_account(self) -> str:
        return self.connect_instance_arn.split(":")[4] if self.connect_instance_arn else ""


def is_domain(text: str) -> bool:
    labels = text.split(".")
    return len(labels) > 1 and all(LABEL.fullmatch(label) for label in labels)


def is_address(text: str) -> bool:
    local, at, domain = text.partition("@")
    return bool(at and LOCAL_PART.fullmatch(local)) and is_domain(domain)


def default_model_ids(region: str) -> tuple[str, str] | tuple[None, None]:
    """The Region's geographic inference profiles for the two models, or None for a Region without a known one."""
    prefix = REGION_PREFIX.get(region.split("-", 1)[0], "") if region else ""
    return (f"{prefix}.{SMALL_MODEL}", f"{prefix}.{LARGE_MODEL}") if prefix else (None, None)


def _flag(value, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() not in ("false", "no", "0", "off")


def load(node) -> Settings:
    """Reads and checks the settings. Raises ValueError listing every problem at once."""
    found, problems = read(node.try_get_context, region=os.environ.get("CDK_DEFAULT_REGION", ""),
                           account=os.environ.get("CDK_DEFAULT_ACCOUNT", ""))
    if problems:
        raise ValueError("The deployment settings need attention:\n- " + "\n- ".join(problems))
    return found


def read(get: Callable[[str], object], *, region: str, account: str) -> tuple[Settings | None, list[str]]:
    """Checks the settings that get returns, by key. Returns them, or None and every problem found.

    Each problem starts with the name of the setting it's about. scripts/configure.py relies on that to
    show each problem with its question.
    """
    problems = []
    if not region or not account:
        problems.append("Set an AWS account and Region (AWS_REGION, or a profile with a Region).")

    def text(key: str, valid: Callable[[str], object], explain: str, default: str | None = None) -> str:
        value = get(key)
        value = default if value in (None, "") else str(value).strip()
        if value is None:
            problems.append(f"{key} is missing: {explain}")
            return ""
        if not valid(value):
            problems.append(f"{key} {value!r} is not valid: {explain}")
        return value

    stack_name = text("stackName", STACK_NAME.match, "a letter, then letters, digits or hyphens.", DEFAULT_STACK)
    support = text("supportAddress", is_address,
                      "the one address customers write to and answers come from, such as help@help.example.com.").lower()
    call_centre = text("callCentreAddress", is_address, "where emails that need a person are sent: a team mailbox, or "
                       "the Amazon Connect instance's email address with connectInstanceArn.").lower()
    identity = text("sesIdentity", is_domain, "the verified SES domain identity the support address is under, such as example.com.").lower()
    company = text("companyName", NAME.match, "the company named in the AI notice on every reply: 1 to 64 characters, "
                   "without quotes, backslashes, line breaks or any of , ; : @ ( ) [ ] < >.")
    alerts = text("alertAddress", is_address, "a mailbox a person on the team reads, for the alarms and the emails too "
                  "large for the Reply action, such as support-team@example.com.").lower()
    if is_address(alerts) and is_address(support) and alerts.split("@", 1)[1] == support.split("@", 1)[1]:
        problems.append(f"alertAddress {alerts!r} must not be on {support.split('@', 1)[1]}: the ingress point takes "
                        "that domain's mail to the engine, not to a person.")

    if is_address(support) and identity:
        domain = support.split("@", 1)[1]
        if domain != identity and not domain.endswith("." + identity):
            problems.append(f"supportAddress {support!r} is not on sesIdentity {identity!r} or a subdomain of it.")
        if domain == identity:
            problems.append("supportAddress must be on a subdomain of sesIdentity: the subdomain's MX record "
                            "points to the ingress point, so it must receive no other mail.")

    small_default, large_default = default_model_ids(region)
    small = text("smallModelId", re.compile(r"^[a-z]+\.[A-Za-z0-9.:-]+$").match, "an inference profile ID.",
                 small_default)
    large = text("largeModelId", re.compile(r"^[a-z]+\.[A-Za-z0-9.:-]+$").match, "an inference profile ID.",
                 large_default)
    for key, model in (("smallModelId", small), ("largeModelId", large)):
        if model and model.split(".", 1)[0] not in PROFILE_PREFIXES:
            problems.append(f"{key} {model!r} must start with one of {', '.join(p + '.' for p in PROFILE_PREFIXES)}")
    thinking = str(get("smallModelThinking") or "off")
    if thinking not in ("off", "default"):
        problems.append(f"smallModelThinking {thinking!r} must be off or default.")

    aliases = get("customerAliases") or {}
    if isinstance(aliases, str):
        try:
            aliases = json.loads(aliases)
        except json.JSONDecodeError:
            aliases = None
    def customers_ok(value) -> bool:
        values = [value] if isinstance(value, str) else value
        return isinstance(values, list) and bool(values) and all(
            isinstance(v, str) and (v == "*" or is_address(v)) for v in values)

    if not isinstance(aliases, dict) or not all(is_address(str(k)) and customers_ok(v) for k, v in aliases.items()):
        problems.append("customerAliases must map each test address to a sample customer, a list of them, or \"*\" "
                        'for all of them, such as {"you@example.org": ["ana@example.com", "carla@example.com"]}.')
        aliases = {}
    # The engine never answers these two addresses (NEVER_ANSWER in inbound.py), so a test from either gets nothing.
    for test_address in (str(k).lower() for k in aliases):
        if test_address in (support, call_centre):
            problems.append(f"customerAliases {test_address!r} is the {'support' if test_address == support else 'call-centre'} "
                            "address, which the engine never answers. Use an address you send test emails from.")

    instance = str(get("connectInstanceArn") or "").strip()
    role = str(get("connectRoleArn") or "").strip()
    flow = str(get("connectFlowId") or "").strip()
    found = CONNECT_INSTANCE.match(instance) if instance else None
    if flow and not instance:
        problems.append("connectFlowId needs connectInstanceArn: the flow is in that instance.")
    elif flow and not FLOW_ID.match(flow):
        problems.append(f"connectFlowId {flow!r} is not valid: the flow's ID, the last part of its ARN, such as "
                        "11111111-2222-3333-4444-555555555555. scripts/setup_connect.py prints it.")
    if instance and not found:
        problems.append(f"connectInstanceArn {instance!r} is not valid: the instance's ARN, such as "
                        "arn:aws:connect:us-east-1:111122223333:instance/11111111-2222-3333-4444-555555555555.")
    if role and not instance:
        problems.append("connectRoleArn needs connectInstanceArn: the role is for starting contacts on that instance.")
    elif role and not ROLE.match(role):
        problems.append(f"connectRoleArn {role!r} is not valid: an IAM role ARN in the Amazon Connect instance's account.")
    elif found and account:
        if found.group(2) != account and not role:
            problems.append(f"connectRoleArn is missing: the Amazon Connect instance is in account {found.group(2)}, not "
                            f"{account}, so the runtime needs a role there. scripts/setup_connect.py creates it.")
        elif role and ROLE.match(role).group(1) != found.group(2):
            problems.append(f"connectRoleArn {role!r} must be in the Amazon Connect instance's account, {found.group(2)}.")
        elif role and found.group(2) == account:
            problems.append("connectRoleArn is only for an instance in another account. Remove it: the runtime's own "
                            "role is allowed to start contacts on an instance in this account.")

    if alerts and instance and alerts == call_centre:
        problems.append("alertAddress must be a mailbox a person reads, not the Amazon Connect address: each alert "
                        "would become an email contact, and the subscription can't be confirmed from one.")

    if problems:
        return None, problems
    return Settings(stack_name=stack_name, account=account, region=region, support_address=support,
                    call_centre_address=call_centre, ses_identity=identity, company_name=company,
                    small_model_id=small, large_model_id=large, small_model_thinking=thinking,
                    require_dmarc=_flag(get("requireDmarc"), True),
                    customer_aliases={str(k).lower(): ([v.lower()] if isinstance(v, str) else [c.lower() for c in v])
                                      for k, v in aliases.items()},
                    alert_address=alerts,
                    connect_instance_arn=instance, connect_role_arn=role, connect_flow_id=flow), []
