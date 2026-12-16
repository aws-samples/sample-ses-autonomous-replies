# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""The model steps, in a fixed order, each with its own Strands agent, and the order tools, called by code.

A new email runs in up to four stages; the steps inside a stage run at the same time:

1. The main category.
2. The subcategory, and the summary for the call centre.
3. PII redaction of the summary and the check of the text for things a person must handle, with
   either the answer (an order-status email) or the remedy step, which names the items a
   missing-or-damaged email is about.
4. For a missing or damaged item: code calls issue_credit, and only if it grants the credit, the
   answer, which reports it.

Code, not a model, looks the order up and calls every tool, so a credit is never given before the
text check has passed and no model ever chooses an amount. A follow-up runs the text check, the
remedy step where a credit is possible, and the answer, with the conversation so far.

The classification, redaction, check and remedy steps use the small model; the summary and the
answer the large one. A stage that can't finish before the deadline raises DeadlineExceeded. The
PII step only lists the personal data it finds, and code replaces it, so nothing the model says
about its task can reach the call centre.
"""
from __future__ import annotations

import concurrent.futures as cf
import json
import os
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import escalation
from tools import OrderContext, Tools

HERE = Path(__file__).parent
SMALL_MODEL_ID = os.environ.get("SMALL_MODEL_ID", "")
LARGE_MODEL_ID = os.environ.get("LARGE_MODEL_ID", "")
# "off" sends thinking {"type": "disabled"} to the small model, which Claude Haiku 5.5 accepts.
SMALL_MODEL_THINKING = os.environ.get("SMALL_MODEL_THINKING", "off")
COMPANY_NAME = os.environ.get("COMPANY_NAME", "AnyCompany Speedy Delivery")
# No model call starts with less than this left before the deadline, and none runs longer.
MODEL_CALL_SECONDS = 15.0

SMALL_STEPS = ("main", "sub", "pii", "check", "remedy")
MAX_HISTORY_CHARS = 6000
MAX_SUMMARY_CHARS = 4000


class DeadlineExceeded(Exception):
    pass


def _read(name: str) -> str:
    return (HERE / name).read_text().replace("{COMPANY}", COMPANY_NAME)


CATEGORIES = json.loads(_read("main_categories.json"))
SUBCATEGORIES = json.loads(_read("sub_categories.json"))
PROMPTS = {
    "main": _read("prompts/main_category_classifier.txt") + "\n\n## Categories\n" + json.dumps(CATEGORIES, indent=2),
    "sub": _read("prompts/sub_category_classifier.txt"),
    "summary": _read("prompts/summarizer.txt"),
    "pii": _read("prompts/pii.txt"),
    "check": _read("prompts/forwarder.txt"),
    "remedy": _read("prompts/remedy.txt"),
    "answer": _read("prompts/answerer.txt"),
}


@dataclass
class Classification:
    categories: list[str] = field(default_factory=list)
    category: str = ""
    subcategory: str = ""
    confidence: float | None = None
    out_of_scope: bool = False


@dataclass
class ComplaintResult:
    classification: Classification
    summary: str = ""
    content_flagged: bool = False
    answer: str | None = None
    order_id: str = ""
    # No order was identified, so the engine asks the customer which one, or a person gets the email.
    needs_order: bool = False
    # What issue_credit returned, or None when it wasn't called.
    credit: dict | None = None


@dataclass
class FollowUpResult:
    content_flagged: bool = False
    answer: str = ""
    order_id: str = ""
    needs_order: bool = False
    credit: dict | None = None


ModelCall = Callable[[str, str, str], str]  # (step, system prompt, user text) -> the model's text


class Pipeline:
    def __init__(self, call: ModelCall | None = None, clock=time.monotonic, call_seconds: float = MODEL_CALL_SECONDS,
                 tools: Tools | None = None):
        self.call = call or strands_call
        self.clock = clock
        self.call_seconds = call_seconds
        self._tools = tools

    @property
    def tools(self) -> Tools:
        if self._tools is None:
            self._tools = Tools()
        return self._tools

    def new_complaint(self, *, subject: str, text: str, deadline: float,
                      context: OrderContext | None = None) -> ComplaintResult:
        complaint = f"Subject: {subject}\n\n{text}"
        order = context.lookup.order if context else None
        main = self._stage({"main": (PROMPTS["main"], complaint)}, deadline)["main"]
        classification = parse_main(main)
        result = ComplaintResult(classification, order_id=order.order_id if order else "")

        if classification.out_of_scope:
            summary = summary_text(self._stage({"summary": (PROMPTS["summary"], complaint)}, deadline)["summary"])
            found = self._stage({"pii": (PROMPTS["pii"], summary)}, deadline)["pii"]
            result.summary = redact(summary, found)
            return result

        second = self._stage({"sub": (sub_prompt(classification.categories), complaint),
                              "summary": (PROMPTS["summary"], complaint)}, deadline)
        parse_sub(second["sub"], classification)
        summary = summary_text(second["summary"])
        to_a_person = escalation.reasons_for_a_person(
            category=classification.category, subcategory=classification.subcategory,
            confidence=classification.confidence, out_of_scope=False, content_flagged=False)
        third_steps = {"pii": (PROMPTS["pii"], summary), "check": (PROMPTS["check"], check_input(classification, text))}

        if to_a_person or order is None:
            third = self._stage(third_steps, deadline)
            result.summary, result.content_flagged = redact(summary, third["pii"]), parse_check(third["check"])
            result.needs_order = order is None and not to_a_person
            return result

        facts = self.tools.facts(context, order)
        if not credit_possible(classification.category, order):
            # Reading has no side effects, so the answer is written while the check runs.
            third_steps["answer"] = (PROMPTS["answer"], answer_input(complaint, facts))
            third = self._stage(third_steps, deadline)
            result.summary, result.content_flagged = redact(summary, third["pii"]), parse_check(third["check"])
            result.answer = clean_answer(third["answer"]) or None
            return result

        # A credit is an action, so it waits for the text check: an email that needs a person gets none.
        third_steps["remedy"] = (PROMPTS["remedy"], remedy_input(order, text))
        third = self._stage(third_steps, deadline)
        result.summary, result.content_flagged = redact(summary, third["pii"]), parse_check(third["check"])
        if result.content_flagged:
            return result
        item_ids, reason = parse_remedy(third["remedy"])
        result.credit = self.tools.issue_credit(context, order, item_ids, reason)
        if result.credit["result"] != "granted":
            return result
        fourth = self._stage({"answer": (PROMPTS["answer"], answer_input(complaint, brief(facts), result.credit))},
                             deadline)
        result.answer = with_outcome(clean_answer(fourth["answer"]), result.credit["customer_message"]) or None
        return result

    def follow_up(self, *, subject: str, text: str, complaint: Mapping, earlier: Sequence[Mapping],
                  deadline: float, context: OrderContext | None = None) -> FollowUpResult:
        classification = Classification(category=str(complaint.get("Category", "")),
                                        subcategory=str(complaint.get("Subcategory", "")))
        order = context.lookup.order if context else None
        result = FollowUpResult(order_id=order.order_id if order else "")
        steps = {"check": (PROMPTS["check"], check_input(classification, text))}
        if order is None:
            result.content_flagged = parse_check(self._stage(steps, deadline)["check"])
            result.needs_order = True
            return result

        facts = self.tools.facts(context, order)
        if not credit_possible(classification.category, order):
            steps["answer"] = (PROMPTS["answer"], follow_up_input(subject, text, earlier, facts))
            stage = self._stage(steps, deadline)
            result.content_flagged = parse_check(stage["check"])
            result.answer = clean_answer(stage["answer"])
            return result

        customer_text = "\n\n".join([*(str(i["Text"]) for i in earlier if i.get("Text")), text])
        steps["remedy"] = (PROMPTS["remedy"], remedy_input(order, customer_text))
        stage = self._stage(steps, deadline)
        result.content_flagged = parse_check(stage["check"])
        if result.content_flagged:
            return result
        item_ids, reason = parse_remedy(stage["remedy"])
        # The earlier email already got any credit it was owed: only a new item calls the tool again.
        already = {str(x) for i in earlier for x in (i.get("CreditItems") or [])}
        if item_ids and not set(item_ids) <= already:
            result.credit = self.tools.issue_credit(context, order, item_ids, reason)
            if result.credit["result"] != "granted":
                return result
        answer = self._stage({"answer": (PROMPTS["answer"], follow_up_input(subject, text, earlier, brief(facts),
                                                                             result.credit))}, deadline)["answer"]
        result.answer = with_outcome(clean_answer(answer), (result.credit or {}).get("customer_message", ""))
        return result

    def _stage(self, steps: dict[str, tuple[str, str]], deadline: float) -> dict[str, str]:
        left = deadline - self.clock()
        if left < self.call_seconds:
            raise DeadlineExceeded(f"{left:.1f}s left before {', '.join(steps)}")
        pool = cf.ThreadPoolExecutor(max_workers=len(steps))
        try:
            futures = {name: pool.submit(self.call, name, system, user) for name, (system, user) in steps.items()}
            done, waiting = cf.wait(futures.values(), timeout=deadline - self.clock())
            if waiting:
                raise DeadlineExceeded(f"{', '.join(n for n, f in futures.items() if f in waiting)} still running")
            return {name: future.result() for name, future in futures.items()}
        finally:
            pool.shutdown(wait=False, cancel_futures=True)


# -- Building the requests and reading the answers -------------------------------------------

def sub_prompt(categories: Sequence[str]) -> str:
    filtered = [s for s in SUBCATEGORIES if s["Category"] in categories]
    return f"{PROMPTS['sub']}\n\nAvailable subcategories:\n{json.dumps(filtered, indent=2)}"


def check_input(classification: Classification, text: str) -> str:
    return json.dumps({"category": classification.category, "subcategory": classification.subcategory,
                       "email": text})


def credit_possible(category: str, order) -> bool:
    return category in escalation.CREDIT_CATEGORIES and order.status == "delivered"


# The facts an answer about a credit gets. The rest, such as when the order was promised, would only
# invite the model to comment on things the customer didn't ask about (seen 2026-11-26).
CREDIT_FACTS = ("order_id", "merchant", "status", "delivered")


def brief(facts: dict) -> dict:
    return {key: facts[key] for key in CREDIT_FACTS if key in facts}


def answer_input(complaint: str, facts: dict, credit: dict | None = None) -> str:
    outcome = None
    if credit:
        outcome = {"result": credit["result"], "sentence": credit.get("customer_message", "")}
    return json.dumps({"customer_email": complaint, "order": facts, "outcome": outcome}, indent=1)


def follow_up_input(subject: str, text: str, earlier: Sequence[Mapping], facts: dict,
                    credit: dict | None = None) -> str:
    """The conversation so far, newest last, then the customer's new message, with the order's facts."""
    turns = []
    for item in earlier:
        if item.get("Text"):
            turns.append(f"Customer: {item['Text']}")
        if item.get("Reply"):
            turns.append(f"You answered: {item['Reply']}")
    history = "\n\n".join(turns)[-MAX_HISTORY_CHARS:]
    conversation = (f"This is a follow-up. Earlier in this conversation:\n\n{history}\n\n"
                    f"The customer's new message (subject: {subject}):\n\n{text}")
    return answer_input(conversation, facts, credit)


def remedy_input(order, text: str) -> str:
    items = [{"item_id": i.item_id, "name": i.name, "quantity": i.quantity} for i in order.items]
    return json.dumps({"order_items": items, "customer_wrote": text})


def parse_remedy(text: str) -> tuple[list[str], str]:
    """The item IDs and the problem the remedy step names. tools.issue_credit checks them against the order."""
    parsed = parse_json(text)
    items = parsed.get("items")
    items = [str(i) for i in items if isinstance(i, (str, int))] if isinstance(items, list) else []
    problem = str(parsed.get("problem") or "").strip().lower()
    return items, problem


def with_outcome(answer: str, sentence: str) -> str:
    """The answer, with the outcome sentence code wrote. If the model left it out, it goes before the signature."""
    if not answer or not sentence or sentence in answer:
        return answer
    parts = answer.rsplit("\n\n", 1)
    if len(parts) == 2 and len(parts[1].split()) <= 6:
        return f"{parts[0]}\n\n{sentence}\n\n{parts[1]}"
    return f"{answer}\n\n{sentence}"


def parse_json(text: str) -> dict:
    match = re.search(r"\{.*\}", text or "", re.DOTALL)
    if not match:
        return {}
    try:
        value = json.loads(match.group())
    except json.JSONDecodeError:
        return {}
    return value if isinstance(value, dict) else {}


def parse_main(text: str) -> Classification:
    parsed = parse_json(text)
    valid = {c["Category"] for c in CATEGORIES}
    categories = [c for c in parsed.get("categories", []) if isinstance(c, str) and c in valid]
    if not categories:
        return Classification(category="Out of Scope", subcategory="N/A", confidence=1.0, out_of_scope=True)
    return Classification(categories=categories, category=categories[0])


def parse_sub(text: str, classification: Classification) -> None:
    """Fills in the subcategory. One that isn't on the list for these categories is Unknown."""
    parsed = parse_json(text)
    allowed = {(s["Category"].lower(), s["Subcategory"].lower()): s for s in SUBCATEGORIES
               if s["Category"] in classification.categories}
    category = str(parsed.get("category", classification.category)).strip()
    subcategory = str(parsed.get("subcategory", "")).strip()
    match = allowed.get((category.lower(), subcategory.lower()))
    if match:
        classification.category, classification.subcategory = match["Category"], match["Subcategory"]
    else:
        classification.subcategory = "Unknown"
    confidence = parsed.get("classification_confidence", parsed.get("confidence"))
    classification.confidence = float(confidence) if isinstance(confidence, (int, float)) and not isinstance(confidence, bool) else None


# The answer prompt once named its parts with these tags, and the model copied them into 4 of 6
# answers (2026-11-22). They are removed in case a model still writes them.
STRUCTURE_TAGS = re.compile(r"</?(?:greeting|acknowledge?ment|solution|timeline|closing)>", re.IGNORECASE)


def clean_answer(text: str) -> str:
    return re.sub(r"\n{3,}", "\n\n", STRUCTURE_TAGS.sub("", text)).strip()


# The summary step's sections, as the summarizer prompt names them, and the heading each gets in
# the plain text the call centre reads. The summary itself gets none.
SUMMARY_HEADINGS = {"summary": "", "key_points": "Key points", "resolution_recommendations": "Recommendations"}
SECTION = re.compile(r"<([a-z_]+)>\s*(.*?)\s*</\1>", re.DOTALL)
ANY_TAG = re.compile(r"</?[a-z_]+>")


def summary_text(text: str) -> str:
    """The summary step's tagged sections as plain text, in their order, without the tags."""
    sections = SECTION.findall(text or "")
    if not sections:
        return ANY_TAG.sub("", text or "").strip()
    parts = []
    for tag, body in sections:
        heading = SUMMARY_HEADINGS.get(tag, tag.replace("_", " ").capitalize())
        parts.append(f"{heading}:\n{body}" if heading else body)
    return "\n\n".join(parts)


PLACEHOLDER = re.compile(r"\[[A-Z_]+\]")
PII_TYPES = frozenset({"NAME", "EMAIL", "PHONE", "ADDRESS", "ACCOUNT_ID", "CARD", "ORDER_ID", "OTHER"})
# Personal data a model can miss, replaced in code as well: an email address, a phone number of 9
# to 15 digits, and any run of 6 or more digits, such as an account number. A date or a price has
# fewer digits in a row.
BACKSTOP = ((re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+"), "[EMAIL]"),
            (re.compile(r"(?<![\w-])\+?\d(?:[\s().-]{0,2}\d){8,14}(?![\w-])"), "[PHONE]"),
            (re.compile(r"(?<![\w-])\d{6,}(?![\w-])"), "[NUMBER]"))


def redact(text: str, reply: str, *, backstop: bool = True) -> str:
    """The text with the personal data the PII step listed replaced by placeholders, then the backstop.

    The step replies {"found": [{"text": ..., "type": ...}]}. Only a value that appears in the text
    as a whole word is replaced, so a reply that isn't that JSON changes nothing.
    """
    found = parse_json(reply).get("found")
    values = {}
    for entry in found if isinstance(found, list) else []:
        if not isinstance(entry, dict) or not isinstance(entry.get("text"), str):
            continue
        value, kind = entry["text"].strip(), str(entry.get("type", "")).strip().upper()
        if len(value) >= 3 and not PLACEHOLDER.fullmatch(value) and value in text:
            values[value] = f"[{kind}]" if kind in PII_TYPES else "[REDACTED]"
    # Longest first, so a value inside another is replaced as part of the longer one.
    for value in sorted(values, key=len, reverse=True):
        text = re.sub(rf"(?<!\w){re.escape(value)}(?!\w)", lambda _match, p=values[value]: p, text)
    if backstop:
        for pattern, placeholder in BACKSTOP:
            text = pattern.sub(placeholder, text)
    return text[:MAX_SUMMARY_CHARS]


def parse_check(text: str) -> bool:
    """True when the model says the text needs a person. An unreadable answer counts as true."""
    flagged = parse_json(text).get("NeedsForward")
    return flagged if isinstance(flagged, bool) else True


# -- The model calls --------------------------------------------------------------------------

_models: dict[str, object] = {}


def _model(size: str):
    if size not in _models:
        from botocore.config import Config
        from strands.models import BedrockModel

        small = size == "small"
        fields = {"thinking": {"type": "disabled"}} if small and SMALL_MODEL_THINKING == "off" else None
        _models[size] = BedrockModel(
            model_id=SMALL_MODEL_ID if small else LARGE_MODEL_ID,
            max_tokens=2048 if small else 8192,
            **({"additional_request_fields": fields} if fields else {}),
            # Two attempts in all. botocore's "max_attempts" would count retries, not attempts.
            boto_client_config=Config(read_timeout=MODEL_CALL_SECONDS, connect_timeout=5,
                                      retries={"total_max_attempts": 2, "mode": "standard"}))
    return _models[size]


def strands_call(step: str, system: str, user: str) -> str:
    from strands import Agent

    # retry_strategy=None: Strands' own retries wait up to 240 seconds, far past the deadline.
    agent = Agent(model=_model("small" if step in SMALL_STEPS else "large"), system_prompt=system,
                  callback_handler=None, retry_strategy=None)
    return str(agent(user))
