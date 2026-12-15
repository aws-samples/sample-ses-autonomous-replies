#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Ask for the deployment's settings, check them, and write deployment/cdk.context.json.

For a person, from the Speedy_Delivery_sample folder:
    python scripts/configure.py                 # asks each question, then shows the file before writing it

For an AI coding agent, which asks the person and passes the answers on:
    python scripts/configure.py --questions     # every question as JSON: what it's for, an example, the rules
    python scripts/configure.py --no-input --dry-run --set companyName="AnyCompany Speedy Delivery" --set ...
    python scripts/configure.py --no-input --set ...        # the same, and writes the file

Each answer is checked with the rules the CDK app applies when it deploys (deployment/infra/settings.py).
Then, unless --offline, the script reads the account, read only: the CDK bootstrap, SES's sending and
sandbox state, the SES identity, whether SES may send to the test addresses and the call-centre address,
the models' inference profiles, and the Route 53 zone for the receiving subdomain. It creates nothing
and sends nothing.

The answers already in deployment/cdk.context.json are the defaults, so running it again edits them.
That file is also the CDK's cache of context lookups: the script changes only the settings' keys.
git ignores it. Keep it out of commits: it holds your addresses.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import pathlib
import sys
import textwrap
from dataclasses import dataclass

ROOT = pathlib.Path(__file__).resolve().parent.parent
CONTEXT_FILE = ROOT / "deployment" / "cdk.context.json"
CDK_FILE = ROOT / "deployment" / "cdk.json"
ORDERS_FILE = ROOT / "source" / "agent-code" / "orders.json"
# The sample customers the by-email test plan (source/test/email-test-plan.html) writes as.
TEST_PLAN_CUSTOMERS = ["ana@example.com", "carla@example.com", "dev@example.com", "emma@example.com",
                       "hana@example.com", "tom@example.com"]


def _load_settings():
    """deployment/infra/settings.py, without importing the CDK, which deployment/infra/__init__.py does."""
    spec = importlib.util.spec_from_file_location("deployment_settings", ROOT / "deployment" / "infra" / "settings.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


settings = _load_settings()


@dataclass(frozen=True)
class Question:
    key: str
    attribute: str      # the field of settings.Settings that holds the value
    ask: str
    why: str
    example: object
    rules: str
    required: bool = True
    when: str = ""      # empty: always asked
    advanced: bool = False  # not asked in a terminal; set with --set


QUESTIONS = [
    Question("stackName", "stack_name", "What should the CloudFormation stack be called?",
             "The stack's name, and the start of the AgentCore runtime's name. The other scripts find the stack by "
             "it. Keep the default unless the sample is already deployed in this account and Region.",
             "SpeedyDelivery", "A letter, then up to 63 letters, digits or hyphens.", required=False),
    Question("companyName", "company_name", "Which company do the answers come from?",
             "Every answer is signed with it, and its text ends with the AI notice: \"This message was generated and "
             "sent by an AI assistant on behalf of <companyName>.\" It's also the name the answers are sent from.",
             "AnyCompany Speedy Delivery",
             "1 to 64 characters, without quotes, backslashes or any of , ; : @ ( ) [ ] < >."),
    Question("sesIdentity", "ses_identity", "Which SES domain identity are the answers sent from?",
             "The answers come from the support address, on a subdomain of this domain, and are signed with its "
             "DKIM key. Replies to them come back through its custom MAIL FROM domain.",
             "example.com", "A domain, not an address. Verified in SES in this Region, with DKIM and a custom "
             "MAIL FROM domain set up."),
    Question("supportAddress", "support_address", "Which address will customers write to?",
             "Customers send new emails to it, and every answer comes from it. Its domain is the receiving "
             "subdomain: setup_ses.py points that subdomain's MX record at a Mail Manager ingress point, so the "
             "subdomain must receive no other mail.",
             "help@help.example.com", "On a subdomain of sesIdentity that has no DNS records yet and isn't the "
             "MAIL FROM domain."),
    Question("connectInstanceArn", "connect_instance_arn",
             "Which Amazon Connect instance gets the emails that need a person, if any?",
             "Leave it empty to use a team mailbox instead. With an instance, each email that needs a person "
             "becomes an email contact there, from the customer, "
             "so an agent's reply reaches the customer. `aws connect list-instances`, in the instance's account "
             "and Region, shows its ARN.",
             "arn:aws:connect:us-east-1:444455556666:instance/11111111-2222-3333-4444-555555555555",
             "The instance's ARN. It may be in another account and Region. It needs email turned on: an email "
             "address with an inbound flow that routes to a queue.", required=False),
    Question("connectRoleArn", "connect_role_arn",
             "Which role in the Amazon Connect instance's account does the runtime assume?",
             "The runtime assumes it to start contacts in the instance's account. setup_connect.py creates it after "
             "the deploy. Set it now, so the stack lets the runtime assume it.",
             "arn:aws:iam::444455556666:role/SpeedyDelivery-connect-handover",
             "An IAM role ARN in the instance's account. The name is yours to choose.", required=False,
             when="connectInstanceArn is in another account than the stack's"),
    Question("connectFlowId", "connect_flow_id",
             "Which Amazon Connect flow do the contacts start in?",
             "The flow scripts/setup_connect.py creates. It opens a guide that shows the agent why the email needs "
             "a person, the order, the summary and the conversation so far, then passes the contact to the email "
             "address's own flow. Without it, the contact starts in the address's flow, and the agent sees only the "
             "customer's email.",
             "11111111-2222-3333-4444-555555555555",
             "The flow's ID, which setup_connect.py prints. It needs connectInstanceArn.", required=False,
             when="after scripts/setup_connect.py prints it", advanced=True),
    Question("callCentreAddress", "call_centre_address", "Where do the emails that need a person go?",
             "With Amazon Connect, it's the instance's email address, such as support@<instance alias>.email."
             "connect.aws: the runtime starts each contact to it. `aws connect search-email-addresses` lists them. "
             "Without Connect, it's a team mailbox: the runtime emails it a handover with the customer as "
             "Reply-To, so the team's reply reaches the customer.",
             "team@example.com", "One address, and never one you'll send test emails from: the engine never "
             "answers it. Without Connect, in the SES sandbox, it must be verified."),
    Question("alertAddress", "alert_address", "Which mailbox gets the alerts about the emails nobody answers?",
             "A person on the team reads it. It gets an alarm when SES skips an unauthenticated sender, the Reply "
             "action fails or a handover to a person fails, the headers of an email too large to answer, and the "
             "answers' bounces and complaints. "
             "The deploy emails it a link to confirm the alerts, which someone has to follow.",
             "support-team@example.com", "Not on the support address's domain, where the engine would get the "
             "alerts, and not the Amazon Connect address."),
    Question("customerAliases", "customer_aliases",
             "Which addresses will you send test emails from, and which sample customers does each stand for?",
             "The sample's orders belong to fictional customers in source/agent-code/orders.json, such as "
             "ana@example.com. An email from a test address finds the orders of the customers it stands for. "
             "Without one, every test email gets asked which order it's about. The by-email test plan writes as "
             "ana, carla, dev, emma, hana and tom.",
             {"you@example.org": TEST_PLAN_CUSTOMERS},
             "Each test address is your own, at a domain that passes DMARC, as most mail providers' do, and isn't "
             "the support or call-centre address. \"*\" stands for every sample customer. In the SES sandbox, each "
             "test address must be verified.", required=False),
    Question("smallModelId", "small_model_id", "Which inference profile runs the small steps?",
             "The small steps classify the email, check its text, redact personal details and name the missing item.",
             "eu.anthropic.claude-haiku-5-5", "An Amazon Bedrock inference profile ID in this Region, starting with "
             "us., eu., apac., jp., au. or global. The account needs access to the model.", required=False),
    Question("largeModelId", "large_model_id", "Which inference profile writes the summary and the answer?",
             "The large model writes the summary for the person and the answer to the customer.",
             "eu.anthropic.claude-opus-4-5-20251101-v1:0", "An Amazon Bedrock inference profile ID in this Region, "
             "as for smallModelId.", required=False),
    Question("smallModelThinking", "small_model_thinking", "Is thinking off on the small model?",
             "off turns thinking off on the small model; default leaves it as the model sets it.",
             "off", "off or default.", required=False, advanced=True),
    Question("requireDmarc", "require_dmarc", "Does the engine answer only senders whose domain passed DMARC?",
             "false sends senders whose domain didn't pass DMARC an acknowledgement and hands them to a person, "
             "instead of handing them over with no answer. The AI never uses their orders. Leave it on outside "
             "tests: DMARC is what shows that an email came from the domain it says.",
             True, "true or false.", required=False, advanced=True),
]
BY_KEY = {question.key: question for question in QUESTIONS}


# -- The answers and their checks ------------------------------------------------------------------

def relative(path: pathlib.Path) -> str:
    return str(path.relative_to(ROOT))


def read_context() -> dict:
    try:
        value = json.loads(CONTEXT_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError) as error:
        raise SystemExit(f"Could not read {relative(CONTEXT_FILE)}: {error}") from None
    if not isinstance(value, dict):
        raise SystemExit(f"{relative(CONTEXT_FILE)} must hold a JSON object.")
    return value


def sample_customers() -> set[str]:
    return {order["customer"].lower() for order in json.loads(ORDERS_FILE.read_text(encoding="utf-8"))["orders"]}


def check(answers: dict, region: str, account: str):
    """The deploy's checks, and that each customer a test address stands for is a sample customer.
    Returns the settings, or None, and the problems, each starting with its setting's name."""
    found, problems = settings.read(answers.get, region=region, account=account)
    aliases = answers.get("customerAliases")
    if isinstance(aliases, dict):
        known = sample_customers()
        for address, customers in aliases.items():
            for customer in [customers] if isinstance(customers, str) else customers if isinstance(customers, list) else []:
                if isinstance(customer, str) and customer != "*" and customer.strip().lower() not in known:
                    problems.append(f"customerAliases {customer!r} isn't one of the sample customers in "
                                    f"{relative(ORDERS_FILE)}, so {address} would find none of its orders.")
                    found = None
    return found, problems


def key_of(problem: str) -> str:
    return problem.split(" ", 1)[0] if problem.split(" ", 1)[0] in BY_KEY else ""


def required_keys(region: str) -> set[str]:
    keys = {question.key for question in QUESTIONS if question.required}
    if settings.default_model_ids(region)[0] is None:
        keys |= {"smallModelId", "largeModelId"}  # no default for a Region without a known profile prefix
    return keys


def implicit_default(key: str, region: str):
    """The value the deploy uses when the setting isn't in the file."""
    small, large = settings.default_model_ids(region)
    return {"stackName": settings.DEFAULT_STACK, "smallModelId": small, "largeModelId": large,
            "smallModelThinking": "off", "requireDmarc": True, "customerAliases": {}}.get(key)


def other_account(answers: dict, account: str) -> bool:
    found = settings.CONNECT_INSTANCE.match(str(answers.get("connectInstanceArn") or ""))
    return bool(found and found.group(2) != account)


def suggestion(key: str, answers: dict):
    """A value offered in a terminal when the file has none. Never used without the person's Enter."""
    if key == "supportAddress" and settings.is_domain(str(answers.get("sesIdentity") or "")):
        return f"help@help.{answers['sesIdentity']}"
    if key == "connectRoleArn":
        found = settings.CONNECT_INSTANCE.match(str(answers.get("connectInstanceArn") or ""))
        if found:
            return f"arn:aws:iam::{found.group(2)}:role/{answers.get('stackName') or settings.DEFAULT_STACK}-connect-handover"
    return None


def apply_sets(answers: dict, items: list[str]) -> dict:
    """--set KEY=VALUE answers on top of the file's. An empty VALUE removes the setting."""
    answers = dict(answers)
    for item in items:
        key, sep, value = item.partition("=")
        key, value = key.strip(), value.strip()
        if not sep or key not in BY_KEY:
            raise ValueError(f"--set {item!r}: use KEY=VALUE, with KEY one of {', '.join(BY_KEY)}.")
        if not value:
            answers.pop(key, None)
        elif key == "customerAliases":
            try:
                answers[key] = json.loads(value)
            except json.JSONDecodeError:
                answers[key] = value  # the deploy's check reports it
        elif key == "requireDmarc":
            if value.lower() not in ("true", "false"):
                raise ValueError("--set requireDmarc must be true or false.")
            answers[key] = value.lower() == "true"
        else:
            answers[key] = value
    return answers


def show(value) -> str:
    return json.dumps(value) if isinstance(value, (dict, list, bool)) else str(value)


# -- Asking in a terminal ----------------------------------------------------------------------------

def wrapped(label: str, text: str) -> str:
    return textwrap.fill(f"{label}{text}", width=100, initial_indent="  ", subsequent_indent="  " + " " * len(label),
                         break_on_hyphens=False)


def ask_one(question: Question, answers: dict, region: str, account: str) -> None:
    """Asks until the answer passes the deploy's checks for this setting."""
    print(f"\n{question.key}: {question.ask}")
    print(wrapped("", question.why))
    print(wrapped("Example: ", show(question.example)))
    print(wrapped("Rules: ", question.rules))
    before = answers.get(question.key)
    while True:
        current = answers.get(question.key)
        offered = current if current not in (None, "") else suggestion(question.key, answers)
        default = implicit_default(question.key, region)
        hint = f"[{show(offered)}]" if offered not in (None, "") else (
            f"[default: {show(default)}]" if default not in (None, "", {}) else "")
        if question.key == "customerAliases":
            value = ask_aliases(hint, offered)
        else:
            raw = input(f"{question.key} {hint}: " if hint else f"{question.key}: ").strip()
            value = offered if raw == "" else raw
        if value in (None, "", "none"):
            if question.key in required_keys(region):
                print("  This one is needed.")
                continue
            answers.pop(question.key, None)
        else:
            answers[question.key] = value
        _found, problems = check(answers, region, account)
        mine = [problem for problem in problems if key_of(problem) == question.key]
        if not mine:
            return
        for problem in mine:
            print(wrapped("Problem: ", problem))
        # Offer the value from before again, not the one just refused.
        if before is None:
            answers.pop(question.key, None)
        else:
            answers[question.key] = before


def ask_aliases(hint: str, offered):
    raw = input(f"Test addresses, separated by commas, or a JSON object{' ' + hint if hint else ''}: ").strip()
    if raw == "":
        return offered
    if raw == "none" or raw.startswith("{"):
        try:
            return json.loads(raw) if raw.startswith("{") else raw
        except json.JSONDecodeError:
            return raw
    addresses = [address.strip() for address in raw.split(",") if address.strip()]
    stands_for = input("Sample customers each stands for, separated by commas, or * for all "
                       "[the six the test plan uses]: ").strip()
    customers = TEST_PLAN_CUSTOMERS if stands_for == "" else (
        "*" if stands_for == "*" else [c.strip() for c in stands_for.split(",") if c.strip()])
    return {address: customers for address in addresses}


def interview(answers: dict, region: str, account: str) -> dict:
    answers = dict(answers)
    print("Each question says what the setting is for, with an example. Press Enter to keep the value in "
          "brackets, or type none to remove an optional one. Each answer is checked as you go, with the rules "
          "the deploy applies.")
    for question in QUESTIONS:
        if question.advanced or (question.key == "connectRoleArn" and not other_account(answers, account)
                                 and not answers.get("connectRoleArn")):
            continue
        ask_one(question, answers, region, account)
    # A later answer can make an earlier one wrong, such as an alert address on a support domain changed after it.
    while True:
        _found, problems = check(answers, region, account)
        keys = list(dict.fromkeys(key_of(problem) for problem in problems))
        if not problems or "" in keys:
            return answers
        for key in keys:
            ask_one(BY_KEY[key], answers, region, account)


# -- Reading the account, read only ------------------------------------------------------------------

def error_code(error: Exception) -> str:
    response = getattr(error, "response", None)
    return (response or {}).get("Error", {}).get("Code") or type(error).__name__


def connect(profile: str | None, region: str):
    try:
        import boto3
        from botocore.exceptions import BotoCoreError, ClientError
    except ImportError:
        raise SystemExit("boto3 isn't installed. Follow step 1 of Deploy in the README, or pass --offline with "
                         "--account to check the settings without AWS.") from None
    try:
        session = boto3.Session(profile_name=profile, region_name=region)
        identity = session.client("sts").get_caller_identity()
    except (BotoCoreError, ClientError) as error:
        raise SystemExit(f"Could not read the account: {error_code(error)}. Refresh the credentials and run it "
                         "again, or pass --offline with --account to check the settings without AWS.") from None
    return session, identity["Account"], identity["Arn"]


def identity_state(sesv2, name: str):
    """The SES identity's GetEmailIdentity response, or None if there is no such identity."""
    try:
        return sesv2.get_email_identity(EmailIdentity=name)
    except Exception as error:  # botocore's ClientError, or a fake's in the tests
        if error_code(error) == "NotFoundException":
            return None
        raise


def hosted_zone(route53, domain: str):
    """The public Route 53 zone in this account that holds the domain, nearest first: (id, name), or None."""
    labels = domain.split(".")
    for start in range(len(labels) - 1):
        name = ".".join(labels[start:])
        for zone in route53.list_hosted_zones_by_name(DNSName=name, MaxItems="5").get("HostedZones", []):
            if zone["Name"].rstrip(".") == name and not zone.get("Config", {}).get("PrivateZone"):
                return zone["Id"].rsplit("/", 1)[-1], name
    return None


def account_checks(session, found, region: str) -> tuple[list[tuple[str, str]], dict]:
    """Each check as (status, text), the status being ok, note or to do, and what the next steps need: the
    hosted zone's ID."""
    results, facts = [], {}

    def attempt(label: str, run) -> None:
        try:
            run()
        except Exception as error:  # report it and go on: the other checks don't depend on this one
            results.append(("note", f"Couldn't read {label}: {error_code(error)}."))

    def bootstrap():
        try:
            session.client("cloudformation").describe_stacks(StackName="CDKToolkit")
            results.append(("ok", f"The CDK is bootstrapped in {region}."))
        except Exception as error:
            if error_code(error) != "ValidationError":
                raise
            results.append(("to do", f"The CDK isn't bootstrapped in {region}: run npx cdk bootstrap in deployment/ "
                                     "before the deploy."))

    sesv2 = session.client("sesv2")
    sandbox = []

    def ses_account():
        state = sesv2.get_account()
        if not state.get("SendingEnabled"):
            results.append(("to do", f"Sending is turned off in SES in {region}."))
        if state.get("EnforcementStatus") not in (None, "HEALTHY"):
            results.append(("to do", f"The SES account's enforcement status in {region} is "
                                     f"{state['EnforcementStatus']}, not HEALTHY."))
        if state.get("ProductionAccessEnabled"):
            results.append(("ok", f"SES has production access in {region}."))
            return
        sandbox.append(True)
        per_day = state.get("SendQuota", {}).get("Max24HourSend")
        results.append(("note", f"SES is in the sandbox in {region}"
                                + (f", with a quota of {per_day:g} emails a day" if per_day is not None else "")
                                + ". It sends only to (1) an address verified as its own identity, (2) the SES "
                                  "mailbox simulator, or (3) any address at a verified domain. Production access "
                                  "lifts that: https://docs.aws.amazon.com/ses/latest/dg/request-production-access.html"))

    def identity():
        state = identity_state(sesv2, found.ses_identity)
        if state is None:
            results.append(("to do", f"{found.ses_identity} isn't an SES identity in {region}. AGENTS.md, \"SES in the "
                                     "target Region\", says how to set it up."))
            return
        mail_from = state.get("MailFromAttributes", {})
        mail_from_domain = mail_from.get("MailFromDomain", "").lower()
        missing = []
        if not state.get("VerifiedForSendingStatus"):
            missing.append("it isn't verified for sending")
        if state.get("DkimAttributes", {}).get("Status") != "SUCCESS":
            missing.append(f"DKIM is {state.get('DkimAttributes', {}).get('Status') or 'not set up'}")
        if not mail_from_domain:
            missing.append("it has no custom MAIL FROM domain, so the answers' Reply-To addresses would be on "
                           "amazonses.com")
        elif mail_from.get("MailFromDomainStatus") != "SUCCESS":
            missing.append(f"its MAIL FROM domain {mail_from_domain} is {mail_from.get('MailFromDomainStatus')}")
        if missing:
            results.append(("to do", f"{found.ses_identity}: {'; '.join(missing)}. AGENTS.md, \"SES in the target "
                                     "Region\", says what to do."))
        else:
            results.append(("ok", f"{found.ses_identity} is verified, with DKIM and the MAIL FROM domain "
                                  f"{mail_from_domain}."))
        if mail_from_domain and found.support_address.split("@", 1)[1] == mail_from_domain:
            results.append(("to do", f"supportAddress is on the MAIL FROM domain {mail_from_domain}, where SES needs "
                                     "its own MX record. Choose another subdomain."))

    def may_receive(address: str):
        for name in (address, address.split("@", 1)[1]):
            state = identity_state(sesv2, name)
            if state and state.get("VerifiedForSendingStatus"):
                return True
        return False

    def recipients():
        if not sandbox:
            return
        addresses = list(found.customer_aliases)
        if not found.connect_instance_arn:
            addresses.append(found.call_centre_address)  # the handover email
        for address in addresses:
            if may_receive(address):
                results.append(("ok", f"In the sandbox, SES may send to {address}: it or its domain is verified."))
            else:
                results.append(("to do", f"In the sandbox, SES won't send to {address}: neither it nor its domain is "
                                         f"a verified identity in {region}. `aws sesv2 create-email-identity "
                                         f"--email-identity {address}` sends it a verification email."))

    def models():
        bedrock, profiles, token = session.client("bedrock"), {}, None
        while True:
            page = bedrock.list_inference_profiles(**({"nextToken": token} if token else {}))
            profiles.update({p["inferenceProfileId"]: p.get("status") for p in page.get("inferenceProfileSummaries", [])})
            token = page.get("nextToken")
            if not token:
                break
        for key, model in (("smallModelId", found.small_model_id), ("largeModelId", found.large_model_id)):
            if profiles.get(model) == "ACTIVE":
                results.append(("ok", f"{key} {model} is an active inference profile in {region}."))
            else:
                results.append(("to do", f"{key} {model} isn't an active inference profile in {region}. AGENTS.md, "
                                         "\"Choosing the models\", says how to choose another."))

    def zone():
        domain = found.support_address.split("@", 1)[1]
        held = hosted_zone(session.client("route53"), domain)
        if held:
            facts["zone"] = held[0]
            results.append(("ok", f"The Route 53 zone {held[1]} ({held[0]}) holds {domain}. setup_ses.py adds the MX "
                                  "record there with --hosted-zone-id."))
        else:
            results.append(("note", f"No public Route 53 zone in this account holds {domain}. setup_ses.py will "
                                    "print the MX record for you to add where the domain's DNS is."))

    attempt("the CDK bootstrap stack", bootstrap)
    attempt("the SES account", ses_account)
    attempt(f"the SES identity {found.ses_identity}", identity)
    attempt("the SES identities of the recipients", recipients)
    attempt("the inference profiles", models)
    attempt("the Route 53 zones", zone)
    return results, facts


def offline_notes(found) -> list[tuple[str, str]]:
    notes = []
    try:
        overridden = sorted(set(json.loads(CDK_FILE.read_text(encoding="utf-8")).get("context", {})) & set(BY_KEY))
    except (OSError, json.JSONDecodeError):
        overridden = []
    if overridden:
        notes.append(("to do", f"{relative(CDK_FILE)} sets {', '.join(overridden)}, which wins over "
                               f"{relative(CONTEXT_FILE)}. Remove {'them' if len(overridden) > 1 else 'it'} from there."))
    if not found.customer_aliases:
        notes.append(("note", "customerAliases is empty, so an email you send finds no orders and gets asked which "
                              "order it's about. Set it to test by email."))
    if found.connect_instance_arn:
        notes.append(("note", f"Agents' replies go through SES in the instance's account and Region, "
                              f"{found.connect_region}: that needs production access, or the test addresses verified "
                              "there. AGENTS.md, \"Amazon Connect\", lists the checks."))
    return notes


# -- Output ------------------------------------------------------------------------------------------

def questions_document(answers: dict, region: str) -> dict:
    required = required_keys(region)
    return {
        "file": relative(CONTEXT_FILE),
        "region": region or None,
        "questions": [{"key": q.key, "question": q.ask, "why": q.why, "example": q.example, "rules": q.rules,
                       "required": q.key in required, "askWhen": q.when or ("if the person wants to change it"
                                                                             if q.advanced else "always"),
                       "default": implicit_default(q.key, region), "current": answers.get(q.key)}
                      for q in QUESTIONS],
        "howToAnswer": "Ask the person the questions together, each with its why and example. Then run "
                       "python scripts/configure.py --no-input --dry-run --set KEY=VALUE for each answer, with "
                       "customerAliases as JSON, and again without --dry-run once it reports no problems. An empty "
                       "VALUE removes a setting.",
    }


def print_problems(problems: list[str]) -> None:
    print(f"The settings need attention. Nothing was written to {relative(CONTEXT_FILE)}:")
    for problem in problems:
        print(f"- {problem}")
        question = BY_KEY.get(key_of(problem))
        if question and " is missing" in problem:
            print(f"  Ask: {question.ask} Example: {show(question.example)}")


def print_settings(found, answers: dict) -> None:
    print(f"\nThe settings for {relative(CONTEXT_FILE)}:")
    for question in QUESTIONS:
        value = getattr(found, question.attribute)
        if value in ("", None):
            continue
        print(f"  {question.key:<20} {show(value)}{'' if question.key in answers else '  (default)'}")


def print_checks(results: list[tuple[str, str]]) -> None:
    if results:
        print("\nChecks, read only:")
    for status, text in results:
        print(textwrap.fill(text, width=110, initial_indent=f"  {status:<6} ", subsequent_indent=" " * 9,
                            break_on_hyphens=False))


def print_next_steps(found, profile: str | None, region: str, zone: str | None) -> None:
    profile_part = f"AWS_PROFILE={profile} " if profile else ""
    zone_part = f" --hosted-zone-id {zone}" if zone else " [--hosted-zone-id <zone>]"
    test_address = next(iter(found.customer_aliases), "<your test address>")
    steps = [
        f"export {profile_part}AWS_REGION={region} AWS_DEFAULT_REGION={region}\n"
        "   The CDK reads AWS_REGION and boto3 reads AWS_DEFAULT_REGION, so set both.",
        "(cd deployment && npx cdk deploy)\n"
        f"   It emails {found.alert_address} a link to confirm the alerts: follow it. Its AWS KMS key has a monthly fee.",
        f"python source/test/test_complaints.py --stack {found.stack_name}\n   Tests the runtime without email.",
        f"python scripts/setup_ses.py --dry-run{zone_part}, then without --dry-run\n"
        "   It creates an ingress point, which has a monthly fee. Add --admin-role-arn <ARN> for each other role that\n"
        "   will run the tests or the console.",
    ]
    if found.connect_role_arn:
        steps.append("python scripts/setup_connect.py --connect-profile <the instance account's profile> --dry-run, "
                     "then without --dry-run\n   It creates the role the runtime assumes in the instance's account.")
    steps.append(f"Test by email with source/test/email-test-plan.html: send from {test_address} to "
                 f"{found.support_address}.\n   Or first in the local console: python scripts/console.py"
                 + (f" --profile {profile}" if profile else "") + f" --region {region}\n"
                 "   To test by email again, python scripts/reset_tests.py deletes what the last run left.")
    print("\nNext, from the Speedy_Delivery_sample folder:")
    for number, step in enumerate(steps, 1):
        print(f"{number}. {step}")


def write_context(context: dict, answers: dict) -> None:
    """The settings first, in the questions' order, then the CDK's own keys as they were."""
    merged = {key: answers[key] for key in BY_KEY if key in answers}
    merged.update({key: value for key, value in context.items() if key not in BY_KEY})
    # Created readable by its owner only: it holds the person's addresses.
    descriptor = os.open(CONTEXT_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
        file.write(json.dumps(merged, indent=2) + "\n")


# -- Command line ------------------------------------------------------------------------------------

def is_region(text: str) -> bool:
    parts = text.split("-")
    return len(parts) >= 3 and all(part.isalnum() and part.islower() for part in parts[:-1]) and parts[-1].isdigit()


def resolve_region(args) -> str:
    """--region, then AWS_REGION, then AWS_DEFAULT_REGION, then the profile's Region."""
    for value in (args.region, os.environ.get("AWS_REGION"), os.environ.get("AWS_DEFAULT_REGION")):
        if value:
            return value.strip()
    try:
        import boto3
        from botocore.exceptions import BotoCoreError
        return boto3.Session(profile_name=args.profile).region_name or ""
    except (ImportError, BotoCoreError):
        return ""


def argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--questions", action="store_true",
                        help="Print every question as JSON, for an AI coding agent to ask the person, and exit.")
    parser.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                        help="An answer. Repeat for each. customerAliases is JSON. An empty VALUE removes the setting.")
    parser.add_argument("--no-input", action="store_true",
                        help="Ask nothing: use the --set answers and those in the file, and list what's missing.")
    parser.add_argument("--dry-run", action="store_true", help="Check the settings and print them. Write nothing.")
    parser.add_argument("--profile", help="The AWS profile of the account to deploy to. Default: AWS_PROFILE.")
    parser.add_argument("--region", help="The Region to deploy to. Default: AWS_REGION, AWS_DEFAULT_REGION, the profile's.")
    parser.add_argument("--offline", action="store_true", help="Don't read the account. Needs --account.")
    parser.add_argument("--account", help="The account to deploy to, for --offline. Without --offline, it must match "
                                          "the credentials' account.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = argument_parser()
    args = parser.parse_args(argv)
    context = read_context()
    answers = {key: context[key] for key in BY_KEY if key in context}
    region = resolve_region(args)
    if args.questions:
        print(json.dumps(questions_document(answers, region), indent=2))
        return 0
    try:
        answers = apply_sets(answers, args.set)
    except ValueError as error:
        parser.error(str(error))
    if not region:
        parser.error("No Region: pass --region, or set AWS_REGION and AWS_DEFAULT_REGION.")
    if not is_region(region):
        parser.error(f"{region!r} isn't a Region name, such as eu-west-3.")
    if not args.no_input and not sys.stdin.isatty():
        parser.error("Standard input isn't a terminal. An agent passes the answers with --no-input and --set; "
                     "--questions lists them.")

    session = None
    if args.offline:
        if not args.account:
            parser.error("--offline needs --account: some checks compare the settings with the stack's account.")
        account = args.account
        print(f"Account {account} in {region}, not read: --offline.")
    else:
        session, account, principal = connect(args.profile, region)
        if args.account and args.account != account:
            parser.error(f"--account is {args.account}, but the credentials are for {account}.")
        print(f"Account {account} in {region}, as {principal}.")

    try:
        if not args.no_input:
            answers = interview(answers, region, account)
        found, problems = check(answers, region, account)
        if problems:
            print_problems(problems)
            return 1
        print_settings(found, answers)
        results = offline_notes(found)
        facts = {}
        if session:
            checked, facts = account_checks(session, found, region)
            results = checked + results
        print_checks(results)
        if args.dry_run:
            print(f"\nDry run: wrote nothing. The settings {relative(CONTEXT_FILE)} would hold:")
            print(json.dumps({key: answers[key] for key in BY_KEY if key in answers}, indent=2))
            return 0
        if not args.no_input and input(f"\nWrite {relative(CONTEXT_FILE)}? [y/N]: ").strip().lower() not in ("y", "yes"):
            print("Wrote nothing.")
            return 0
    except (KeyboardInterrupt, EOFError):
        print("\nStopped. Wrote nothing.")
        return 130
    write_context(context, answers)
    print(f"\nWrote {relative(CONTEXT_FILE)}. git ignores it: keep it out of commits.")
    print_next_steps(found, args.profile or os.environ.get("AWS_PROFILE"), region, facts.get("zone"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
