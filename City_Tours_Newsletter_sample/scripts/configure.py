#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Ask for this deployment's settings, check them, and write them to cdk.context.json.

Usage, from the City_Tours_Newsletter_sample folder, before npx cdk deploy:
    python3 scripts/configure.py
    python3 scripts/configure.py --answers '{"scope": "outbound", "fromAddress": "city-tours@example.com"}'
    python3 scripts/configure.py --answers '...' --dry-run

Each question says what its setting is for, gives an example, and says where the answer goes. Press
Enter to take the value in brackets: the one cdk.context.json already has, or a suggestion. Type "none" to leave an optional
setting unset. The addresses are checked as npx cdk synth checks them, and cdk.context.json is
written only after you say yes. Keys it doesn't ask about, such as stackName, are kept.

--answers takes every answer at once, as a JSON object keyed by the question keys in QUESTIONS,
and asks nothing. A coding assistant that asked the questions in AGENTS.md passes the answers this
way, so they get the same checks. A key left out takes the value in brackets, as Enter does.
--dry-run checks the answers and writes nothing.

cdk.context.json is gitignored: the addresses in it stay out of the repository. The scope, the
receiving subdomain and the hosted zone aren't CDK settings but options of scripts/setup_ses.py,
and the readers' folder and the test address are for the commands of steps 7 and 11, so none of
them is written. The script prints those commands, with the others of steps 6 to 11 of "Deploy,
step by step" in the README.

The readers' files are checked with scripts/seed_data.py's own rules, in a folder outside the
repository, and the test address must be a newsletter subscriber in them.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import shlex
import sys
import textwrap
from dataclasses import dataclass
from typing import Callable

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import seed_data  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parent.parent
CONTEXT_FILE = ROOT / "cdk.context.json"
# The readers' files hold real addresses, so they must be outside the repository.
REPOSITORY = next((folder for folder in (ROOT, *ROOT.parents) if (folder / ".git").exists()), ROOT)
INBOUND = "outbound-and-inbound"
# Each readers' file, its tier, and the seed_data.py option that loads it.
READER_FILES = (("members.csv", "member", "--members"), ("newsletter_subscribers.csv", "subscriber", "--subscribers"),
                ("guests.csv", "guest", "--guests"))

# The check lib/city-tours-stack.ts makes of every address setting: the characters RFC 5322 allows
# unquoted before the @, and DNS labels after it, in 7-bit ASCII, as SES needs.
LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
BARE_ADDRESS = re.compile(rf"[\w!#$%&'*+/=?^`{{|}}~.-]+@(?:{LABEL}\.)+{LABEL}", re.ASCII)
DOMAIN = re.compile(rf"(?:{LABEL}\.)+{LABEL}", re.ASCII)
HOSTED_ZONE = re.compile(r"(?:/hostedzone/)?(Z[A-Z0-9]{1,32})")
MODEL_ID = re.compile(r"[A-Za-z0-9.:_-]+")
# The prefixes the stack removes from modelId to find the foundation model it grants.
MODEL_PREFIXES = ("us.", "eu.", "apac.", "global.", "jp.", "au.")


@dataclass(frozen=True)
class Question:
    key: str           # the --answers key, and the cdk.context.json key where there is one
    ask: str
    why: str           # what the setting is for
    example: str
    goes_to: str       # where the answer goes, in AGENTS.md's words
    kind: str = "address"
    required: bool = False
    inbound_only: bool = False
    choices: tuple[str, ...] = ()


QUESTIONS: tuple[Question, ...] = (
    Question("scope", "Should the agent also answer new email, not only replies?",
             "outbound answers replies to the newsletter and to the agent's answers. outbound-and-inbound also "
             "answers new email sent to any address at a receiving subdomain, through a Mail Manager ingress "
             "point, which has a monthly fee while it exists.",
             "outbound-and-inbound", "`setup_ses.py --scope`", kind="choice", required=True,
             choices=("outbound", INBOUND)),
    Question("receivingDomain", "Which subdomain receives the new email?",
             "A subdomain that receives no other email, because the ingress point's MX record takes all of its "
             "mail. It must not be the MAIL FROM domain, or a domain verified in SES itself.",
             "tours.example.com", "`setup_ses.py --receiving-domain`", kind="domain", required=True,
             inbound_only=True),
    Question("hostedZoneId", "Which Route 53 hosted zone holds that subdomain?",
             "setup_ses.py adds the subdomain's MX record there, after checking that the subdomain has no DNS "
             "records yet. Leave it unset to get the record printed, to add it yourself.",
             "Z0123456789ABCDEFGHIJ", "`setup_ses.py --hosted-zone-id`", kind="zone", inbound_only=True),
    Question("fromAddress", "Which address does the agent send from?",
             "The From of every answer, the newsletter and the issues readers ask for, and of the handover "
             "emails unless handoverFrom is set. It must be on a domain verified in SES, or a subdomain of one. "
             "With new email, use an address at the receiving subdomain: some mail apps reply to the From "
             "address, and those replies reach the agent only at that subdomain.",
             "city-tours@tours.example.com",
             "`fromAddress` in `cdk.context.json`, which `setup_ses.py` takes as `--from`", required=True),
    Question("teamEmail", "Who reads the emails the agent hands to a person?",
             "Where a reader who isn't a club member is handed over: for a private quote, a question no source "
             "answers, or an email the agent failed to answer. The handover's Reply-To is the reader. Without it, "
             "those readers are only logged.",
             "team@example.com", "`teamEmail` in `cdk.context.json`"),
    Question("conciergeEmail", "Who looks after club members who need a person?",
             "Where a club member is handed over. Leave it unset to send members to the team address.",
             "concierge@example.com", "`conciergeEmail` in `cdk.context.json`"),
    Question("handoverFrom", "Which address do the handover emails come from?",
             "Some mail apps reply to a handover's From address instead of its Reply-To, the reader. Use an "
             "address a person reads, on the verified domain or a subdomain of it, outside the receiving "
             "subdomain. Leave it unset to use the From address.",
             "agents@example.com", "`handoverFrom` in `cdk.context.json`"),
    Question("contactEmail", "Which address should readers write to when the agent can't answer itself?",
             "The fixed replies give it: when DMARC didn't pass, when the guardrail stopped the email, and when "
             "an answer failed. Use an address a person reads, outside the receiving subdomain. Without it, "
             "those replies give hello@example.com, which no one reads.",
             "help@example.com", "`contactEmail` in `cdk.context.json`"),
    Question("requestAddress", "Which address can anyone email to ask for a newsletter issue?",
             "An address at the receiving subdomain. The agent gives it to a reader who wants an issue sent to "
             "someone else, and sends an issue only to the address that asked. Leave it unset if no one should "
             "ask that way.",
             "newsletter@tours.example.com", "`requestAddress` in `cdk.context.json`", inbound_only=True),
    Question("modelId", "Which Amazon Bedrock model should the agent use?",
             "The inference profile ID of a Claude model that supports tool use through the Converse API. Leave "
             "it unset for Claude Haiku 5.5 in your Region's geography.",
             "eu.anthropic.claude-haiku-5-5", "`modelId` in `cdk.context.json`", kind="model"),
    Question("engine", "Which engine should answer the email: runtime or harness?",
             "runtime, the default, runs the agent's code on AgentCore Runtime. harness runs the same agent as "
             "AgentCore harness configuration, and suits short conversations only: from the 4th email of a "
             "conversation, the SES event is too big for its hooks, and every answer is a fixed reply. With the "
             "harness, the model also copies the AI notice into its answer, so the notice isn't guaranteed. The "
             "README's \"The harness option\" says what else differs.",
             "runtime", "`harness` in `cdk.context.json`, `true` for the harness, and `setup_ses.py --engine`",
             kind="choice", choices=("runtime", "harness")),
    Question("requireSenderAuth", "Should the agent answer only senders whose domain passed DMARC?",
             "true, the default: an email whose DMARC verdict isn't PASS gets a fixed reply. false: the agent "
             "answers those senders too, and its tools still act only for a PASS.",
             "true", "`requireSenderAuth` in `cdk.context.json`", kind="boolean"),
    Question("issueRequestsPerDay", "How many issues may readers ask for in a day, all of them together?",
             "The most issues the agent sends on request in a UTC day. Leave it unset for 50.",
             "50", "`issueRequestsPerDay` in `cdk.context.json`", kind="number"),
    Question("readersFolder", "Which folder holds the readers' CSV files?",
             "Who gets the newsletter and the perks: members.csv, newsletter_subscribers.csv and guests.csv, "
             "with a template of each in data/examples/. The files hold real addresses, so the folder must be "
             "outside the repository. Leave it unset to load the tours alone.",
             "~/city-tours-readers", "the `seed_data.py` command of step 7", kind="folder"),
    Question("testAddress", "Which address will you test with?",
             "Step 11 sends it the newsletter, and the email tests start from it. It must be in "
             "newsletter_subscribers.csv, not members.csv: the tests start as a subscriber and join the club by "
             "email. In the SES sandbox, verify it first.",
             "you@example.com", "the `send_newsletter.py --to` command of step 11"),
)
BY_KEY = {question.key: question for question in QUESTIONS}
# Questions whose answers go into cdk.context.json under their own key.
CONTEXT_KEYS = ("fromAddress", "teamEmail", "conciergeEmail", "handoverFrom", "contactEmail", "requestAddress",
                "modelId", "requireSenderAuth", "issueRequestsPerDay")


class Problem(ValueError):
    """An answer the deployment can't use, with the reason."""


def parse(question: Question, raw: str):
    """The value an answer gives, None for unset, or Problem."""
    text = raw.strip()
    if text.lower() in ("", "none"):
        if question.required:
            raise Problem("is needed.")
        return None
    if question.kind == "address":
        if not BARE_ADDRESS.fullmatch(text):
            raise Problem(f"\"{text}\" must be an email address alone, such as {question.example}.")
        return text
    if question.kind == "domain":
        domain = text.lower().rstrip(".")
        if not DOMAIN.fullmatch(domain):
            raise Problem(f"\"{text}\" must be a domain name, such as {question.example}.")
        return domain
    if question.kind == "zone":
        found = HOSTED_ZONE.fullmatch(text)
        if not found:
            raise Problem(f"\"{text}\" must be a Route 53 hosted zone ID, such as {question.example}.")
        return found.group(1)
    if question.kind == "choice":
        if text.lower() not in question.choices:
            raise Problem(f"\"{text}\" must be {' or '.join(question.choices)}.")
        return text.lower()
    if question.kind == "boolean":
        if text.lower() not in ("true", "false", "yes", "no"):
            raise Problem(f"\"{text}\" must be true or false.")
        return text.lower() in ("true", "yes")
    if question.kind == "number":
        if not text.isdigit() or int(text) < 1:
            raise Problem(f"\"{text}\" must be a whole number of at least 1, such as {question.example}.")
        return int(text)
    if question.kind == "folder":
        folder = pathlib.Path(text).expanduser().resolve()
        if not folder.is_dir():
            raise Problem(f"\"{text}\" must be a folder that exists, such as {question.example}.")
        if folder == REPOSITORY or REPOSITORY in folder.parents:
            raise Problem(f"\"{text}\" is inside the repository, and the files hold real addresses. Keep them in "
                          f"a folder outside it, such as {question.example}.")
        if not any((folder / name).is_file() for name, _tier, _option in READER_FILES):
            raise Problem(f"\"{text}\" has none of {', '.join(name for name, _tier, _option in READER_FILES)}. "
                          "data/examples/ has a template of each.")
        return str(folder)
    if question.kind == "model":
        if not MODEL_ID.fullmatch(text):
            raise Problem(f"\"{text}\" must be a model ID, such as {question.example}.")
        return text
    raise AssertionError(question.kind)


def shown(value) -> str:
    """A value as an answer to its question would give it."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def domain_of(address: str | None) -> str:
    return (address or "").rpartition("@")[2].lower()


def default_for(question: Question, values: dict, existing: dict) -> str:
    """The value in brackets: cdk.context.json's, else a suggestion from the answers so far."""
    receiving = values.get("receivingDomain")
    if question.key in CONTEXT_KEYS and existing.get(question.key) not in (None, ""):
        return shown(existing[question.key])
    if question.key == "engine":
        return "harness" if str(existing.get("harness", "false")).lower() == "true" else "runtime"
    if question.key == "scope":
        return INBOUND if existing.get("requestAddress") else ""
    if question.key == "receivingDomain":
        return domain_of(existing.get("requestAddress")) or domain_of(existing.get("fromAddress"))
    if question.key == "fromAddress" and receiving:
        return f"city-tours@{receiving}"
    if question.key == "contactEmail":
        return shown(values.get("teamEmail"))
    if question.key == "requestAddress" and receiving:
        return f"newsletter@{receiving}"
    if question.key == "requireSenderAuth":
        return "true"
    return ""


def collect(existing: dict, answer: Callable[[Question, str, int], str], on_problem=None) -> tuple[dict, list[str]]:
    """Every question's value. answer gives the raw text for a question and its default, "" for the
    default. With on_problem, a problem is reported to it and the question asked again; without it,
    the problem is returned."""
    values, problems = {}, []
    for number, question in enumerate(QUESTIONS, 1):
        if question.inbound_only and values.get("scope") != INBOUND:
            values[question.key] = None
            continue
        default = default_for(question, values, existing)
        while True:
            raw = answer(question, default, number)
            try:
                values[question.key] = parse(question, raw if raw.strip() else default)
                break
            except Problem as problem:
                if on_problem is None:
                    problems.append(f"{question.key} {problem}")
                    values[question.key] = None
                    break
                on_problem(question, problem)
    return values, problems


def check(values: dict) -> tuple[list[str], list[str]]:
    """Problems that stop the write, and notes, across the answers."""
    problems, notes = [], []
    receiving = values.get("receivingDomain")
    if values.get("scope") == INBOUND and receiving:
        request = values.get("requestAddress")
        if request and domain_of(request) != receiving:
            problems.append(f"requestAddress {request} must be at the receiving subdomain, {receiving}: "
                            "only email to that subdomain reaches the agent.")
        if values.get("fromAddress") and domain_of(values["fromAddress"]) != receiving:
            notes.append(f"fromAddress {values['fromAddress']} isn't at the receiving subdomain, {receiving}. Some "
                         "mail apps reply to the From address, and those replies go to its mailbox, not the agent. "
                         f"An address such as city-tours@{receiving} brings them to the agent.")
        for key in ("handoverFrom", "contactEmail", "teamEmail", "conciergeEmail"):
            if values.get(key) and domain_of(values[key]) == receiving:
                notes.append(f"{key} {values[key]} is at {receiving}, so email to it goes to the agent, not a person.")
        if not values.get("handoverFrom") and domain_of(values.get("fromAddress")) == receiving:
            notes.append("No handoverFrom: the handover emails come from the From address, at the receiving "
                         "subdomain, so a reply to their From goes to the agent, not the reader.")
    if not values.get("teamEmail") and not values.get("conciergeEmail"):
        notes.append("No team or concierge address: a reader who needs a person is only logged.")
    elif not values.get("teamEmail"):
        notes.append("No team address: only club members are handed over, and other readers are only logged.")
    if not values.get("contactEmail"):
        notes.append("No contactEmail: the fixed replies tell readers to write to hello@example.com.")
    problems += readers_problems(values, notes)
    model = values.get("modelId")
    if model and not model.startswith(MODEL_PREFIXES):
        notes.append(f"modelId {model} has none of the prefixes {', '.join(MODEL_PREFIXES)}. The stack grants the "
                     "foundation model it finds by removing one, so the grant won't match: see AGENTS.md, "
                     "\"Choosing the model\".")
    return problems, notes


def reader_files(folder: str | None) -> list[tuple[pathlib.Path, str, str]]:
    """The readers' files in the folder: each one's path, tier and seed_data.py option."""
    if not folder:
        return []
    return [(pathlib.Path(folder) / name, tier, option) for name, tier, option in READER_FILES
            if (pathlib.Path(folder) / name).is_file()]


def readers_problems(values: dict, notes: list[str]) -> list[str]:
    """The readers' files checked as seed_data.py checks them, and the test address's tier in them."""
    test = values.get("testAddress")
    files = reader_files(values.get("readersFolder"))
    if not files:
        notes.append("No readersFolder: step 7 loads the tours alone, and the newsletter has no one to go to.")
        if test:
            notes.append(f"testAddress {test} isn't checked without readersFolder. Put it in "
                         "newsletter_subscribers.csv before step 7.")
        return []
    try:
        readers, _notes = seed_data.merge_readers(*(seed_data.read_readers(path, tier) for path, tier, _option in files))
    except seed_data.BadReaders as error:
        return [f"readersFolder: {error} seed_data.py would stop at it."]
    if not test:
        return []
    tier = {reader["email"]: reader["tier"] for reader in readers}.get(test.lower())
    if tier == "subscriber":
        return []
    if tier == "member":
        return [f"testAddress {test} is in members.csv. The email tests start as a subscriber and join the club "
                "by email, and seed_data.py never moves a reader to a lower tier. Move it to "
                "newsletter_subscribers.csv."]
    where = "only in guests.csv" if tier == "guest" else "in none of the readers' files"
    return [f"testAddress {test} is {where}, so step 11 can't send it the newsletter. Add it to "
            f"newsletter_subscribers.csv as {test},<first name>."]


def updated_context(existing: dict, values: dict) -> dict:
    """cdk.context.json with the answers in it, and every key the questions don't cover kept."""
    context = dict(existing)
    for key in CONTEXT_KEYS:
        if values.get(key) is None:
            context.pop(key, None)
        else:
            context[key] = values[key]
    context["harness"] = values.get("engine") == "harness"
    return context


def next_steps(values: dict, context: dict) -> list[str]:
    """The commands of the README's steps 6 to 11 for these answers."""
    stack = ["--stack-name", str(context["stackName"])] if context.get("stackName") else []
    setup = ["python3", "scripts/setup_ses.py", "--scope", values["scope"], *stack]
    if values.get("receivingDomain"):
        setup += ["--receiving-domain", values["receivingDomain"]]
    if values.get("hostedZoneId"):
        setup += ["--hosted-zone-id", values["hostedZoneId"]]
    if values.get("engine") == "harness":
        setup += ["--engine", "harness"]
    command = shlex.join(setup)
    readers = [part for path, _tier, option in reader_files(values.get("readersFolder")) for part in (option, str(path))]
    seed = shlex.join(["python3", "scripts/seed_data.py", *stack, *readers])
    test = values.get("testAddress")
    send = shlex.join(["python3", "scripts/send_newsletter.py", *stack, "--to", test]) if test else (
        shlex.join(["python3", "scripts/send_newsletter.py", *stack]) + " --to <your test address>")
    return [
        "Next, from the City_Tours_Newsletter_sample folder (README, \"Deploy, step by step\"):",
        "  6. npx cdk bootstrap     # once for each account and Region",
        "     npx cdk deploy",
        f"  7. {seed} --dry-run",
        f"     {seed}",
        *([] if readers else ["     (the tours alone: no readersFolder)"]),
        f"  8. {shlex.join(['python3', 'scripts/upload_knowledge.py', *stack, 'knowledge/'])}",
        f"  9. {command} --dry-run",
        f"     {command}",
        "     setup_ses.py takes --from from the stack's fromAddress.",
        f" 10. {shlex.join(['python3', 'scripts/run_archive_check.py', *stack])}",
        f"     {shlex.join(['python3', 'scripts/run_guardrail_check.py', *stack])}",
        f" 11. {send}     # sends email",
        f"     {shlex.join(['python3', 'scripts/send_newsletter.py', *stack, '--issue', 'paris-02', '--publish-only'])}",
    ]


def summary(values: dict) -> list[str]:
    lines = ["The settings:"]
    for question in QUESTIONS:
        if question.inbound_only and values.get("scope") != INBOUND:
            continue
        value = shown(values.get(question.key))
        lines.append(f"  {question.key:<20} {value or '(unset)'}")
    return lines


def load_context(path: pathlib.Path) -> dict:
    if not path.exists():
        return {}
    try:
        found = json.loads(path.read_text("utf-8"))
    except json.JSONDecodeError as error:
        raise SystemExit(f"{path.name} isn't valid JSON ({error}). Fix or remove it, then run this again.")
    if not isinstance(found, dict):
        raise SystemExit(f"{path.name} must hold a JSON object.")
    return found


def write_context(path: pathlib.Path, context: dict) -> None:
    path.write_text(json.dumps(context, indent=2) + "\n", "utf-8")


def answers_from(text: str) -> dict:
    try:
        answers = json.loads(text)
    except json.JSONDecodeError as error:
        raise SystemExit(f"--answers isn't valid JSON: {error}")
    if not isinstance(answers, dict):
        raise SystemExit("--answers must be a JSON object, such as {\"scope\": \"outbound\"}.")
    unknown = sorted(set(answers) - set(BY_KEY))
    if unknown:
        raise SystemExit(f"--answers has keys no question has: {', '.join(unknown)}. "
                         f"The keys: {', '.join(BY_KEY)}.")
    return answers


def interactive_answer(prompt: Callable[[str], str], out: Callable[[str], None]):
    def answer(question: Question, default: str, number: int) -> str:
        out("")
        out(f"{number} of {len(QUESTIONS)}. {question.ask}")
        out(textwrap.fill(question.why, 100, initial_indent="   ", subsequent_indent="   "))
        out(f"   Example: {question.example}")
        out(f"   Goes to {question.goes_to.replace('`', '')}.")
        hint = f"Enter for {default}" if default else ("needed" if question.required else "Enter to leave it unset")
        return prompt(f"   [{hint}]: ")
    return answer


def main(argv=None, prompt: Callable[[str], str] = input, out: Callable[[str], None] = print) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--answers", help="Every answer as a JSON object, keyed by question key. Asks nothing.")
    parser.add_argument("--dry-run", action="store_true", help="Check the answers and write nothing.")
    parser.add_argument("--context-file", type=pathlib.Path, default=CONTEXT_FILE, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    existing = load_context(args.context_file)

    if args.answers is not None:
        given = answers_from(args.answers)
        values, problems = collect(existing, lambda question, default, number: (
            "none" if question.key in given and given[question.key] is None else
            shown(given[question.key]) if question.key in given else ""))
    else:
        out("City Tours settings. Each question says what its setting is for and where it goes:")
        out("cdk.context.json, which is gitignored, or a command printed for a later step. Press Enter")
        out("for the value in brackets, or type none to leave an optional setting unset.")
        try:
            values, problems = collect(existing, interactive_answer(prompt, out),
                                       on_problem=lambda question, problem: out(f"   {question.key} {problem}"))
        except (EOFError, KeyboardInterrupt):
            out("\nStopped. Nothing was written.")
            return 1

    found, notes = check(values)
    problems += found
    out("")
    for line in summary(values):
        out(line)
    for note in notes:
        out(f"Note: {note}")
    if problems:
        out("Nothing was written:")
        for problem in problems:
            out(f"  - {problem}")
        return 1
    context = updated_context(existing, values)
    if args.dry_run:
        out(f"Dry run: {args.context_file.name} was not written.")
        return 0
    if args.answers is None:
        try:
            if prompt(f"Write these to {args.context_file.name}? [y/N]: ").strip().lower() not in ("y", "yes"):
                out("Nothing was written.")
                return 1
        except (EOFError, KeyboardInterrupt):
            out("\nStopped. Nothing was written.")
            return 1
    write_context(args.context_file, context)
    out(f"Wrote {args.context_file.name}.")
    for line in next_steps(values, context):
        out(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
