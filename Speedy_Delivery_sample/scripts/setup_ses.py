#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Connect Amazon SES to the deployed Speedy Delivery engine, and take the connection down again.

Usage, from the Speedy_Delivery_sample folder, after npx cdk deploy:
    python scripts/setup_ses.py --dry-run [--hosted-zone-id Z0123456789ABCDEFGHIJ]
    python scripts/setup_ses.py [--hosted-zone-id Z0123456789ABCDEFGHIJ]
    python scripts/setup_ses.py --update-rules     # bring an existing setup up to this script's rules,
                                                   # roles, alarms and policies
    python scripts/setup_ses.py --teardown

--admin-role-arn ARN, which can be given more than once, names the roles besides the Reply
action's that may invoke the runtime: whoever runs the test scripts and the console against it.
Default: the role running this script.

The support address, the company name and the runtime come from the stack's outputs. Customers
write to the support address, so its domain is the receiving subdomain, and answers come from it.

What it creates, in this order. Each name starts with --name (default support):
    1. Rule set NAME-rules, empty.
    2. IAM role NAME-reply-action: SES may use it for this rule set only, to invoke the runtime and
       to send the answer from the support address with the configuration set. IAM role NAME-alert-action:
       SES may use it for this rule set only, to publish to the stack's alert topic.
    3. Configuration set NAME-threading: message threading to the rule set, and archiving to the
       stack's archive. It stops here unless threading reads back as ENABLED. Then its event
       destination bounces-and-complaints, which publishes the answers' bounces and complaints to
       the alert topic.
    4. A resource-based policy on the runtime: only the Reply action's role and the administrators
       may invoke it. Then the rules, in order:
         large-email-to-the-team  over 4 MB: Publish to SNS action, the email's headers to the alert topic
         answer-the-email         4 MB or less, to the MAIL FROM domain or the receiving subdomain:
                                  Reply action, with the AgentCore runtime as its engine
         archive-every-email      Archive action, to the stack's archive
       Then five CloudWatch alarms that publish to the alert topic: NAME-reply-skipped-unauthenticated,
       for an email SES didn't pass to the engine because its sender isn't authenticated;
       NAME-reply-failed, for an email the Reply action failed on; NAME-handover-failed, for an
       email that needs a person, which the runtime couldn't hand over; NAME-email-not-handled, for
       an email the runtime couldn't read or look up; and NAME-answer-limit, for the emails past the
       account's daily answer limit. The last three count lines in the runtime's log, each through a
       metric filter of the same name.
    5. Traffic policy NAME-inbound, which accepts email for the receiving subdomain only, and
       ingress point NAME-ingress. The ingress point has a monthly fee while it exists.
    6. An MX record for the receiving subdomain, in Route 53 with --hosted-zone-id, or printed for
       you to add. Route 53 CREATE, never UPSERT, so it never replaces a record.

The runtime hands emails to the call centre itself, so the rule set has no rule for a person. The
alert topic tells the team about the emails nobody answers: those too large for the Reply action,
and those the alarms count. Each of them is in the archive.

The runtime creates its log group the first time it runs, so run source/test/test_complaints.py
before this script: the metric filter needs the group.

Every resource is recorded in deployment/.setup-state.json, which git ignores, as it is created, so
--teardown removes exactly those, after a failed run too.

Message threading and the Reply action need boto3 1.44.22 or later, the release
source/requirements.txt pins. The script stops before it creates anything with an earlier one.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys
import time
import uuid

ROOT = pathlib.Path(__file__).resolve().parent.parent
STATE_FILE = ROOT / "deployment" / ".setup-state.json"
CONTEXT_FILE = ROOT / "deployment" / "cdk.context.json"
DEFAULT_STACK = "SpeedyDelivery"

# Rule names, in the order the rule set runs them.
LARGE_RULE = "large-email-to-the-team"
REPLY_RULE = "answer-the-email"
ARCHIVE_RULE = "archive-every-email"

# The Reply action fails for an email whose event is over 4.5 MB (Amazon SES Developer Guide, How
# Autonomous Replies works, read 2026-12-10). The event holds the raw email as JSON text and its
# headers a second time, so the rule set sends larger emails to the team instead. A phone photo or
# two can pass 4 MB.
LARGE_EMAIL_BYTES = 4_000_000
# How long the Reply action retries an engine that timed out, was throttled or had a retriable
# error, and a send SES throttled. The default is 36 hours (Amazon SES Developer Guide, Rule
# actions, read 2026-12-10). An order-status answer that late is no help, and the reply-failed alarm
# tells the team about what still fails.
RETRY_MINUTES = 60
MAIL_MANAGER_METRICS = "AWS/SES/MailManager"

# The Reply-To local part prefix: up to 16 letters, digits, _ or -, starting and ending with a letter
# or digit (Amazon SES Developer Guide, Using message threading for automatic replies, read 2026-12-10).
REPLY_PREFIX = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9_-]{0,14}[A-Za-z0-9])?")
# --name, from which every resource name is made.
NAME = re.compile(r"[a-z0-9](?:[a-z0-9-]{1,30}[a-z0-9])")
# Domains and IAM ARNs are checked a part at a time, so that no pattern repeats a group holding a
# quantifier, which Semgrep's regex_dos rule flags.
LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
TOP_LEVEL_DOMAIN = re.compile(r"[a-z]{2,63}")
ADDRESS = re.compile(r"[^@\s<>\"]+@([^@\s<>\"]+)")
NEEDED_OUTPUTS = ("RuntimeArn", "ArchiveId", "ArchiveArn", "SupportAddress", "SesIdentity", "CompanyName",
                  "AlertTopicArn", "AlertKeyArn")
EVENT_DESTINATION = "bounces-and-complaints"
# The runtime writes each log line twice: as text, "ERROR Could not hand <message ID> to a person:
# ...", and inside an OpenTelemetry record (seen 2026-12-09). Each pattern matches only the text, so
# each line counts once (TestMetricFilter: HANDOVER_FAILED 2026-12-09, the other two 2026-12-10).
HANDOVER_FAILED = "%^ERROR Could not hand .+ to a person%"
HANDOVER_METRIC = "HandoverFailed"
NOT_HANDLED = "%^ERROR Could not handle the event%"
NOT_HANDLED_METRIC = "EmailNotHandled"
ANSWER_LIMIT = "%^WARNING Daily answer limit: %"
ANSWER_LIMIT_METRIC = "AnswerLimitReached"
# The alarms on lines in the runtime's log: the name's key in names(), the pattern and the metric.
LOG_ALARMS = (("handoverAlarm", HANDOVER_FAILED, HANDOVER_METRIC), ("notHandledAlarm", NOT_HANDLED, NOT_HANDLED_METRIC),
              ("answerLimitAlarm", ANSWER_LIMIT, ANSWER_LIMIT_METRIC))
# In an unquoted display name, RFC 5322 doesn't allow these, and a comma can split one From address
# into two, which SES refuses.
NOT_IN_A_NAME = '"\\\r\n<>,;:@()[]'
# IAM limits: a path of up to 512 characters, then a role or user name of up to 64 from [\w+=,.@-].
IAM_PRINCIPAL = re.compile(r"arn:aws[a-z-]*:iam::(\d{12}):(role|user)/([!-~]{1,576})")
IAM_NAME = re.compile(r"[\w+=,.@-]{1,64}")
# Every way to invoke a runtime that the AgentCore developer guide lists (Resource-based policies
# for Amazon Bedrock AgentCore, read 2026-12-08).
INVOKE_ACTIONS = [f"bedrock-agentcore:{action}" for action in (
    "InvokeAgentRuntime", "InvokeAgentRuntimeForUser", "InvokeAgentRuntimeCommand", "InvokeAgentRuntimeCommandShell",
    "InvokeAgentRuntimeWithWebSocketStream", "InvokeAgentRuntimeWithWebSocketStreamForUser")]


class SetupError(RuntimeError):
    """Setup stopped. The message says why and what to do."""


# -- What gets created -----------------------------------------------------------------------

def names(prefix: str) -> dict[str, str]:
    return {"ruleSet": f"{prefix}-rules", "replyRole": f"{prefix}-reply-action", "alertRole": f"{prefix}-alert-action",
            "configurationSet": f"{prefix}-threading", "trafficPolicy": f"{prefix}-inbound",
            "ingressPoint": f"{prefix}-ingress", "unauthenticatedAlarm": f"{prefix}-reply-skipped-unauthenticated",
            "failedAlarm": f"{prefix}-reply-failed", "handoverAlarm": f"{prefix}-handover-failed",
            "notHandledAlarm": f"{prefix}-email-not-handled", "answerLimitAlarm": f"{prefix}-answer-limit"}


def trust_policy(account: str, rule_set_arn: str) -> dict:
    """SES may take the role only for this account's rule set."""
    return {"Version": "2012-10-17", "Statement": [{
        "Effect": "Allow",
        "Principal": {"Service": "ses.amazonaws.com"},
        "Action": "sts:AssumeRole",
        "Condition": {"StringEquals": {"aws:SourceAccount": account},
                      "ArnLike": {"aws:SourceArn": rule_set_arn}},
    }]}


def identity_arns(region: str, account: str, identity: str, support_address: str) -> list[str]:
    """The identity, and the support address and its domain, in case either is verified too: SES
    may check a send against the most specific verified identity. The stack grants the handover
    email the same three."""
    wanted = dict.fromkeys([identity, domain_of(support_address), support_address.lower()])
    return [f"arn:aws:ses:{region}:{account}:identity/{name}" for name in wanted if name]


def reply_policy(runtime_arn: str, identities: list[str], configuration_set_arn: str, from_address: str) -> dict:
    return {"Version": "2012-10-17", "Statement": [
        {"Sid": "InvokeTheEngine", "Effect": "Allow", "Action": "bedrock-agentcore:InvokeAgentRuntime",
         # AgentCore authorizes the call against the runtime and the endpoint invoked, and the
         # caller's own policy must allow both (Resource-based policies for Amazon Bedrock
         # AgentCore, read 2026-12-08).
         "Resource": [runtime_arn, f"{runtime_arn}/runtime-endpoint/DEFAULT"]},
        # The Reply action sends with ses:SendRawEmail (Amazon SES Developer Guide, Rule actions, read
        # 2026-12-10). The setup wizard's role allows ses:SendEmail as well (How Autonomous Replies
        # works, read 2026-12-10).
        # The bare address of the Reply action's FromEmailAddress: an answer from it was sent, and
        # one from another address under the same domain failed (seen by email, 2026-12-10).
        {"Sid": "SendTheAnswer", "Effect": "Allow", "Action": ["ses:SendEmail", "ses:SendRawEmail"],
         "Resource": [*identities, configuration_set_arn],
         "Condition": {"StringEquals": {"ses:FromAddress": from_address}}},
    ]}


def runtime_policy(runtime_arn: str, principals: list[str]) -> dict:
    """Only these roles may invoke the runtime. The engine trusts the sender's DMARC verdict in the
    event it is given, so anyone else who could invoke it could have it answer, credit or hand over
    as any customer. The Deny overrides an identity policy anywhere in the account. A role's session
    is matched by the role's ARN, with its path."""
    return {"Version": "2012-10-17", "Statement": [
        {"Sid": "TheReplyActionAndAdministrators", "Effect": "Allow", "Principal": {"AWS": principals},
         "Action": "bedrock-agentcore:InvokeAgentRuntime", "Resource": runtime_arn},
        {"Sid": "NoOneElse", "Effect": "Deny", "Principal": "*", "Action": INVOKE_ACTIONS, "Resource": runtime_arn,
         "Condition": {"ArnNotLike": {"aws:PrincipalArn": principals}}},
    ]}


def event_destination(topic_arn: str) -> dict:
    """The answers' bounces and complaints, to the team. The Reply action takes no feedback address."""
    return {"Enabled": True, "MatchingEventTypes": ["BOUNCE", "COMPLAINT"], "SnsDestination": {"TopicArn": topic_arn}}


def alert_policy(topic_arn: str, key_arn: str) -> dict:
    """Publish to the alert topic, which is encrypted with the stack's key."""
    return {"Version": "2012-10-17", "Statement": [
        {"Sid": "PublishToTheTeam", "Effect": "Allow", "Action": "sns:Publish", "Resource": topic_arn},
        {"Sid": "UseTheTopicsKey", "Effect": "Allow", "Action": ["kms:GenerateDataKey*", "kms:Decrypt"], "Resource": key_arn},
    ]}


def message_size(operator: str) -> dict:
    return {"NumberExpression": {"Evaluate": {"Attribute": "MESSAGE_SIZE"}, "Operator": operator,
                                 "Value": LARGE_EMAIL_BYTES}}


def recipients(domains: list[str]) -> dict:
    """A recipient at one of these domains. RECIPIENT checks each envelope recipient (Amazon SES
    Developer Guide, Rule conditions, read 2026-12-10)."""
    return {"StringExpression": {"Evaluate": {"Attribute": "RECIPIENT"}, "Operator": "ENDS_WITH",
                                 "Values": [f"@{domain}" for domain in dict.fromkeys(domains)]}}


def rules(*, reply_role: str, alert_role: str, topic_arn: str, runtime_arn: str, from_header: str,
          configuration_set: str, archive_id: str, answered_domains: list[str]) -> list[dict]:
    """The rule set's rules. Every rule whose conditions match runs, in order. The Reply rule answers
    the threading addresses, on the MAIL FROM domain, and the receiving subdomain only, so mail that
    reaches the rule set any other way isn't answered."""
    return [
        {"Name": LARGE_RULE, "Conditions": [message_size("GREATER_THAN")], "Actions": [{"PublishToSns": {
            "ActionFailurePolicy": "CONTINUE",
            "RoleArn": alert_role,
            "TopicArn": topic_arn,
            # The headers only: who wrote, when, and the subject, for finding the email in the archive.
            "PayloadType": "HEADERS",
        }}]},
        {"Name": REPLY_RULE, "Conditions": [message_size("LESS_THAN_OR_EQUAL"), recipients(answered_domains)],
         "Actions": [{"Reply": {
            # CONTINUE: an email the engine could not answer is still archived.
            "ActionFailurePolicy": "CONTINUE",
            "RoleArn": reply_role,
            "Engine": {"AgentCoreRuntime": {"AgentRuntimeArn": runtime_arn, "RuntimeQualifier": "DEFAULT"}},
            "FromEmailAddress": from_header,
            "ConfigurationSetName": configuration_set,
            "RetryTimeMinutes": RETRY_MINUTES,
        }}]},
        {"Name": ARCHIVE_RULE, "Actions": [{"Archive": {"ActionFailurePolicy": "CONTINUE", "TargetArchive": archive_id}}]},
    ]


def runtime_log_group(runtime_arn: str) -> str:
    """The log group of the runtime's DEFAULT endpoint, which the runtime creates (seen 2026-12-09)."""
    return f"/aws/bedrock-agentcore/runtimes/{runtime_arn.rsplit('/', 1)[-1]}-DEFAULT"


def metric_filters(taken: dict, *, runtime_arn: str, namespace: str) -> list[dict]:
    """The metric filters that count lines in the runtime's log, as PutMetricFilter requests."""
    return [{"logGroupName": runtime_log_group(runtime_arn), "filterName": taken[key], "filterPattern": pattern,
             "metricTransformations": [{"metricName": metric, "metricNamespace": namespace, "metricValue": "1"}]}
            for key, pattern, metric in LOG_ALARMS]


def alarms(taken: dict, *, rule_set_id: str, topic_arn: str, support_address: str, archive_id: str, runtime_arn: str,
           namespace: str) -> list[dict]:
    """The two alarms on the Reply action's outcome and the three on lines in the runtime's log, as
    PutMetricAlarm requests.

    The Reply action's metrics and their RuleSetId and Reason dimensions are from the Amazon SES
    Developer Guide (Monitor and troubleshoot rule sets, read 2026-12-10). An alarm says that it
    happened, not which email: the archive has each one.
    """
    def find(minutes: int) -> str:
        # A customer's reply in a thread is addressed to the threading Reply-To on the MAIL FROM
        # domain, not to the support address.
        return (f"Search Mail Manager archive {archive_id} for the emails received in the {minutes} minutes before "
                f"this alarm: new emails to {support_address}, and replies to an answer. Answer each one yourself.")
    common = {"Namespace": MAIL_MANAGER_METRICS, "Statistic": "Sum", "Period": 300, "EvaluationPeriods": 1,
              "Threshold": 1, "ComparisonOperator": "GreaterThanOrEqualToThreshold", "TreatMissingData": "notBreaching",
              "AlarmActions": [topic_arn]}
    return [
        {**common, "AlarmName": taken["unauthenticatedAlarm"], "MetricName": "ReplySkipped",
         "Dimensions": [{"Name": "RuleSetId", "Value": rule_set_id}, {"Name": "Reason", "Value": "UnauthenticatedSender"}],
         "AlarmDescription": "An email got no answer: SES didn't pass it to the engine, because its From or Reply-To "
                             f"address wasn't authenticated by SPF or DKIM. It may be forged, or genuine. {find(5)}"},
        # A failure that may pass is retried for RETRY_MINUTES before it counts (Amazon SES Developer
        # Guide, Rule actions, read 2026-12-10), so the email can be that much older than the alarm.
        {**common, "AlarmName": taken["failedAlarm"], "MetricName": "ReplyFailed",
         "Dimensions": [{"Name": "RuleSetId", "Value": rule_set_id}],
         "AlarmDescription": "The Reply action failed on an email, after any retries, so the customer got no answer. "
                             "In CloudWatch, the ReplyFailed metric's Reason dimension says which kind of failure: "
                             f"SESRejected, EngineFailure or InvalidPayload. {find(RETRY_MINUTES + 10)}"},
        {**common, "Namespace": namespace, "AlarmName": taken["handoverAlarm"], "MetricName": HANDOVER_METRIC,
         "Dimensions": [],
         "AlarmDescription": "An email that needs a person reached no one: the runtime couldn't start the Amazon "
                             "Connect contact or send the handover email. If the customer was sent an acknowledgement "
                             "or an apology, it says a person will reply. Search the runtime's log group "
                             f"{runtime_log_group(runtime_arn)} for \"Could not hand\" to find the message ID and the "
                             f"error code. Then find the email in Mail Manager archive {archive_id} and answer it "
                             "yourself."},
        {**common, "Namespace": namespace, "AlarmName": taken["notHandledAlarm"], "MetricName": NOT_HANDLED_METRIC,
         "Dimensions": [],
         "AlarmDescription": "The runtime couldn't read an email, or look up its conversation, so the customer got no "
                             "answer and SES won't retry it. Search the runtime's log group "
                             f"{runtime_log_group(runtime_arn)} for \"Could not handle the event\" to find the error "
                             f"code. {find(5)}"},
        {**common, "Namespace": namespace, "AlarmName": taken["answerLimitAlarm"], "MetricName": ANSWER_LIMIT_METRIC,
         "Dimensions": [],
         "AlarmDescription": "The AI has worked on as many emails today as the account's daily limit allows "
                             "(ANSWERS_PER_ACCOUNT_PER_DAY in source/agent-code/limits.py), so each email after that "
                             "gets no answer until 00:00 UTC. A sudden rise can mean someone is sending emails to run "
                             "up the cost. Search the runtime's log group "
                             f"{runtime_log_group(runtime_arn)} for \"Daily answer limit\" to find the message IDs. "
                             f"Then find the emails in Mail Manager archive {archive_id} and answer them yourself."},
    ]


def configuration_set_request(name: str, rule_set_arn: str, reply_prefix: str, display_name: str,
                              archive_arn: str) -> dict:
    return {
        "ConfigurationSetName": name,
        "TrackingOptions": {"MessageThreading": {
            "Status": "ENABLED", "ReplyRuleSetArn": rule_set_arn,
            "ReplyToLocalPartPrefix": reply_prefix, "ReplyToDisplayName": display_name,
        }},
        "ArchivingOptions": {"ArchiveArn": archive_arn},
    }


def traffic_policy_statements(receiving_domain: str) -> list[dict]:
    """Accept email for the receiving subdomain's addresses. The default action denies the rest."""
    return [{"Action": "ALLOW", "Conditions": [{"StringExpression": {
        "Evaluate": {"Attribute": "RECIPIENT"}, "Operator": "ENDS_WITH", "Values": [f"@{receiving_domain}"]}}]}]


def is_domain(text: str) -> bool:
    *labels, top = text.split(".")
    return (4 <= len(text) <= 253 and bool(labels) and all(LABEL.fullmatch(label) for label in labels)
            and bool(TOP_LEVEL_DOMAIN.fullmatch(top)))


def domain_of(address: str) -> str:
    match = ADDRESS.fullmatch(address or "")
    return match.group(1).lower().rstrip(".") if match else ""


def check_settings(args, *, support_address: str, identity: str, mail_from_domain: str) -> list[str]:
    """What is wrong with the settings, before anything is created."""
    problems = []
    if not NAME.fullmatch(args.name):
        problems.append("--name must be 3 to 32 lowercase letters, digits and hyphens.")
    if not REPLY_PREFIX.fullmatch(args.reply_prefix):
        problems.append("--reply-prefix must be 1 to 16 letters, digits, _ or -, starting and ending with a letter or digit.")
    for label, value in (("--from-name", args.from_name), ("--reply-name", args.reply_name)):
        if not 1 <= len(value or "") <= 64 or any(character in value for character in NOT_IN_A_NAME):
            problems.append(f"{label} must be 1 to 64 characters, without quotes, backslashes, line breaks or any of "
                            ", ; : @ ( ) [ ] < >.")
    domain = domain_of(support_address)
    if not is_domain(domain):
        problems.append(f"The stack's support address {support_address!r} has no valid domain.")
    elif domain == identity:
        problems.append(f"The support address must be on a subdomain of {identity}: the ingress point's MX record "
                        f"would take all of {identity}'s email.")
    elif mail_from_domain and domain == mail_from_domain:
        problems.append(f"The support address's domain must not be the MAIL FROM domain {mail_from_domain}: replies and "
                        "bounces arrive there through SES, and an MX record for the ingress point would take them.")
    elif domain != identity and not domain.endswith(f".{identity}"):
        problems.append(f"The support address {support_address} isn't on the identity {identity}.")
    return problems


# -- Talking to AWS ------------------------------------------------------------------------

def check_sdk(clients: dict) -> None:
    """Stops before anything is created if the installed botocore predates message threading or
    the Reply action. botocore would refuse the configuration set after the rule set and roles exist."""
    threading = "MessageThreading" in clients["sesv2"].meta.service_model.shape_for("TrackingOptions").members
    reply = "Reply" in clients["mailmanager"].meta.service_model.shape_for("RuleAction").members
    if not (threading and reply):
        import botocore

        raise SetupError(f"botocore {botocore.__version__} doesn't know message threading or the Reply action. "
                         "Install the boto3 release this sample pins: pip install -r source/requirements.txt")


def load_state() -> dict:
    return json.loads(STATE_FILE.read_text(encoding="utf-8")) if STATE_FILE.exists() else {}


class State:
    """What this script created, written after every step so --teardown can undo a partial run."""

    def __init__(self, data: dict):
        self.data = data

    def set(self, key: str, value) -> None:
        self.data[key] = value
        STATE_FILE.write_text(json.dumps(self.data, indent=2) + "\n", encoding="utf-8")

    def get(self, key: str, default=None):
        return self.data.get(key, default)

    def remove(self, key: str) -> None:
        if self.data.pop(key, None) is not None:
            STATE_FILE.write_text(json.dumps(self.data, indent=2) + "\n", encoding="utf-8")


def stack_outputs(cloudformation, stack_name: str) -> dict[str, str]:
    stack = cloudformation.describe_stacks(StackName=stack_name)["Stacks"][0]
    return {output["OutputKey"]: output["OutputValue"] for output in stack.get("Outputs", [])}


def error_code(error) -> str:
    return getattr(error, "response", {}).get("Error", {}).get("Code", "")


def list_all(call, key: str) -> list[dict]:
    """Every item of a Mail Manager list operation, page by page."""
    items, token = [], None
    while True:
        page = call(**({"NextToken": token} if token else {}))
        items += page.get(key, [])
        token = page.get("NextToken")
        if not token:
            return items


def existing_records(route53, zone_id: str, domain: str) -> list[dict]:
    page = route53.list_resource_record_sets(HostedZoneId=zone_id, StartRecordName=domain, MaxItems="10")
    return [record for record in page["ResourceRecordSets"] if record["Name"].rstrip(".").lower() == domain]


def administrators(clients, account: str, given: list[str] | None) -> list[str]:
    """The administrator roles' exact ARNs: those given, checked against IAM, or the caller's role."""
    if not given:
        caller = clients["sts"].get_caller_identity()["Arn"]
        if ":assumed-role/" in caller:
            return [clients["iam"].get_role(RoleName=caller.split("/")[1])["Role"]["Arn"]]
        if re.fullmatch(r"arn:aws[a-z-]*:iam::\d{12}:user/.+", caller):
            return [caller]
        raise SetupError(f"{caller} is neither a role nor an IAM user. Name the administrators with --admin-role-arn.")
    found = []
    for arn in given:
        match = IAM_PRINCIPAL.fullmatch(arn)
        name = match.group(3).rsplit("/", 1)[-1] if match else ""
        if not match or match.group(1) != account or not IAM_NAME.fullmatch(name):
            raise SetupError(f"--admin-role-arn {arn} isn't the ARN of a role or user in account {account}.")
        get = clients["iam"].get_role if match.group(2) == "role" else clients["iam"].get_user
        actual = get(**{"RoleName" if match.group(2) == "role" else "UserName": name})
        actual = actual["Role" if match.group(2) == "role" else "User"]["Arn"]
        if actual != arn:
            # A session is matched by the role's ARN with its path, so a near miss would lock it out.
            raise SetupError(f"--admin-role-arn {arn} is {actual} in IAM. Give the ARN exactly, with its path.")
        found.append(arn)
    return found


def runtime_has_policy(agentcore, runtime_arn: str) -> bool:
    from botocore.exceptions import ClientError

    try:
        return bool(agentcore.get_resource_policy(resourceArn=runtime_arn).get("policy"))
    except ClientError as error:
        if error_code(error) == "ResourceNotFoundException":
            return False
        raise


def put_runtime_policy(agentcore, state: State, runtime_arn: str, principals: list[str]) -> None:
    from botocore.exceptions import ClientError

    for attempt in range(4):
        try:
            agentcore.put_resource_policy(resourceArn=runtime_arn, policy=json.dumps(runtime_policy(runtime_arn, principals)))
            break
        except ClientError as error:
            # A role that was just created can be refused as a principal until IAM has propagated it.
            if attempt == 3 or error_code(error) != "ValidationException":
                raise
            time.sleep(15)
    state.set("runtimePolicy", {"runtimeArn": runtime_arn, "principals": principals})
    print(f"   Runtime policy: only {', '.join(principals)} may invoke the runtime")


def put_event_destination(ses, state: State, configuration_set: str, topic_arn: str) -> None:
    """Creates the event destination, or brings it up to date."""
    found = ses.get_configuration_set_event_destinations(ConfigurationSetName=configuration_set)
    exists = any(d.get("Name") == EVENT_DESTINATION for d in found.get("EventDestinations", []))
    call = ses.update_configuration_set_event_destination if exists else ses.create_configuration_set_event_destination
    call(ConfigurationSetName=configuration_set, EventDestinationName=EVENT_DESTINATION,
         EventDestination=event_destination(topic_arn))
    state.set("eventDestination", EVENT_DESTINATION)
    print(f"   Event destination {EVENT_DESTINATION}: bounces and complaints to the alert topic")


# -- Setup -----------------------------------------------------------------------------------

def preflight(args, clients, region: str) -> dict:
    """Reads the account, the stack, the sending identity and the names, and stops on anything that
    would make setup fail halfway. Creates nothing."""
    from botocore.exceptions import ClientError

    account = clients["sts"].get_caller_identity()["Account"]
    try:
        outputs = stack_outputs(clients["cloudformation"], args.stack_name)
    except ClientError as error:
        raise SetupError(f"Stack {args.stack_name} was not found in {region}. Run npx cdk deploy first.") from error
    missing = [key for key in NEEDED_OUTPUTS if key not in outputs]
    if missing:
        raise SetupError(f"Stack {args.stack_name} has no {', '.join(missing)} output. Deploy this version of the stack.")
    args.from_name = args.from_name or outputs["CompanyName"]
    args.reply_name = args.reply_name or outputs["CompanyName"]

    sending = clients["sesv2"].get_account()
    notes = []
    if not sending.get("SendingEnabled"):
        raise SetupError("Sending is paused for this SES account in this Region.")
    if not sending.get("ProductionAccessEnabled"):
        quota = sending.get("SendQuota", {})
        notes.append(f"SES is in the sandbox in this Region: answers and handover emails reach verified addresses "
                     f"only, up to {quota.get('Max24HourSend', 0):g} a day.")

    identity = outputs["SesIdentity"].lower()
    try:
        found = clients["sesv2"].get_email_identity(EmailIdentity=identity)
    except ClientError as error:
        if error_code(error) == "NotFoundException":
            raise SetupError(f"{identity} is not an SES identity in {region}.") from None
        raise
    if not found.get("VerifiedForSendingStatus"):
        raise SetupError(f"{identity} isn't verified for sending in {region}.")
    if (found.get("DkimAttributes") or {}).get("Status") != "SUCCESS":
        raise SetupError(f"{identity}'s DKIM status is {(found.get('DkimAttributes') or {}).get('Status')}, not SUCCESS.")
    custom = custom_mail_from(found)
    mail_from_domain = custom or f"{region}.amazonses.com"
    if not custom:
        notes.append(f"{identity} has no custom MAIL FROM domain, so Reply-To addresses are on {mail_from_domain}.")

    support = outputs["SupportAddress"].lower()
    problems = check_settings(args, support_address=support, identity=identity, mail_from_domain=custom)
    taken = names(args.name)
    try:
        clients["sesv2"].get_configuration_set(ConfigurationSetName=taken["configurationSet"])
        problems.append(f"Configuration set {taken['configurationSet']} already exists.")
    except ClientError as error:
        if error_code(error) != "NotFoundException":
            raise
    if any(r.get("RuleSetName") == taken["ruleSet"] for r in list_all(clients["mailmanager"].list_rule_sets, "RuleSets")):
        problems.append(f"Rule set {taken['ruleSet']} already exists.")
    for role in (taken["replyRole"], taken["alertRole"]):
        try:
            clients["iam"].get_role(RoleName=role)
            problems.append(f"IAM role {role} already exists.")
        except ClientError as error:
            if error_code(error) != "NoSuchEntity":
                raise
    filter_names = [taken[key] for key, _pattern, _metric in LOG_ALARMS]
    alarm_names = [taken["unauthenticatedAlarm"], taken["failedAlarm"], *filter_names]
    for alarm in clients["cloudwatch"].describe_alarms(AlarmNames=alarm_names).get("MetricAlarms", []):
        problems.append(f"CloudWatch alarm {alarm['AlarmName']} already exists.")
    try:
        check_log_group(clients["logs"], outputs["RuntimeArn"], args.stack_name)
        group = runtime_log_group(outputs["RuntimeArn"])
        found_filters = clients["logs"].describe_metric_filters(logGroupName=group, filterNamePrefix=f"{args.name}-")
        for name in sorted({f.get("filterName") for f in found_filters.get("metricFilters", [])} & set(filter_names)):
            problems.append(f"Metric filter {name} already exists on {group}.")
    except SetupError as error:
        problems.append(str(error))
    if outputs.get("ConnectInstanceArn", "none") in ("", "none"):
        problems += threaded_default_sets(clients["sesv2"], [identity, domain_of(support), support])
    policies = list_all(clients["mailmanager"].list_traffic_policies, "TrafficPolicies")
    if any(p.get("TrafficPolicyName") == taken["trafficPolicy"] for p in policies):
        problems.append(f"Traffic policy {taken['trafficPolicy']} already exists.")
    points = list_all(clients["mailmanager"].list_ingress_points, "IngressPoints")
    if any(p.get("IngressPointName") == taken["ingressPoint"] for p in points):
        problems.append(f"Ingress point {taken['ingressPoint']} already exists.")
    domain = domain_of(support)
    if args.hosted_zone_id and not problems:
        zone = clients["route53"].get_hosted_zone(Id=args.hosted_zone_id)["HostedZone"]["Name"].rstrip(".").lower()
        if domain != zone and not domain.endswith(f".{zone}"):
            problems.append(f"Hosted zone {args.hosted_zone_id} is for {zone}, not {domain}.")
        elif existing_records(clients["route53"], args.hosted_zone_id, domain):
            problems.append(f"{domain} already has DNS records. Choose a support address on a subdomain with none, so "
                            "no email is taken from elsewhere.")
    if runtime_has_policy(clients["bedrock-agentcore-control"], outputs["RuntimeArn"]):
        problems.append(f"Runtime {outputs['RuntimeArn']} already has a resource-based policy, which setup would "
                        "replace. Remove it first.")
    admins = administrators(clients, account, args.admin_role_arn)
    centre = outputs.get("CallCentreAddress", "")
    if centre and not sending.get("ProductionAccessEnabled") and not _verified(clients["sesv2"], centre):
        notes.append(f"The call-centre address {centre} isn't verified, so handover emails can't reach it in the sandbox.")
    if problems:
        raise SetupError("Nothing was created:\n  - " + "\n  - ".join(problems))
    return {"account": account, "outputs": outputs, "identity": identity, "mailFromDomain": mail_from_domain,
            "receivingDomain": domain, "administrators": admins, "notes": notes}


def custom_mail_from(found_identity: dict) -> str:
    """The identity's custom MAIL FROM domain, or "" when it has none that SES uses."""
    attributes = found_identity.get("MailFromAttributes") or {}
    return attributes.get("MailFromDomain", "").lower() if attributes.get("MailFromDomainStatus") == "SUCCESS" else ""


def threaded_default_sets(ses, identities: list[str]) -> list[str]:
    """A problem for each of these identities, if verified, whose default configuration set has
    message threading. The handover email names no configuration set, so the identity's default
    applies, and threading would replace its Reply-To, the customer's address, with a threading
    address: the call centre's reply would reach a rule set instead of the customer."""
    from botocore.exceptions import ClientError

    problems = []
    for identity in dict.fromkeys(identities):
        try:
            default = ses.get_email_identity(EmailIdentity=identity).get("ConfigurationSetName")
        except ClientError as error:
            if error_code(error) != "NotFoundException":
                raise
            continue
        if not default:
            continue
        threading = ses.get_configuration_set(ConfigurationSetName=default).get("TrackingOptions", {}) \
            .get("MessageThreading", {})
        if threading.get("Status") == "ENABLED":
            problems.append(f"{identity}'s default configuration set {default} has message threading, which would "
                            "replace the handover email's Reply-To, the customer's address. Remove the default "
                            f"configuration set from {identity}, or turn message threading off in {default}.")
    return problems


def _verified(ses, address: str) -> bool:
    from botocore.exceptions import ClientError

    for identity in (address.lower(), domain_of(address)):
        try:
            if ses.get_email_identity(EmailIdentity=identity).get("VerifiedForSendingStatus"):
                return True
        except ClientError as error:
            if error_code(error) != "NotFoundException":
                raise
    return False


def wait_for_roles(iam, *role_names: str) -> None:
    for role_name in role_names:
        iam.get_waiter("role_exists").wait(RoleName=role_name)
    # A new role takes a few seconds before another service can assume it.
    time.sleep(15)


def create_alert_role(iam, state: State, role_name: str, *, account: str, rule_set_arn: str, outputs: dict) -> str:
    """The role the large-email rule's Publish to SNS action uses."""
    arn = iam.create_role(RoleName=role_name, AssumeRolePolicyDocument=json.dumps(trust_policy(account, rule_set_arn)),
                          Description="SES Publish to SNS action: send the headers of large emails to the team.")["Role"]["Arn"]
    state.set("alertRole", role_name)
    put_alert_policy(iam, role_name, outputs)
    return arn


def put_alert_policy(iam, role_name: str, outputs: dict) -> None:
    iam.put_role_policy(RoleName=role_name, PolicyName="alert-action",
                        PolicyDocument=json.dumps(alert_policy(outputs["AlertTopicArn"], outputs["AlertKeyArn"])))


def check_log_group(logs, runtime_arn: str, stack_name: str) -> None:
    """Stops unless the runtime's log group exists: the metric filters need it."""
    group = runtime_log_group(runtime_arn)
    if not any(g.get("logGroupName") == group
               for g in logs.describe_log_groups(logGroupNamePrefix=group).get("logGroups", [])):
        raise SetupError(f"The runtime's log group {group} doesn't exist yet. Run python source/test/test_complaints.py "
                         f"--stack {stack_name} first: the runtime creates the group the first time it runs.")


def put_alarms(clients, state: State, taken: dict, *, rule_set_id: str, outputs: dict, stack_name: str) -> None:
    """Creates the metric filters and the alarms, or brings them up to date: PutMetricFilter and
    PutMetricAlarm replace one of the same name."""
    for request in metric_filters(taken, runtime_arn=outputs["RuntimeArn"], namespace=stack_name):
        clients["logs"].put_metric_filter(**request)
        recorded = {"logGroupName": request["logGroupName"], "filterName": request["filterName"]}
        # A setup made before there were three filters recorded its one as metricFilter.
        if state.get("metricFilter") == recorded:
            state.remove("metricFilter")
        state.set("metricFilters", [*[f for f in state.get("metricFilters", []) if f != recorded], recorded])
        print(f"   Metric filter {request['filterName']} on {request['logGroupName']}")
    for alarm in alarms(taken, rule_set_id=rule_set_id, topic_arn=outputs["AlertTopicArn"],
                        support_address=outputs["SupportAddress"], archive_id=outputs["ArchiveId"],
                        runtime_arn=outputs["RuntimeArn"], namespace=stack_name):
        clients["cloudwatch"].put_metric_alarm(**alarm)
        state.set("alarms", sorted({*state.get("alarms", []), alarm["AlarmName"]}))
        print(f"   Alarm {alarm['AlarmName']}")


def setup(args, clients, region: str) -> None:
    found = preflight(args, clients, region)
    outputs, account, domain = found["outputs"], found["account"], found["receivingDomain"]
    for note in found["notes"]:
        print(f"Note: {note}")
    taken = names(args.name)
    from_header = f"{args.from_name} <{outputs['SupportAddress']}>"
    answered = [found["mailFromDomain"], domain]
    print(f"Account {account}, Region {region}, stack {args.stack_name}.")
    print(f"Customers write to {outputs['SupportAddress']}, and answers come from {from_header}.")
    print(f"Replies come back through {found['mailFromDomain']}. New email to any address at {domain} reaches the "
          "engine through an ingress point, which has a monthly fee while it exists.")
    if args.dry_run:
        print("Dry run: the checks passed and nothing was created. These are the rules it would create:")
        print(json.dumps(rules(reply_role="<reply role>", alert_role="<alert role>", topic_arn=outputs["AlertTopicArn"],
                               runtime_arn=outputs["RuntimeArn"], from_header=from_header,
                               configuration_set=taken["configurationSet"], archive_id=outputs["ArchiveId"],
                               answered_domains=answered), indent=2))
        print(f"The runtime's resource-based policy, with the Reply action's role and {', '.join(found['administrators'])}:")
        print(json.dumps(runtime_policy(outputs["RuntimeArn"], ["<reply role>", *found["administrators"]]), indent=2))
        print("And these alarms, which publish to the alert topic:")
        print(json.dumps([{key: alarm[key] for key in ("AlarmName", "Namespace", "MetricName", "Dimensions")}
                          for alarm in alarms(taken, rule_set_id="<rule set>", topic_arn=outputs["AlertTopicArn"],
                                              support_address=outputs["SupportAddress"], archive_id=outputs["ArchiveId"],
                                              runtime_arn=outputs["RuntimeArn"], namespace=args.stack_name)], indent=2))
        print("The last three count these metric filters on the runtime's log:")
        print(json.dumps(metric_filters(taken, runtime_arn=outputs["RuntimeArn"], namespace=args.stack_name), indent=2))
        record = "an MX record in Route 53" if args.hosted_zone_id else "an MX record for you to add"
        print(f"Then traffic policy {taken['trafficPolicy']}, ingress point {taken['ingressPoint']} and {record} "
              f"for {domain}.")
        return

    state = State({"stackName": args.stack_name, "region": region, "account": account, "name": args.name,
                   "identity": found["identity"], "supportAddress": outputs["SupportAddress"], "fromHeader": from_header})
    state.set("startedAt", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    mailmanager, iam = clients["mailmanager"], clients["iam"]

    print(f"1. Rule set {taken['ruleSet']}")
    rule_set_id = mailmanager.create_rule_set(ClientToken=str(uuid.uuid4()), RuleSetName=taken["ruleSet"], Rules=[])["RuleSetId"]
    state.set("ruleSetId", rule_set_id)
    rule_set_arn = mailmanager.get_rule_set(RuleSetId=rule_set_id)["RuleSetArn"]
    state.set("ruleSetArn", rule_set_arn)

    print(f"2. IAM role {taken['replyRole']}")
    identities = identity_arns(region, account, found["identity"], outputs["SupportAddress"])
    configuration_set_arn = f"arn:aws:ses:{region}:{account}:configuration-set/{taken['configurationSet']}"
    reply_role = iam.create_role(RoleName=taken["replyRole"], AssumeRolePolicyDocument=json.dumps(trust_policy(account, rule_set_arn)),
                                 Description="SES Reply action: invoke the Speedy Delivery engine and send its answer.")["Role"]["Arn"]
    state.set("replyRole", taken["replyRole"])
    iam.put_role_policy(RoleName=taken["replyRole"], PolicyName="reply-action",
                        PolicyDocument=json.dumps(reply_policy(outputs["RuntimeArn"], identities, configuration_set_arn,
                                                               outputs["SupportAddress"])))
    print(f"   IAM role {taken['alertRole']}")
    alert_role = create_alert_role(iam, state, taken["alertRole"], account=account, rule_set_arn=rule_set_arn, outputs=outputs)

    print(f"3. Configuration set {taken['configurationSet']}, with message threading")
    sesv2 = clients["sesv2"]
    sesv2.create_configuration_set(**configuration_set_request(
        taken["configurationSet"], rule_set_arn, args.reply_prefix, args.reply_name, outputs["ArchiveArn"]))
    state.set("configurationSet", taken["configurationSet"])
    threading = sesv2.get_configuration_set(ConfigurationSetName=taken["configurationSet"]) \
        .get("TrackingOptions", {}).get("MessageThreading", {})
    if threading.get("Status") != "ENABLED":
        raise SetupError(f"The configuration set reads back without message threading: {threading or 'none'}, so "
                         "replies wouldn't reach the rule set. Run --teardown.")
    put_event_destination(sesv2, state, taken["configurationSet"], outputs["AlertTopicArn"])

    print("4. The runtime's policy, then the rules: large email to the team, answer, archive")
    wait_for_roles(iam, taken["replyRole"], taken["alertRole"])
    put_runtime_policy(clients["bedrock-agentcore-control"], state, outputs["RuntimeArn"],
                       [reply_role, *found["administrators"]])
    write_rules(mailmanager, rule_set_id, rules(
        reply_role=reply_role, alert_role=alert_role, topic_arn=outputs["AlertTopicArn"],
        runtime_arn=outputs["RuntimeArn"], from_header=from_header,
        configuration_set=taken["configurationSet"], archive_id=outputs["ArchiveId"], answered_domains=answered))
    put_alarms(clients, state, taken, rule_set_id=rule_set_id, outputs=outputs, stack_name=args.stack_name)
    setup_inbound(args, clients, state, taken, rule_set_id, domain)
    state.set("finishedAt", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    print(f"\nDone. Recorded in {STATE_FILE.relative_to(ROOT)}. Email {outputs['SupportAddress']} to try it: see "
          "source/test/email-test-plan.html.")
    print(f"The alerts go to {outputs.get('AlertAddress', 'the alert address')} once someone follows the link in the "
          "subscription email AWS sent it.")


def write_rules(mailmanager, rule_set_id: str, new_rules: list[dict]) -> None:
    """Replaces every rule in the rule set, then prints the names it holds."""
    from botocore.exceptions import ClientError

    for attempt in range(4):
        try:
            mailmanager.update_rule_set(RuleSetId=rule_set_id, Rules=new_rules)
            break
        except ClientError as error:
            # A role that was just created can be refused until IAM has propagated it.
            if attempt == 3 or "role" not in str(error).lower():
                raise
            time.sleep(15)
    saved = [rule["Name"] for rule in mailmanager.get_rule_set(RuleSetId=rule_set_id).get("Rules", [])]
    print(f"   {', '.join(saved)}")


def update_rules(clients, region: str, admin_role_arns: list[str] | None = None) -> None:
    """Brings a recorded setup up to this script: the roles' policies, the alert role if the setup
    predates it, the event destination, the runtime's policy, the rules, the metric filters and the
    alarms."""
    from botocore.exceptions import ClientError

    state = State(load_state())
    if not state.data:
        raise SetupError(f"There is no {STATE_FILE.name}: run the setup first.")
    if state.get("region") != region:
        raise SetupError(f"{STATE_FILE.name} is for {state.get('region')}. Set AWS_DEFAULT_REGION={state.get('region')}.")
    outputs = stack_outputs(clients["cloudformation"], state.get("stackName"))
    missing = [key for key in NEEDED_OUTPUTS if key not in outputs]
    if missing:
        raise SetupError(f"Stack {state.get('stackName')} has no {', '.join(missing)} output. Deploy this version of the "
                         "stack first.")
    check_log_group(clients["logs"], outputs["RuntimeArn"], state.get("stackName"))
    account, iam = state.get("account"), clients["iam"]
    # A setup recorded before the name was kept has it in its role's name.
    taken = names(state.get("name") or state.get("replyRole").removesuffix("-reply-action"))
    support = state.get("supportAddress")
    # The MAIL FROM domain the threading addresses are on now, which the Reply rule answers.
    mail_from = custom_mail_from(clients["sesv2"].get_email_identity(EmailIdentity=state.get("identity"))) \
        or f"{region}.amazonses.com"
    reply_role = iam.get_role(RoleName=state.get("replyRole"))["Role"]["Arn"]
    iam.put_role_policy(RoleName=state.get("replyRole"), PolicyName="reply-action",
                        PolicyDocument=json.dumps(reply_policy(
                            outputs["RuntimeArn"], identity_arns(region, account, state.get("identity"), support),
                            f"arn:aws:ses:{region}:{account}:configuration-set/{state.get('configurationSet')}",
                            support)))
    if state.get("alertRole"):
        alert_role = iam.get_role(RoleName=state.get("alertRole"))["Role"]["Arn"]
        put_alert_policy(iam, state.get("alertRole"), outputs)
    else:
        try:
            iam.get_role(RoleName=taken["alertRole"])
            raise SetupError(f"IAM role {taken['alertRole']} already exists and {STATE_FILE.name} doesn't record it. "
                             "Choose another --name, or remove the role.")
        except ClientError as error:
            if error_code(error) != "NoSuchEntity":
                raise
        print(f"IAM role {taken['alertRole']}")
        alert_role = create_alert_role(iam, state, taken["alertRole"], account=account,
                                       rule_set_arn=state.get("ruleSetArn"), outputs=outputs)
        wait_for_roles(iam, taken["alertRole"])
    print(f"Configuration set {state.get('configurationSet')}:")
    put_event_destination(clients["sesv2"], state, state.get("configurationSet"), outputs["AlertTopicArn"])
    recorded = state.get("runtimePolicy") or {}
    agentcore = clients["bedrock-agentcore-control"]
    if not recorded and runtime_has_policy(agentcore, outputs["RuntimeArn"]):
        raise SetupError(f"Runtime {outputs['RuntimeArn']} has a resource-based policy that {STATE_FILE.name} doesn't "
                         "record. Remove it, then run --update-rules again.")
    # The administrators given, else those recorded, else the role running this script.
    admins = administrators(clients, account, admin_role_arns) if admin_role_arns else \
        [arn for arn in recorded.get("principals", []) if arn != reply_role] or administrators(clients, account, None)
    put_runtime_policy(agentcore, state, outputs["RuntimeArn"], [reply_role, *admins])
    print(f"Rule set {state.get('ruleSetId')}:")
    write_rules(clients["mailmanager"], state.get("ruleSetId"), rules(
        reply_role=reply_role, alert_role=alert_role, topic_arn=outputs["AlertTopicArn"],
        runtime_arn=outputs["RuntimeArn"], from_header=state.get("fromHeader"),
        configuration_set=state.get("configurationSet"), archive_id=outputs["ArchiveId"],
        answered_domains=[mail_from, domain_of(support)]))
    put_alarms(clients, state, taken, rule_set_id=state.get("ruleSetId"), outputs=outputs,
               stack_name=state.get("stackName"))
    state.set("rulesUpdatedAt", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))


def setup_inbound(args, clients, state: State, taken: dict, rule_set_id: str, domain: str) -> None:
    mailmanager = clients["mailmanager"]
    print(f"5. Traffic policy {taken['trafficPolicy']}: email for @{domain} only")
    policy_id = mailmanager.create_traffic_policy(
        ClientToken=str(uuid.uuid4()), TrafficPolicyName=taken["trafficPolicy"],
        PolicyStatements=traffic_policy_statements(domain), DefaultAction="DENY")["TrafficPolicyId"]
    state.set("trafficPolicyId", policy_id)

    print(f"   Ingress point {taken['ingressPoint']}, which takes a few minutes to start")
    point_id = mailmanager.create_ingress_point(
        ClientToken=str(uuid.uuid4()), IngressPointName=taken["ingressPoint"], Type="OPEN",
        RuleSetId=rule_set_id, TrafficPolicyId=policy_id)["IngressPointId"]
    state.set("ingressPointId", point_id)
    for _ in range(45):
        point = mailmanager.get_ingress_point(IngressPointId=point_id)
        if point.get("Status") == "ACTIVE":
            break
        time.sleep(20)
    else:
        raise SetupError(f"Ingress point {point_id} is still {point.get('Status')} after 15 minutes. Run setup "
                         "again after --teardown, or add the MX record yourself when it is ACTIVE.")
    record = f"10 {point['ARecord']}"
    state.set("receivingDomain", domain)
    if args.hosted_zone_id:
        clients["route53"].change_resource_record_sets(HostedZoneId=args.hosted_zone_id, ChangeBatch={"Changes": [{
            # CREATE, not UPSERT: it fails rather than replace a record someone else made.
            "Action": "CREATE",
            "ResourceRecordSet": {"Name": domain, "Type": "MX", "TTL": 300, "ResourceRecords": [{"Value": record}]},
        }]})
        state.set("mxRecord", {"hostedZoneId": args.hosted_zone_id, "name": domain, "value": record})
        print(f"6. MX record {domain} -> {record}, in Route 53")
    else:
        print(f"6. Add this DNS record, then email {state.get('supportAddress')}:\n     {domain}  MX  {record}")


# -- Teardown --------------------------------------------------------------------------------

def teardown(clients) -> None:
    from botocore.exceptions import ClientError

    state = load_state()
    if not state:
        raise SetupError(f"There is no {STATE_FILE.name}, so this script created nothing to remove.")
    region = clients["sts"].meta.region_name
    if state.get("region") != region:
        raise SetupError(f"{STATE_FILE.name} is for {state.get('region')}. Set AWS_DEFAULT_REGION={state.get('region')} "
                         "and run it again.")
    gone = ("NotFoundException", "ResourceNotFoundException", "ResourceNotFound", "NoSuchEntity", "InvalidChangeBatch")

    def attempt(label: str, call, *args, **kwargs) -> None:
        try:
            call(*args, **kwargs)
            print(f"Removed {label}")
        except ClientError as error:
            if error_code(error) not in gone:
                raise
            print(f"Already gone: {label}")

    mx = state.get("mxRecord")
    if mx:
        attempt(f"MX record {mx['name']}", clients["route53"].change_resource_record_sets, HostedZoneId=mx["hostedZoneId"],
                ChangeBatch={"Changes": [{"Action": "DELETE", "ResourceRecordSet": {
                    "Name": mx["name"], "Type": "MX", "TTL": 300, "ResourceRecords": [{"Value": mx["value"]}]}}]})
    elif state.get("receivingDomain"):
        print(f"Remove the MX record for {state['receivingDomain']} that you added.")
    mailmanager = clients["mailmanager"]
    if state.get("ingressPointId"):
        attempt(f"ingress point {state['ingressPointId']}", mailmanager.delete_ingress_point, IngressPointId=state["ingressPointId"])
        # The rule set and the traffic policy can be removed once nothing uses them.
        for _ in range(45):
            try:
                mailmanager.get_ingress_point(IngressPointId=state["ingressPointId"])
            except ClientError as error:
                if error_code(error) in gone:
                    break
                raise
            time.sleep(20)
    if state.get("trafficPolicyId"):
        attempt(f"traffic policy {state['trafficPolicyId']}", mailmanager.delete_traffic_policy, TrafficPolicyId=state["trafficPolicyId"])
    if state.get("configurationSet"):
        attempt(f"configuration set {state['configurationSet']}", clients["sesv2"].delete_configuration_set,
                ConfigurationSetName=state["configurationSet"])
    if state.get("ruleSetId"):
        attempt(f"rule set {state['ruleSetId']}", mailmanager.delete_rule_set, RuleSetId=state["ruleSetId"])
    if state.get("alarms"):
        attempt(f"alarms {', '.join(state['alarms'])}", clients["cloudwatch"].delete_alarms, AlarmNames=state["alarms"])
    for found in [*([state["metricFilter"]] if state.get("metricFilter") else []), *state.get("metricFilters", [])]:
        attempt(f"metric filter {found['filterName']}", clients["logs"].delete_metric_filter,
                logGroupName=found["logGroupName"], filterName=found["filterName"])
    if state.get("runtimePolicy"):
        # The event destination went with the configuration set.
        attempt("the runtime's resource-based policy", clients["bedrock-agentcore-control"].delete_resource_policy,
                resourceArn=state["runtimePolicy"]["runtimeArn"])
    for key, policy in (("alertRole", "alert-action"), ("replyRole", "reply-action")):
        if state.get(key):
            attempt(f"policy {policy}", clients["iam"].delete_role_policy, RoleName=state[key], PolicyName=policy)
            attempt(f"IAM role {state[key]}", clients["iam"].delete_role, RoleName=state[key])
    STATE_FILE.unlink()
    print(f"Removed {STATE_FILE.name}. The stack is unchanged: npx cdk destroy removes it.")


# -- Command line ----------------------------------------------------------------------------

def default_stack() -> str:
    try:
        return str(json.loads(CONTEXT_FILE.read_text()).get("stackName") or DEFAULT_STACK)
    except (OSError, json.JSONDecodeError):
        return DEFAULT_STACK


def argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--stack-name", default=default_stack(),
                        help=f"The CDK stack. Default: stackName in deployment/cdk.context.json, or {DEFAULT_STACK}.")
    parser.add_argument("--name", default="support", help="The start of each resource name.")
    parser.add_argument("--from-name", help="The display name the answers come from. Default: the stack's company name.")
    parser.add_argument("--reply-prefix", default="support", help="The start of each Reply-To address, before a token SES adds.")
    parser.add_argument("--reply-name", help="The Reply-To display name. Default: the stack's company name.")
    parser.add_argument("--hosted-zone-id", help="The Route 53 zone to add the MX record to. Without it, the record is printed.")
    parser.add_argument("--admin-role-arn", action="append", metavar="ARN",
                        help="A role, besides the Reply action's, that may invoke the runtime, by its exact ARN with "
                             "its path. Repeat for each. Default: the role running this script, or with --update-rules "
                             "those recorded.")
    # One mode at a time: --update-rules and --teardown change resources, and have no dry run.
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Run the checks and print what it would create. Create nothing.")
    mode.add_argument("--update-rules", action="store_true",
                      help=f"Bring the setup {STATE_FILE.name} records up to this script: its rules, roles, alarms and "
                           "metric filter.")
    mode.add_argument("--teardown", action="store_true", help=f"Remove what {STATE_FILE.name} records.")
    return parser


def main() -> None:
    parser = argument_parser()
    args = parser.parse_args()

    import boto3

    session = boto3.Session()
    region = session.region_name
    if not region:
        parser.error("Set AWS_DEFAULT_REGION to the Region of the stack: boto3 doesn't read AWS_REGION.")
    clients = {name: session.client(name)
               for name in ("sts", "cloudformation", "sesv2", "mailmanager", "iam", "route53", "cloudwatch", "logs",
                            "bedrock-agentcore-control")}
    try:
        if args.teardown:
            if args.admin_role_arn:
                parser.error("--admin-role-arn goes with a setup or --update-rules.")
            teardown(clients)
            return
        check_sdk(clients)
        if args.update_rules:
            update_rules(clients, region, args.admin_role_arn)
            return
        if STATE_FILE.exists() and not args.dry_run:
            raise SetupError(f"{STATE_FILE.name} already records a setup. Run --teardown first, or remove the file "
                             "if you removed its resources yourself.")
        setup(args, clients, region)
    except SetupError as error:
        sys.exit(f"Stopped: {error}")


if __name__ == "__main__":
    main()
