#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Connect Amazon SES to the deployed City Tours agent, and take the connection down again.

Usage, from the city-tours folder, after npx cdk deploy:
    python3 scripts/setup_ses.py [--from city-tours@example.com] [--from-name "AnyCompany City Tours"]
        [--scope outbound | outbound-and-inbound] [--receiving-domain tours.example.com]
        [--hosted-zone-id Z0123456789ABCDEFGHIJ] [--dry-run]
    python3 scripts/setup_ses.py --update-rules     # rewrite the rules after a change to this script
    python3 scripts/setup_ses.py --update-rules --engine harness   # switch the Reply action's engine
    python3 scripts/setup_ses.py --teardown

--from is the address the agent answers from. It defaults to the stack's fromAddress, its
FromAddress output, and setup stops if it is another address: the issues readers ask for and the
handover emails come from fromAddress, so the answers and the newsletter come from it too.

Engines (--engine):
    runtime   (the default) The AgentCore runtime runs agent/main.py, with its checks in code.
    harness   The AgentCore harness, deployed with npx cdk deploy -c harness=true. Its tools and
              hooks are agent/harness_tools.py and agent/harness_hooks.py. The Reply action
              accepts it only in Regions that have the harness engine; setup stops before
              creating anything when it doesn't.

Scopes:
    outbound              (the default) Every email the sample sends, the newsletter and the
                          agent's answers, gets a Reply-To address on your MAIL FROM domain.
                          A reply to it comes back to the agent.
    outbound-and-inbound  Also new email: a Mail Manager ingress point receives email sent to
                          any address at --receiving-domain, and the agent answers it. The
                          ingress point has a monthly fee while it exists.

What it creates, in this order. Each name starts with --name (default city-tours):
    1. Rule set NAME-rules.
    2. IAM role NAME-reply-action: SES may use it for this rule set only, to invoke the
       agent's runtime and to send the answer from your domain with the configuration set.
    3. Configuration set NAME-threading: message threading to the rule set, and archiving to
       the stack's archive.
    4. The rules, in order:
         answer-every-email     Reply action, with the AgentCore runtime as its engine
         archive-every-email    Archive action, to the stack's archive
    5. outbound-and-inbound only: traffic policy NAME-inbound, which accepts email for
       --receiving-domain only; ingress point NAME-ingress; and an MX record for
       --receiving-domain, in Route 53 with --hosted-zone-id, or printed for you to add.

A reader who needs a person is handed over by the runtime itself, by email to the concierge
or team address set in cdk.context.json, so the rule set has no rule for it.

Every resource is recorded in .ses-setup.json beside this folder's cdk.json, as it is
created, so --teardown removes exactly those, after a failed run too. scripts/send_newsletter.py
reads its From address and configuration set from that file.

The Reply action and message threading are not in every SDK release yet, so the calls that
set them are signed and sent here directly. Everything else uses boto3.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys
import time
import urllib.error
import urllib.request
import uuid

ROOT = pathlib.Path(__file__).resolve().parent.parent
STATE_FILE = ROOT / ".ses-setup.json"
SCOPES = ("outbound", "outbound-and-inbound")
ENGINES = ("runtime", "harness")
# What Mail Manager answers for an engine it doesn't know, such as AgentCoreHarness in a Region
# without the harness engine.
UNKNOWN_ENGINE = "exactly one reply engine must be specified"
REPLY_RETRY_MINUTES = 60

# Rule names, in the order the rule set runs them.
REPLY_RULE = "answer-every-email"
ARCHIVE_RULE = "archive-every-email"

# The Reply-To local part prefix and display name rules of message threading.
REPLY_PREFIX = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9_-]{0,14}[A-Za-z0-9])?")
NAME = re.compile(r"[a-z0-9](?:[a-z0-9-]{1,30}[a-z0-9])")
DOMAIN = re.compile(r"(?=.{4,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")
ADDRESS = re.compile(r"[^@\s<>\"]+@([^@\s<>\"]+)")


class SetupError(RuntimeError):
    """Setup stopped. The message says why and what to do."""


# -- What gets created -----------------------------------------------------------------------

def names(prefix: str) -> dict[str, str]:
    return {
        "ruleSet": f"{prefix}-rules",
        "replyRole": f"{prefix}-reply-action",
        "configurationSet": f"{prefix}-threading",
        "trafficPolicy": f"{prefix}-inbound",
        "ingressPoint": f"{prefix}-ingress",
    }


def trust_policy(account: str, rule_set_arn: str) -> dict:
    """SES may take the role only for this account's rule set."""
    return {"Version": "2012-10-17", "Statement": [{
        "Effect": "Allow",
        "Principal": {"Service": "ses.amazonaws.com"},
        "Action": "sts:AssumeRole",
        "Condition": {"StringEquals": {"aws:SourceAccount": account},
                      "ArnLike": {"aws:SourceArn": rule_set_arn}},
    }]}


def engine_config(engine: str, outputs: dict[str, str]) -> dict:
    """The Reply action's Engine for the stack's runtime or harness."""
    if engine == "harness":
        # No HarnessQualifier: the harness answers without one.
        # Unverified: that the Reply action then calls the harness's DEFAULT endpoint.
        return {"AgentCoreHarness": {"AgentHarnessArn": outputs["HarnessArn"]}}
    return {"AgentCoreRuntime": {"AgentRuntimeArn": outputs["RuntimeArn"], "RuntimeQualifier": "DEFAULT"}}


def reply_policy(runtime_arn: str, identity_arn: str, configuration_set_arn: str, harness_arn: str = "") -> dict:
    if harness_arn:
        # InvokeHarness needs both actions on the harness ARN (AgentCore harness, Security and access
        # controls).
        invoke = {"Sid": "InvokeTheHarness", "Effect": "Allow",
                  "Action": ["bedrock-agentcore:InvokeHarness", "bedrock-agentcore:InvokeAgentRuntime"],
                  "Resource": [harness_arn]}
    else:
        invoke = {"Sid": "InvokeTheAgent", "Effect": "Allow", "Action": "bedrock-agentcore:InvokeAgentRuntime",
                  # Both: AgentCore authorizes InvokeAgentRuntime against the runtime and the endpoint,
                  # and the caller's policy must allow both ("Resource-based policies for Amazon
                  # Bedrock AgentCore",
                  # https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/resource-based-policies.html).
                  "Resource": [runtime_arn, f"{runtime_arn}/runtime-endpoint/DEFAULT"]}
    return {"Version": "2012-10-17", "Statement": [
        invoke,
        {
            "Sid": "SendTheAnswer",
            "Effect": "Allow",
            # Both: with SendEmail alone, the Reply action fails the answer with ReplyFailed, reason
            # SESRejected.
            "Action": ["ses:SendEmail", "ses:SendRawEmail"],
            "Resource": [identity_arn, configuration_set_arn],
        },
    ]}


def rules(*, reply_role: str, runtime_arn: str, from_header: str, configuration_set: str,
          archive_id: str, engine: dict | None = None) -> list[dict]:
    """The rule set's rules. Every rule runs for every email. engine defaults to the runtime."""
    # No rules send the emails the agent hands to a person to SNS topics. A rule after the Reply
    # action can match the route the agent returns, as X-SES-CONTEXT-ROUTE, but the SNS action
    # delivers the raw message as JSON, which a person can't read. The runtime emails the person
    # instead.
    return [
        {"Name": REPLY_RULE, "Actions": [{"Reply": {
            # CONTINUE: an email the agent could not answer is still archived.
            "ActionFailurePolicy": "CONTINUE",
            # How long a timed-out or throttled engine is retried. The default, 2,160 minutes, could
            # bring an answer a day and a half after the question.
            "RetryTimeMinutes": REPLY_RETRY_MINUTES,
            "RoleArn": reply_role,
            "Engine": engine or {"AgentCoreRuntime": {"AgentRuntimeArn": runtime_arn, "RuntimeQualifier": "DEFAULT"}},
            "FromEmailAddress": from_header,
            "ConfigurationSetName": configuration_set,
        }}]},
        {"Name": ARCHIVE_RULE, "Actions": [{"Archive": {"ActionFailurePolicy": "CONTINUE", "TargetArchive": archive_id}}]},
    ]


def configuration_set_request(name: str, rule_set_arn: str, reply_prefix: str, display_name: str,
                              archive_arn: str) -> dict:
    return {
        "ConfigurationSetName": name,
        "TrackingOptions": {"MessageThreading": {
            "Status": "ENABLED",
            "ReplyRuleSetArn": rule_set_arn,
            "ReplyToLocalPartPrefix": reply_prefix,
            "ReplyToDisplayName": display_name,
        }},
        "ArchivingOptions": {"ArchiveArn": archive_arn},
    }


def traffic_policy_statements(receiving_domain: str) -> list[dict]:
    """Accept email for the receiving domain's addresses. The default action denies the rest."""
    return [{"Action": "ALLOW", "Conditions": [{"StringExpression": {
        "Evaluate": {"Attribute": "RECIPIENT"}, "Operator": "ENDS_WITH", "Values": [f"@{receiving_domain}"]}}]}]


def check_settings(args, mail_from_domain: str, identity: str = "") -> list[str]:
    """What is wrong with the settings, before anything is created. mail_from_domain is the
    identity's custom MAIL FROM domain, verified or not, or empty. identity is the verified SES
    identity that covers the From address, from identity_candidates. Without one, the From
    address's domain is taken to be verified itself, the strictest case."""
    problems = []
    if not NAME.fullmatch(args.name):
        problems.append("--name must be 3 to 32 lowercase letters, digits and hyphens.")
    if not REPLY_PREFIX.fullmatch(args.reply_prefix):
        problems.append("--reply-prefix must be 1 to 16 letters, digits, _ or -, starting and ending with a letter or digit.")
    for label, value in (("--from-name", args.from_name), ("--reply-name", args.reply_name)):
        if not 1 <= len(value) <= 64 or any(character in value for character in '"\\\r\n<>'):
            problems.append(f"{label} must be 1 to 64 characters, without quotes, backslashes, <, > or line breaks.")
    if args.scope == "outbound-and-inbound":
        domain = (args.receiving_domain or "").lower().rstrip(".")
        if not domain:
            problems.append("outbound-and-inbound needs --receiving-domain: a subdomain that receives no other email, "
                            "such as tours.example.com.")
        elif not DOMAIN.fullmatch(domain):
            problems.append(f"--receiving-domain {domain!r} is not a domain name.")
        elif domain == mail_from_domain:
            problems.append(f"--receiving-domain must not be the MAIL FROM domain {mail_from_domain}: replies "
                            "and bounces arrive there through SES, and an MX record for the ingress point would take them.")
        else:
            problems += receiving_domain_problems(domain, from_domain_of(args.from_address), mail_from_domain, identity)
    elif args.receiving_domain or args.hosted_zone_id:
        problems.append("--receiving-domain and --hosted-zone-id are for --scope outbound-and-inbound.")
    return problems


def receiving_domain_problems(domain: str, from_domain: str, mail_from_domain: str, identity: str) -> list[str]:
    """Refuses the verified identity's domain, and every parent of it, as the receiving domain. A
    domain SES verified itself usually receives other email, as does the domain of a verified
    address, and a parent domain is usually your main domain. A subdomain that inherits its
    verification from a parent domain can be the receiving domain and the From address's domain at
    once, if it receives no other email. Not handled here: whether it does. With --hosted-zone-id,
    inbound_problems refuses a name that already has DNS records."""
    verified = identity.rpartition("@")[2] if identity else from_domain
    if domain != verified and not verified.endswith(f".{domain}"):
        return []
    address = "@" in identity
    if domain != verified:
        where = f"where SES verified the address {identity}" if address else "which SES verified itself"
        why = f"it is a parent of {verified}, {where}, so it is usually your main domain"
    elif address:
        why = f"SES verified the address {identity}, so {domain} already receives email"
    else:
        why = "SES verified it itself, which usually means it receives other email"
    if from_domain not in (verified, mail_from_domain):
        instead = (f"Use the From address's domain, {from_domain}, if it receives no other email: it inherits the "
                   f"verification of {verified}.")
    # Named only for a two-label domain, such as example.com: a longer one may be a subdomain itself,
    # and tours.<domain> would then be tours.tours.example.com.
    elif verified.count(".") == 1 and mail_from_domain != f"tours.{verified}":
        subdomain = (f"a subdomain of {verified} that receives no other email, such as tours.{verified}, and send "
                     f"from an address there, such as city-tours@tours.{verified}")
        instead = (f"Verify the domain {verified} in SES, then use {subdomain}." if address
                   else f"Use {subdomain}: it inherits the verification of {verified}.")
    else:
        instead = ("Use a subdomain that SES hasn't verified itself and that receives no other email, and send from "
                   "an address there. Verify its parent domain if SES hasn't, so the address needs no verification "
                   "of its own.")
    return [f"--receiving-domain must not be {domain}: {why}, and an MX record for the ingress point would take "
            f"its email. {instead}"]


def from_domain_of(address: str) -> str:
    match = ADDRESS.fullmatch(address or "")
    return match.group(1).lower() if match else ""


def identity_candidates(address: str) -> list[str]:
    """The SES identities that can cover a From address, most specific first: the address, its domain,
    then each parent domain. SES uses the first one that is verified, so city-tours@tours.example.com
    sends under example.com when only that is verified (Creating and verifying identities in Amazon
    SES)."""
    domain = from_domain_of(address)
    if not domain:
        return []
    labels = domain.split(".")
    return [address.lower()] + [".".join(labels[index:]) for index in range(len(labels) - 1)]


# -- Talking to AWS ------------------------------------------------------------------------

def https_opener() -> urllib.request.OpenerDirector:
    """The handlers urlopen uses, less those for http:, ftp:, file: and data:, so a URL or a
    redirect to anything but https: fails. urlopen would open those too (Bandit B310)."""
    opener = urllib.request.OpenerDirector()
    for handler in (urllib.request.ProxyHandler(), urllib.request.UnknownHandler(), urllib.request.HTTPSHandler(),
                    urllib.request.HTTPDefaultErrorHandler(), urllib.request.HTTPRedirectHandler(),
                    urllib.request.HTTPErrorProcessor()):
        opener.add_handler(handler)
    return opener


class SignedApi:
    """SES and Mail Manager requests signed with Signature Version 4, for the fields the
    installed SDK may not know yet: message threading and the Reply action."""

    def __init__(self, session, region: str):
        self.session = session
        self.region = region

    def _send(self, method: str, url: str, body: dict | None, headers: dict) -> dict:
        from botocore.auth import SigV4Auth
        from botocore.awsrequest import AWSRequest

        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = AWSRequest(method=method, url=url, data=data, headers=headers)
        SigV4Auth(self.session.get_credentials().get_frozen_credentials(), "ses", self.region).add_auth(request)
        prepared = request.prepare()
        outgoing = urllib.request.Request(prepared.url, data=prepared.body, headers=dict(prepared.headers), method=method)
        try:
            with https_opener().open(outgoing, timeout=30) as response:
                text = response.read()
        except urllib.error.HTTPError as error:
            raise SetupError(f"{method} {url} failed with HTTP {error.code}: {error.read().decode('utf-8', 'replace')}") from None
        return json.loads(text) if text else {}

    def mail_manager(self, operation: str, body: dict) -> dict:
        return self._send("POST", f"https://mail-manager.{self.region}.amazonaws.com/", body,
                          {"Content-Type": "application/x-amz-json-1.0", "X-Amz-Target": f"MailManagerSvc.{operation}"})

    def sesv2(self, method: str, path: str, body: dict | None = None) -> dict:
        return self._send(method, f"https://email.{self.region}.amazonaws.com{path}", body,
                          {"Content-Type": "application/json"})


def harness_engine_accepted(api: SignedApi, account: str) -> bool:
    """Whether Mail Manager in this Region takes a harness engine. Creates nothing: the rule set
    named doesn't exist, so a known engine fails on that instead."""
    body = {"RuleSetId": "rs-00000000000000000000000000", "Rules": [{"Name": "engine-check", "Actions": [{"Reply": {
        "ActionFailurePolicy": "CONTINUE", "RoleArn": f"arn:aws:iam::{account}:role/engine-check",
        "Engine": {"AgentCoreHarness": {
            "AgentHarnessArn": f"arn:aws:bedrock-agentcore:{api.region}:{account}:harness/engine_check"}},
        "FromEmailAddress": "engine-check@example.com", "ConfigurationSetName": "engine-check"}}]}]}
    try:
        api.mail_manager("UpdateRuleSet", body)
    except SetupError as error:
        return UNKNOWN_ENGINE not in str(error)
    return True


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


def stack_outputs(cloudformation, stack_name: str) -> dict[str, str]:
    stack = cloudformation.describe_stacks(StackName=stack_name)["Stacks"][0]
    return {output["OutputKey"]: output["OutputValue"] for output in stack.get("Outputs", [])}


def stack_from_address(cloudformation, stack_name: str) -> str:
    """The stack's fromAddress, from its FromAddress output, or "" when it has none or isn't there.
    A stack deployed before the output was added has none."""
    from botocore.exceptions import ClientError

    try:
        return stack_outputs(cloudformation, stack_name).get("FromAddress", "")
    except ClientError:
        return ""


def from_address_problem(from_address: str, outputs: dict) -> str:
    """Why --from can't be used with this stack, or "" when it can."""
    stack_from = outputs.get("FromAddress", "")
    if not stack_from or stack_from.lower() == from_address.strip().lower():
        return ""
    return (f"--from {from_address} isn't the stack's fromAddress, {stack_from}. The answers and the newsletter "
            "come from --from, and the issues readers ask for and, unless handoverFrom is set, the handover "
            f"emails from fromAddress. Leave out --from to use {stack_from}, or set fromAddress to {from_address} "
            "in cdk.context.json and run npx cdk deploy again.")


def recorded_from_problem(recorded: str, outputs: dict) -> str:
    """Why --update-rules can't keep the From address the state file records, or "" when it can."""
    stack_from = outputs.get("FromAddress", "")
    if not stack_from or not recorded or stack_from.lower() == recorded.strip().lower():
        return ""
    return (f"{STATE_FILE.name} records {recorded}, which the answers and the newsletter come from, and the "
            f"stack's fromAddress is {stack_from}, which the issues readers ask for and, unless handoverFrom is "
            "set, the handover emails come from. --update-rules keeps the recorded address. To answer from "
            f"{stack_from}, run --teardown, then the setup again. To keep {recorded}, set fromAddress to it in "
            "cdk.context.json and run npx cdk deploy again.")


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


# -- Setup -----------------------------------------------------------------------------------

def require_engine(engine: str, outputs: dict[str, str], stack_name: str, api: SignedApi, account: str) -> None:
    """Stops when the stack or the Region can't take the engine."""
    if engine != "harness":
        return
    if "HarnessArn" not in outputs:
        raise SetupError(f"Stack {stack_name} has no harness. Deploy it with npx cdk deploy -c harness=true.")
    if not harness_engine_accepted(api, account):
        raise SetupError(f"The Reply action in {api.region} doesn't accept a harness engine yet. "
                         "Use --engine runtime, or wait for the harness engine to reach this Region.")


def preflight(args, clients, region: str, api: SignedApi | None = None) -> dict:
    """Reads the account, the stack and the sending identity, and stops on anything that
    would make setup fail halfway, or SES refuse to send from the From address. Creates nothing."""
    from botocore.exceptions import ClientError

    account = clients["sts"].get_caller_identity()["Account"]
    try:
        outputs = stack_outputs(clients["cloudformation"], args.stack_name)
    except ClientError as error:
        raise SetupError(f"Stack {args.stack_name} was not found in {region}. Run npx cdk deploy first.") from error
    needed = ("RuntimeArn", "ArchiveId", "ArchiveArn")
    missing = [key for key in needed if key not in outputs]
    if missing:
        raise SetupError(f"Stack {args.stack_name} has no {', '.join(missing)} output. Deploy this version of the stack.")
    if api is not None:
        require_engine(args.engine, outputs, args.stack_name, api, account)

    sending = clients["sesv2"].get_account()
    notes = []
    if not sending.get("ProductionAccessEnabled"):
        notes.append("SES is in the sandbox in this Region: the agent can answer verified addresses only.")
    if not sending.get("SendingEnabled"):
        raise SetupError("Sending is paused for this SES account in this Region.")

    from_domain = from_domain_of(args.from_address)
    identity = None
    for candidate in identity_candidates(args.from_address):
        try:
            found = clients["sesv2"].get_email_identity(EmailIdentity=candidate)
        except ClientError as error:
            if error_code(error) == "NotFoundException":
                continue
            raise
        if found.get("VerifiedForSendingStatus"):
            identity = (candidate, found)
            break
    if identity is None:
        raise SetupError(f"Neither {args.from_address}, nor {from_domain} or a domain it is part of, is a "
                         f"verified SES identity in {region}.")
    attributes = identity[1].get("MailFromAttributes") or {}
    # The MAIL FROM domain is refused as the receiving domain whatever its status: SES's own MX
    # record goes there, and SES receives the replies and bounces through it once it is verified.
    configured = (attributes.get("MailFromDomain") or "").lower().rstrip(".")
    status = attributes.get("MailFromDomainStatus")
    custom = configured if status == "SUCCESS" else ""
    mail_from_domain = custom or f"{region}.amazonses.com"
    problems = check_settings(args, configured, identity[0])
    mismatch = from_address_problem(args.from_address, outputs)
    if mismatch:
        problems.insert(0, mismatch)
    if configured and not custom:
        # Until the MAIL FROM domain is verified, SES follows BehaviorOnMxFailure. With USE_DEFAULT_VALUE,
        # "the mail is sent using amazonses.com as the MAIL FROM domain". With REJECT_MESSAGE, "the Amazon
        # SES API v2 returns a MailFromDomainNotVerifiedException error, and doesn't attempt to deliver the
        # email" (SES API v2 reference, MailFromAttributes). Unverified, and the note
        # below says so: that message threading then puts the Reply-To addresses on
        # <region>.amazonses.com.
        if attributes.get("BehaviorOnMxFailure") == "REJECT_MESSAGE":
            problems.append(f"SES refuses to send from {args.from_address} until the MAIL FROM domain of "
                            f"{identity[0]}, {configured}, is verified: its status is {status}, and "
                            "BehaviorOnMxFailure is REJECT_MESSAGE. Run setup again once the status is SUCCESS.")
        else:
            notes.append(f"The MAIL FROM domain of {identity[0]}, {configured}, is not verified yet ({status}), so "
                         f"SES uses amazonses.com as the MAIL FROM domain. Unverified: that the Reply-To addresses "
                         f"are then on {mail_from_domain}.")
    elif not custom:
        notes.append(f"{identity[0]} has no custom MAIL FROM domain, so Reply-To addresses are on {mail_from_domain}.")
    receiving = (args.receiving_domain or "").lower().rstrip(".")
    if args.scope == "outbound-and-inbound" and receiving and from_domain != receiving:
        # iCloud Mail on the web replies to the From address, not the Reply-To.
        notes.append(f"Some mail apps reply to the From address and ignore the Reply-To. Their replies to "
                     f"{args.from_address} reach the agent only if that address is delivered to the ingress "
                     f"point. Send from an address at {receiving} instead, such as city-tours@{receiving}.")
    taken = names(args.name)
    try:
        clients["sesv2"].get_configuration_set(ConfigurationSetName=taken["configurationSet"])
        problems.append(f"Configuration set {taken['configurationSet']} already exists.")
    except ClientError as error:
        if error_code(error) != "NotFoundException":
            raise
    rule_sets = list_all(clients["mailmanager"].list_rule_sets, "RuleSets")
    if any(rule_set.get("RuleSetName") == taken["ruleSet"] for rule_set in rule_sets):
        problems.append(f"Rule set {taken['ruleSet']} already exists.")
    try:
        clients["iam"].get_role(RoleName=taken["replyRole"])
        problems.append(f"IAM role {taken['replyRole']} already exists.")
    except ClientError as error:
        if error_code(error) != "NoSuchEntity":
            raise
    if args.scope == "outbound-and-inbound" and not problems:
        problems += inbound_problems(args, clients, taken)
    if problems:
        raise SetupError("Nothing was created:\n  - " + "\n  - ".join(problems))
    return {"account": account, "outputs": outputs, "identity": identity[0], "mailFromDomain": mail_from_domain,
            "notes": notes}


def inbound_problems(args, clients, taken: dict) -> list[str]:
    problems = []
    policies = list_all(clients["mailmanager"].list_traffic_policies, "TrafficPolicies")
    if any(policy.get("TrafficPolicyName") == taken["trafficPolicy"] for policy in policies):
        problems.append(f"Traffic policy {taken['trafficPolicy']} already exists.")
    points = list_all(clients["mailmanager"].list_ingress_points, "IngressPoints")
    if any(point.get("IngressPointName") == taken["ingressPoint"] for point in points):
        problems.append(f"Ingress point {taken['ingressPoint']} already exists.")
    if args.hosted_zone_id:
        zone = clients["route53"].get_hosted_zone(Id=args.hosted_zone_id)["HostedZone"]["Name"].rstrip(".")
        domain = args.receiving_domain.lower().rstrip(".")
        if domain != zone and not domain.endswith(f".{zone}"):
            problems.append(f"Hosted zone {args.hosted_zone_id} is for {zone}, not {domain}.")
        elif existing_records(clients["route53"], args.hosted_zone_id, domain):
            problems.append(f"{domain} already has DNS records. Choose a name with none, so no email is taken from elsewhere.")
    return problems


def existing_records(route53, zone_id: str, domain: str) -> list[dict]:
    page = route53.list_resource_record_sets(HostedZoneId=zone_id, StartRecordName=domain, MaxItems="10")
    return [record for record in page["ResourceRecordSets"] if record["Name"].rstrip(".").lower() == domain]


def wait_for_role(iam, role_name: str) -> None:
    iam.get_waiter("role_exists").wait(RoleName=role_name)
    # A new role takes a few seconds before another service can assume it.
    time.sleep(15)


def setup(args, session, clients, region: str) -> None:
    api = SignedApi(session, region)
    found = preflight(args, clients, region, api)
    outputs, account = found["outputs"], found["account"]
    for note in found["notes"]:
        print(f"Note: {note}")
    taken = names(args.name)
    from_header = f"{args.from_name} <{args.from_address}>"
    engine = engine_config(args.engine, outputs)
    print(f"Account {account}, Region {region}, stack {args.stack_name}, engine {args.engine}.")
    print(f"The agent answers from {from_header}. Replies come back through {found['mailFromDomain']}.")
    if args.scope == "outbound-and-inbound":
        print(f"New email to any address at {args.receiving_domain} reaches the agent through an ingress point, "
              "which has a monthly fee while it exists.")
    if args.dry_run:
        print("Dry run: the checks passed and nothing was created. These are the rules it would create:")
        print(json.dumps(rules(reply_role="<reply role>", runtime_arn=outputs["RuntimeArn"], from_header=from_header,
                               configuration_set=taken["configurationSet"], archive_id=outputs["ArchiveId"],
                               engine=engine), indent=2))
        return

    state = State({"stackName": args.stack_name, "region": region, "account": account, "scope": args.scope,
                   "engine": args.engine, "identity": found["identity"],
                   "fromAddress": args.from_address, "fromHeader": from_header})
    state.set("startedAt", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    mailmanager, iam = clients["mailmanager"], clients["iam"]

    print(f"1. Rule set {taken['ruleSet']}")
    rule_set_id = mailmanager.create_rule_set(ClientToken=str(uuid.uuid4()), RuleSetName=taken["ruleSet"], Rules=[])["RuleSetId"]
    state.set("ruleSetId", rule_set_id)
    rule_set_arn = api.mail_manager("GetRuleSet", {"RuleSetId": rule_set_id})["RuleSetArn"]
    state.set("ruleSetArn", rule_set_arn)

    print(f"2. IAM role {taken['replyRole']}")
    identity_arn = f"arn:aws:ses:{region}:{account}:identity/{found['identity']}"
    configuration_set_arn = f"arn:aws:ses:{region}:{account}:configuration-set/{taken['configurationSet']}"
    reply_role = iam.create_role(RoleName=taken["replyRole"], AssumeRolePolicyDocument=json.dumps(trust_policy(account, rule_set_arn)),
                                 Description="SES Reply action: invoke the City Tours agent and send its answer.")["Role"]["Arn"]
    state.set("replyRole", taken["replyRole"])
    iam.put_role_policy(RoleName=taken["replyRole"], PolicyName="reply-action", PolicyDocument=json.dumps(reply_policy(
        outputs["RuntimeArn"], identity_arn, configuration_set_arn,
        harness_arn=outputs["HarnessArn"] if args.engine == "harness" else "")))

    print(f"3. Configuration set {taken['configurationSet']}, with message threading")
    api.sesv2("POST", "/v2/email/configuration-sets", configuration_set_request(
        taken["configurationSet"], rule_set_arn, args.reply_prefix, args.reply_name, outputs["ArchiveArn"]))
    state.set("configurationSet", taken["configurationSet"])
    threading = api.sesv2("GET", f"/v2/email/configuration-sets/{taken['configurationSet']}") \
        .get("TrackingOptions", {}).get("MessageThreading", {})
    if threading.get("Status") != "ENABLED":
        raise SetupError(f"The configuration set was created without message threading: {threading or 'none'}. "
                         "Is Autonomous Replies enabled for this account and Region? Run --teardown.")

    print("4. The rules: answer, archive")
    wait_for_role(iam, taken["replyRole"])
    write_rules(api, rule_set_id, rules(reply_role=reply_role, runtime_arn=outputs["RuntimeArn"], from_header=from_header,
                                        configuration_set=taken["configurationSet"], archive_id=outputs["ArchiveId"],
                                        engine=engine))

    if args.scope == "outbound-and-inbound":
        setup_inbound(args, clients, state, taken, rule_set_id)

    state.set("finishedAt", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    print(f"\nDone. Recorded in {STATE_FILE.name}. Send the newsletter with scripts/send_newsletter.py, which reads "
          f"the From address and configuration set {taken['configurationSet']} from there.")


def write_rules(api: SignedApi, rule_set_id: str, new_rules: list[dict]) -> None:
    """Replaces every rule in the rule set, then prints the names it holds."""
    for attempt in range(4):
        try:
            api.mail_manager("UpdateRuleSet", {"RuleSetId": rule_set_id, "Rules": new_rules})
            break
        except SetupError as error:
            # A role that was just created can be refused until IAM has propagated it.
            if attempt == 3 or "role" not in str(error).lower():
                raise
            time.sleep(15)
    saved = [rule["Name"] for rule in api.mail_manager("GetRuleSet", {"RuleSetId": rule_set_id}).get("Rules", [])]
    print(f"   {', '.join(saved)}")


def update_rules(session, clients, region: str, engine_name: str | None = None) -> None:
    """Rewrites the recorded rule set's rules with this script's. With engine_name, switches the Reply action's
    engine, and the role's permission with it."""
    from botocore.exceptions import ClientError

    state = State(load_state())
    if not state.data:
        raise SetupError(f"There is no {STATE_FILE.name}: run the setup first.")
    if state.get("region") != region:
        raise SetupError(f"{STATE_FILE.name} is for {state.get('region')}. Set AWS_DEFAULT_REGION={state.get('region')}.")
    outputs = stack_outputs(clients["cloudformation"], state.get("stackName"))
    problem = recorded_from_problem(state.get("fromAddress", ""), outputs)
    if problem:
        raise SetupError(f"Nothing was changed: {problem}")
    api = SignedApi(session, region)
    previous = state.get("engine", "runtime")
    engine_name = engine_name or previous
    account = state.get("account")
    require_engine(engine_name, outputs, state.get("stackName"), api, account)
    reply_role = clients["iam"].get_role(RoleName=state.get("replyRole"))["Role"]["Arn"]
    # Before the rules, so the role can invoke the new engine when the first email arrives.
    identity = state.get("identity") or from_domain_of(state.get("fromAddress"))
    clients["iam"].put_role_policy(RoleName=state.get("replyRole"), PolicyName="reply-action",
                                   PolicyDocument=json.dumps(reply_policy(
                                       outputs["RuntimeArn"], f"arn:aws:ses:{region}:{account}:identity/{identity}",
                                       f"arn:aws:ses:{region}:{account}:configuration-set/{state.get('configurationSet')}",
                                       harness_arn=outputs["HarnessArn"] if engine_name == "harness" else "")))
    if engine_name != previous:
        print(f"Engine: {previous} -> {engine_name}")
        wait_for_role(clients["iam"], state.get("replyRole"))
    print(f"Rule set {state.get('ruleSetId')}:")
    write_rules(api, state.get("ruleSetId"), rules(
        reply_role=reply_role, runtime_arn=outputs["RuntimeArn"], from_header=state.get("fromHeader"),
        configuration_set=state.get("configurationSet"), archive_id=outputs["ArchiveId"],
        engine=engine_config(engine_name, outputs)))
    state.set("engine", engine_name)
    # From a setup made when people were reached through SNS topics.
    for subscription in state.get("subscriptions", []):
        try:
            clients["sns"].unsubscribe(SubscriptionArn=subscription)
        except ClientError as error:
            if error_code(error) not in ("NotFoundException", "InvalidParameter"):
                raise
        print(f"Removed subscription {subscription.split(':')[-1]}")
    state.data.pop("subscriptions", None)
    if state.get("notifyRole"):
        for call, kwargs in ((clients["iam"].delete_role_policy, {"PolicyName": "notify-action"}), (clients["iam"].delete_role, {})):
            try:
                call(RoleName=state.get("notifyRole"), **kwargs)
            except ClientError as error:
                if error_code(error) != "NoSuchEntity":
                    raise
        print(f"Removed IAM role {state.get('notifyRole')}")
        state.data.pop("notifyRole")
    state.set("rulesUpdatedAt", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))


def setup_inbound(args, clients, state: State, taken: dict, rule_set_id: str) -> None:
    mailmanager = clients["mailmanager"]
    domain = args.receiving_domain.lower().rstrip(".")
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
        print(f"   MX record {domain} -> {record}, in Route 53")
    else:
        print(f"   Add this DNS record, then email any address at {domain}:\n     {domain}  MX  {record}")


# -- Teardown --------------------------------------------------------------------------------

def teardown(clients) -> None:
    from botocore.exceptions import ClientError

    state = load_state()
    if not state:
        raise SetupError(f"There is no {STATE_FILE.name}, so this script created nothing to remove.")
    region = clients["sts"].meta.region_name
    if state.get("region") != region:
        raise SetupError(f"{STATE_FILE.name} is for {state.get('region')}. Set AWS_DEFAULT_REGION={state.get('region')}, "
                         f"which boto3 reads, and run it again. Set AWS_REGION={state.get('region')} too for npx cdk destroy.")
    gone = ("NotFoundException", "ResourceNotFoundException", "NoSuchEntity", "InvalidChangeBatch")

    def attempt(label: str, call, *args, also_gone=(), **kwargs) -> None:
        try:
            call(*args, **kwargs)
            print(f"Removed {label}")
        except ClientError as error:
            if error_code(error) not in gone + also_gone:
                raise
            print(f"Already gone: {label}")

    # Subscriptions and the notify role come only from a setup made before people were
    # reached by email from the runtime.
    for subscription in state.get("subscriptions", []):
        # A subscription nobody confirmed cannot be removed; SNS deletes it after three days.
        attempt(f"subscription {subscription}", clients["sns"].unsubscribe, SubscriptionArn=subscription,
                also_gone=("InvalidParameter",))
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
        # The rule set and traffic policy can be removed once nothing uses them.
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
    for key, policy in (("replyRole", "reply-action"), ("notifyRole", "notify-action")):
        if state.get(key):
            attempt(f"policy {policy}", clients["iam"].delete_role_policy, RoleName=state[key], PolicyName=policy)
            attempt(f"IAM role {state[key]}", clients["iam"].delete_role, RoleName=state[key])
    STATE_FILE.unlink()
    print(f"Removed {STATE_FILE.name}. The stack is unchanged: npx cdk destroy removes it.")


# -- Command line ----------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--stack-name", default="CityTours")
    parser.add_argument("--scope", choices=SCOPES, default="outbound")
    parser.add_argument("--engine", choices=ENGINES,
                        help="The Reply action's engine: runtime (the default for setup), or harness. "
                             "With --update-rules, switches the engine; without it, keeps the recorded one.")
    parser.add_argument("--from", dest="from_address",
                        help="The address the agent answers from, without a display name (that is --from-name). "
                             "It, its domain or a parent domain must be a verified SES identity. Defaults to "
                             "the stack's fromAddress, and must be the same address.")
    parser.add_argument("--from-name", default="AnyCompany City Tours", help="The display name the answers come from.")
    parser.add_argument("--reply-prefix", default="city-tours", help="The start of each Reply-To address, before a token SES adds.")
    parser.add_argument("--reply-name", default="AnyCompany City Tours", help="The Reply-To display name.")
    parser.add_argument("--name", default="city-tours", help="The start of each resource name.")
    parser.add_argument("--receiving-domain", help="outbound-and-inbound: the domain new email is sent to, such as tours.example.com.")
    parser.add_argument("--hosted-zone-id", help="outbound-and-inbound: the Route 53 zone to add the MX record to.")
    parser.add_argument("--dry-run", action="store_true", help="Run the checks and print the rules. Create nothing.")
    parser.add_argument("--update-rules", action="store_true",
                        help=f"Rewrite the rules of the rule set {STATE_FILE.name} records with this script's.")
    parser.add_argument("--teardown", action="store_true", help=f"Remove what {STATE_FILE.name} records.")
    args = parser.parse_args()

    import boto3

    session = boto3.Session()
    region = session.region_name
    if not region:
        parser.error("Set AWS_DEFAULT_REGION to the Region of the stack: boto3 doesn't read AWS_REGION.")
    clients = {name: session.client(name) for name in
               ("sts", "cloudformation", "sesv2", "mailmanager", "iam", "route53", "sns")}
    try:
        if args.teardown:
            teardown(clients)
            return
        if args.update_rules:
            update_rules(session, clients, region, args.engine)
            return
        if not args.from_address:
            args.from_address = stack_from_address(clients["cloudformation"], args.stack_name)
            if args.from_address:
                print(f"From address: {args.from_address}, the stack's fromAddress.")
        if not args.from_address or not from_domain_of(args.from_address):
            parser.error("--from is required when the stack has no fromAddress: the address the agent answers from.")
        if STATE_FILE.exists():
            raise SetupError(f"{STATE_FILE.name} already records a setup. Run --teardown first, or remove the file "
                             "if you removed its resources yourself.")
        args.engine = args.engine or "runtime"
        setup(args, session, clients, region)
    except SetupError as error:
        sys.exit(f"Stopped: {error}")


if __name__ == "__main__":
    main()
