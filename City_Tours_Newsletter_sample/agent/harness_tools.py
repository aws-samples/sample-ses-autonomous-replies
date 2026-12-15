# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""The City Tours tools for the AgentCore harness, served by AgentCore Gateway from one Lambda.

The harness runs the model loop that agent/main.py runs for the runtime. The Reply action sends it
the SES event as its user message and takes its final message as the response JSON. These tools
give the harness what the runtime's code does around its model:

- start_email: the reader, their tier, the date in each city, the conversation so far, the
  newsletter issue and the new text, as agent/main.py puts them in the runtime's prompt. For an
  email the guardrail stopped in the hook, only the fixed reply, as the runtime sends.
- the tools of agent/tours.py, which apply the tier as they do for the runtime.
- finish_reply: the response the Reply action expects, built in code by inbound.complete_turn,
  with the guardrail's check of the answer, the signature and the AI notice. The model copies it
  as its final message.
- unverified_reply: the fixed reply for an email whose sender the before_invocation hook didn't
  record (see agent/harness_hooks.py). It needs no record and changes nothing.

Every tool except unverified_reply takes the sender's email and the messageId, and the
before_tool_call hook in agent/harness_hooks.py refuses a call unless they are the verified sender
and message of the session. The tools also read the record before_invocation wrote for that
messageId, and run only when it names that email as the sender. From it, for an email the guardrail
stopped, finish_reply returns the fixed reply and the tours.py tools refuse, and the tools that act
for a reader refuse unless DMARC passed. Only the hook ties the messageId to the session: without
it, a call that names another email from the same sender, even one answered before, passes these
checks. start_email, finish_reply and unverified_reply return the response alone, which the model
copies as its final message: given a wrapper such as {"finalMessage": {...}}, the model can copy the
wrapper, and the Reply action then finds no disposition, a permanent engine error ("Failure behavior"
in https://docs.aws.amazon.com/ses/latest/dg/eb-rules-actions.html#eb-rules-actions-reply). Unverified: that the model copies the
response exactly every time. Its AI notice is in code, but a model that rewrites the
JSON could drop it.
"""

from __future__ import annotations

import copy
import json
import logging
from datetime import datetime, timezone
from typing import Any, Mapping
from zoneinfo import ZoneInfo

import archive_check
import harness_hooks
import inbound
import main
import tours

logger = logging.getLogger()
logger.setLevel(logging.INFO)

HERE = main.HERE
INSTRUCTIONS_FILE = HERE / "harness_instructions.md"
PROMPT_FILE = HERE / "harness_prompt.txt"
SCHEMA_FILE = HERE / "harness_tools.json"

FINISH_TOOL = "finish_reply"
START_TOOL = harness_hooks.START_TOOL
UNVERIFIED_TOOL = harness_hooks.UNVERIFIED_TOOL
# The request types, as the runtime defines them, with the harness's finishing tool.
FINISH_INSTRUCTIONS = main.RESPONSE_INSTRUCTIONS.replace(main.REPLY_TOOL_NAME, FINISH_TOOL)

EMAIL = {"type": "string", "description": "The sender's address, from mail.commonHeaders.from, without the name."}
MESSAGE_ID = {"type": "string", "description": "mail.messageId from the SES event."}


def _bound(spec: dict) -> dict:
    """A tours.py tool spec that also takes the email and messageId the hook checks."""
    spec = copy.deepcopy(spec)
    schema = spec["toolSpec"]["inputSchema"]["json"]
    schema["properties"] = {"email": EMAIL, "messageId": MESSAGE_ID, **schema["properties"]}
    schema["required"] = ["email", "messageId", *schema["required"]]
    return spec


def _spec(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return {"toolSpec": {"name": name, "description": description,
                         "inputSchema": {"json": {"type": "object", "properties": properties, "required": required}}}}


def tool_specs() -> list[dict]:
    """Every harness tool, in the Bedrock Converse shape that agent/tours.py uses."""
    start = _spec(START_TOOL, "Call it first, once. Returns the reader's first name and tier, the date and time now "
                  "in each city, the earlier emails in this conversation, the newsletter issue they are replying to, "
                  "their new text, the archive check code, the issue request address and the contact address.",
                  {"email": EMAIL, "messageId": MESSAGE_ID}, ["email", "messageId"])
    finish = _spec(FINISH_TOOL, "Call it once, on its own, after you have read the result of every other tool, with "
                   "the whole plain-text body of the reply. Returns your final message: a JSON object with a "
                   "disposition, which you copy exactly.",
                   {"email": EMAIL, "messageId": MESSAGE_ID,
                    "reply": {"type": "string", "description": "The complete plain-text body of the reply email."},
                    # A gateway tool schema has no enum, so finish_reply turns any other value into other.
                    "request": {"type": "string", "description": "What the reader's email asks for: one of "
                                f"{', '.join(main.REQUEST_TYPES)}."}},
                   ["email", "messageId", "reply", "request"])
    unverified = _spec(UNVERIFIED_TOOL, "Only when a tool says the sender could not be verified. Returns your final "
                       "message, the fixed reply: a JSON object with a disposition, which you copy exactly.",
                       {"messageId": MESSAGE_ID}, ["messageId"])
    return [start, *[_bound(spec) for spec in tours.TOOL_SPECS], finish, unverified]


def gateway_schema() -> list[dict]:
    """The tools in the inline schema of an AgentCore Gateway Lambda target."""
    return [{"name": spec["toolSpec"]["name"], "description": spec["toolSpec"]["description"],
             "inputSchema": spec["toolSpec"]["inputSchema"]["json"]} for spec in tool_specs()]


def instructions_text() -> str:
    extra = main.HTML_COMMENT.sub("", INSTRUCTIONS_FILE.read_text(encoding="utf-8")).strip()
    return f"{main.prompt_text()}\n\n{extra}"


def prompt() -> str:
    """The harness system prompt, as scripts/build_harness.py writes it to harness_prompt.txt."""
    return f"{instructions_text()}\n\n{FINISH_INSTRUCTIONS}\n"


def archive_code(catalog: list[dict], issues: list[dict], knowledge: list[dict]) -> str:
    return archive_check.code(archive_check.entries(instructions_text(), FINISH_INSTRUCTIONS, tool_specs(),
                                                    catalog, issues, knowledge))


# -- The Lambda handler ---------------------------------------------------------------------

def handler(event: Mapping[str, Any], context=None) -> dict:
    custom = getattr(getattr(context, "client_context", None), "custom", None) or {}
    name = harness_hooks.tool_name(str(custom.get("bedrockAgentCoreToolName") or ""))
    try:
        return run(name, dict(event or {}))
    except Exception:  # noqa: BLE001 - the model gets an error it can act on, and the log the cause
        logger.exception("Tool %s failed", name)
        return {"error": "The tool failed. Tell the reader a member of the team will reply, and set request to other."}


def run(name: str, arguments: dict, *, readers=None, store=None, emails=None, members=None, handover=None,
        guardrail=None, issues=None, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    message_id = str(arguments.pop("messageId", "") or "").strip()
    if name == UNVERIFIED_TOOL:
        return unverified_reply()
    email = str(arguments.pop("email", "") or "").strip().lower()
    if not email or not message_id:
        return {"error": "email and messageId are required."}

    readers = readers or inbound.ReadersStore()
    store = store or tours.DynamoStore()
    emails = emails or harness_hooks.Emails()
    # before_invocation writes this record only for a sender it lets the model answer, and the
    # before_tool_call hook checks the email and messageId against the session. Here the record must
    # name this email, so that without the hook no tool runs for an address that didn't send the
    # message named. Whether DMARC passed, and whether the guardrail stopped the email, come from it.
    message = emails.get_message(message_id) or {}
    if message.get("sender") != email:
        return {"error": harness_hooks.NOT_VERIFIED}
    if name == START_TOOL:
        return start_email(email, message_id, message, readers, store, now)
    reader = readers.get(email)
    if not reader:
        return {"error": f"Call {START_TOOL} first."}
    tier = reader.get("tier") if reader.get("tier") in inbound.TIERS else "guest"
    if name == FINISH_TOOL:
        # The before_tool_call hook records an unsubscribe it refused, for a sender without a DMARC pass.
        refused = not message.get("dmarcPass") and emails.refused_unsubscribe(message_id)
        return finish_reply(reader, tier, message_id, arguments, message, readers, store,
                            handover or inbound.Handover(), now, guardrail or inbound.Guardrail(), refused)
    if message.get("blocked"):
        return {"error": harness_hooks.NOT_ANSWERED}

    members = members or inbound.MembersAddressList()

    def join(profile: dict) -> None:
        # The hook has checked that this address is the verified sender, as inbound.py does in code.
        readers.make_member(email, profile, now)
        try:
            members.add(email)
        except Exception:  # noqa: BLE001 - the member keeps the perks; only the address list waits
            logger.exception("Could not add a new member to the members address list")

    def send_issue(issue_id: str, tier_now: str, tour_items: list[dict]) -> dict:
        # To the verified sender only, as in inbound.py. The record is read again for an opt-out.
        # The sender is loaded only for this tool, so a fault loading it fails no other tool.
        sender = issues if issues is not None else inbound.load_issue_sender(readers)
        return sender.send(readers.get(email) or reader, tier_now, issue_id, tour_items, message_id, now)

    def subscribe(tier_now: str) -> None:
        readers.subscribe(email, "subscriber" if tier_now == "guest" else tier_now, now)

    def unsubscribe() -> None:
        readers.set_opted_out(email)

    # Not handled: without the hook, an unsubscribe refused here isn't recorded for finish_reply,
    # because this function's role can only read the emails table. Then only the label hands the
    # email over: unsubscribe, or one a person gets anyway, such as private_quote. With another, such
    # as newsletter, it reaches nobody.
    tools = tours.TourTools(store, reader["readerId"], message_id, now, tier=tier, membership=join,
                            issue_sender=send_issue, subscription=subscribe, unsubscription=unsubscribe,
                            sender_authenticated=bool(message.get("dmarcPass")))
    result = tools.run(name, arguments)
    logger.info("Tool %s for message %s (%s)", name, message_id, tier)
    return result


def _local_times(now: datetime, cities: dict[str, str]) -> dict[str, str]:
    return {city: f"{now.astimezone(ZoneInfo(zone)).strftime('%A %Y-%m-%d, %H:%M')} ({zone})"
            for city, zone in cities.items()}


def start_email(email: str, message_id: str, message: Mapping[str, Any], readers, store, now: datetime) -> dict:
    """message is the record before_invocation wrote for message_id."""
    reader = readers.get_or_create_guest(email, now)
    if reader.get("lastMessageId") == message_id and reader.get("lastResponse"):
        # The response alone, so the model has nothing to unwrap: see the module docstring.
        return json.loads(reader["lastResponse"])
    tier = reader.get("tier") if reader.get("tier") in inbound.TIERS else "guest"
    if message.get("blocked"):
        # The hook's guardrail check stopped this email for its topic or content. A prompt attack
        # never gets here: the hook denies the invocation.
        return inbound.reply_response(inbound.not_answered_body(), "other", [], tier)
    history, _ = inbound.conversation(reader, now)
    catalog, issues = store.list_tours(), store.list_issues()
    issue = main.issue_for_subject(issues, message.get("subject", ""))
    return {
        "firstName": reader.get("firstName") or "",
        "tier": tier,
        "now": _local_times(now, main._cities(catalog)),
        "earlierEmails": [{"from": "reader" if entry.get("role") == "reader" else "City Tours",
                           "text": entry.get("text", "")} for entry in history],
        "subject": message.get("subject", ""),
        "newText": message.get("latest", ""),
        "newsletterIssue": {"issueId": issue["issueId"], "issue": issue["issue"], "city": issue["city"],
                            "title": issue["title"], "text": tours.issue_text(issue)} if issue else None,
        "archiveCheckCode": archive_code(catalog, issues, store.list_knowledge()),
        "issueRequestAddress": main.REQUEST_ADDRESS,
        "contactAddress": inbound.CONTACT_EMAIL,
    }


def finish_reply(reader: Mapping[str, Any], tier: str, message_id: str, arguments: dict, message: Mapping[str, Any],
                 readers, store, handover, now: datetime, guardrail, unsubscribe_refused: bool = False) -> dict:
    """message is the record before_invocation wrote for message_id. unsubscribe_refused is True when
    the before_tool_call hook refused an unsubscribe for it."""
    if reader.get("lastMessageId") == message_id and reader.get("lastResponse"):
        return json.loads(reader["lastResponse"])
    if message.get("blocked"):
        # As the runtime answers an email the guardrail stopped: the fixed reply, whatever the model
        # wrote, with nothing stored and nothing handed to a person.
        return inbound.reply_response(inbound.not_answered_body(), "other", [], tier)
    reply = arguments.get("reply").strip() if isinstance(arguments.get("reply"), str) else ""
    request = arguments.get("request") if arguments.get("request") in main.REQUEST_TYPES else "other"
    if not reply:
        reply, request = main.FALLBACK_REPLY, "other"
    # Bookings come from the table, by the message they were made for, not from the model.
    booking_ids = sorted({booking["bookingId"] for booking in store.bookings_for(reader["readerId"])
                          if booking.get("messageId") == message_id})
    # A reader who joined in this email is a member from now on.
    current = readers.get(reader["email"]) or reader
    tier_after = current.get("tier") if current.get("tier") in inbound.TIERS else tier
    history, session_id = inbound.conversation(current, now)
    response = inbound.complete_turn(current, tier_after, request, reply, booking_ids, message.get("subject", ""),
                                     message.get("latest", ""), message_id, now, history, session_id, readers,
                                     handover, guardrail, sender_authenticated=bool(message.get("dmarcPass")),
                                     unsubscribe_refused=unsubscribe_refused)
    logger.info("Answered %s (%s, %s) with the harness", message_id, request, tier_after)
    return response


def unverified_reply() -> dict:
    return inbound.reply_response(inbound.unauthenticated_body(), "other", [], "unknown")


def build_files() -> list[str]:
    """Writes harness_prompt.txt and harness_tools.json. Returns the files it changed."""
    changed = []
    for path, text in ((PROMPT_FILE, prompt()), (SCHEMA_FILE, json.dumps(gateway_schema(), indent=2) + "\n")):
        if not path.exists() or path.read_text(encoding="utf-8") != text:
            path.write_text(text, encoding="utf-8")
            changed.append(path.name)
    return changed
