# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""The Amazon Bedrock guardrail, applied in code to an email's subject and new text before the model
reads the email, and to the answer before it is sent, for both engines:

- The runtime: inbound.answer_reader checks the subject and the new text, which are all the model
  reads from the email, before the model loop, and inbound.complete_turn checks the answer after it.
- The harness: before the model, the before_invocation hook in harness_hooks.py checks the subject
  and the new text it can read, but the model reads the whole SES event: the hook's Not handled
  comments say what reaches it unchecked. finish_reply, in harness_tools.py, checks the answer
  with inbound.complete_turn, and the model is told to copy the response it returns as its final
  message. Nothing checks the copy.

The checks call ApplyGuardrail rather than passing the guardrail to each Converse call. With tools,
a guardrail on Converse does not evaluate tool results or the arguments the model writes for a tool
call (Amazon Bedrock User Guide, "Include a guardrail with the Converse API"), and
the answer reaches the reader as a tool argument: send_reply's on the runtime, finish_reply's on
the harness.

The stack creates the guardrail and sets GUARDRAIL_ID and GUARDRAIL_VERSION. Without them nothing is
checked, and each check logs a warning, so the unit tests and a local run need no guardrail.
The callers decide what each outcome leads to.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Any, Mapping

logger = logging.getLogger("city-tours")

GUARDRAIL_ID = os.environ.get("GUARDRAIL_ID", "")
GUARDRAIL_VERSION = os.environ.get("GUARDRAIL_VERSION", "")

PROMPT_ATTACK = "prompt_attack"
# When several policies stop one text, the first of these names the verdict. A prompt attack comes
# first because it gets no reply at all.
KINDS = (PROMPT_ATTACK, "content", "topic", "sensitive", "word", "other")


@dataclass(frozen=True)
class Verdict:
    blocked: bool = False
    kind: str = ""
    # Such as "content:PROMPT_ATTACK:HIGH:BLOCKED" or "pii:CREDIT_DEBIT_CARD_NUMBER:BLOCKED". Never
    # the matched text: ApplyGuardrail returns it in a match field, and it can hold personal data.
    findings: tuple[str, ...] = ()

    def summary(self) -> str:
        return ", ".join(self.findings) or self.kind


ALLOWED = Verdict()


class Guardrail:
    def __init__(self, identifier: str = GUARDRAIL_ID, version: str = GUARDRAIL_VERSION, client=None):
        self.identifier = identifier
        self.version = version
        self._client = client

    @property
    def enabled(self) -> bool:
        return bool(self.identifier and self.version)

    def check_input(self, text: str) -> Verdict:
        """An email's subject and new text, before the model reads the email."""
        return self._check("INPUT", text)

    def check_output(self, text: str) -> Verdict:
        """An answer, before it is sent."""
        return self._check("OUTPUT", text)

    def _check(self, source: str, text: str) -> Verdict:
        if not text.strip():
            return ALLOWED
        if not self.enabled:
            logger.warning("No guardrail is configured, so this %s is not checked",
                           "email" if source == "INPUT" else "answer")
            return ALLOWED
        if self._client is None:
            import boto3
            from botocore.config import Config

            # max_attempts counts only retries (botocore/config.py), so a check makes
            # up to three attempts, each with up to 5 seconds to connect and 10 for a response: over
            # 45 seconds in the worst case, with botocore's waits between them. A retry here sends
            # nothing to anyone. Not handled: on the runtime, the check of the answer comes after the
            # model loop and isn't covered by its deadline (inbound.DEADLINE_SECONDS), so a slow
            # check can end after the Reply action stops waiting. On the harness, the hooks function
            # stops after 10 seconds, less than one attempt can take, and the tools function after 30
            # (lib/city-tours-stack.ts). A slow check of the answer then fails finish_reply, and an
            # email whose check is slow gets no reply: the hook's failure mode, deny, applies "when
            # the function times out" (AgentCore harness lifecycle hooks).
            self._client = boto3.client("bedrock-runtime", config=Config(
                read_timeout=10, connect_timeout=5, retries={"max_attempts": 2}))
        # An error is not caught here. inbound.handle sends the apology and hands the email to a
        # person, and on the harness the failed hook denies the invocation, so nothing unchecked is
        # sent. Not handled: from finish_reply, the error goes back to the harness's model as a tool
        # error (harness_tools.handler), and nothing checks the final message the model then writes.
        response = self._client.apply_guardrail(guardrailIdentifier=self.identifier, guardrailVersion=self.version,
                                                source=source, content=[{"text": {"text": text}}])
        return verdict(response)


def verdict(response: Mapping[str, Any]) -> Verdict:
    """The outcome of one ApplyGuardrail response."""
    if response.get("action") != "GUARDRAIL_INTERVENED":
        return ALLOWED
    found: dict[str, list[str]] = {}
    for assessment in response.get("assessments") or []:
        for item in (assessment.get("contentPolicy") or {}).get("filters") or []:
            kind = PROMPT_ATTACK if item.get("type") == "PROMPT_ATTACK" else "content"
            _add(found, kind, item, "content", item.get("type"), item.get("confidence"))
        for item in (assessment.get("topicPolicy") or {}).get("topics") or []:
            _add(found, "topic", item, "topic", item.get("name"))
        sensitive = assessment.get("sensitiveInformationPolicy") or {}
        for item in sensitive.get("piiEntities") or []:
            _add(found, "sensitive", item, "pii", item.get("type"))
        for item in sensitive.get("regexes") or []:
            _add(found, "sensitive", item, "regex", item.get("name"))
        words = assessment.get("wordPolicy") or {}
        for item in [*(words.get("customWords") or []), *(words.get("managedWordLists") or [])]:
            _add(found, "word", item, "word", item.get("type"))
    kind = next((name for name in KINDS if name in found), "other")
    return Verdict(True, kind, tuple(finding for name in KINDS for finding in found.get(name, [])))


def _add(found: dict[str, list[str]], kind: str, item: Mapping[str, Any], policy: str, *labels: Any) -> None:
    # A filter that found something but took no action, as in detect mode, does not stop the text.
    action = str(item.get("action") or "NONE")
    if action == "NONE":
        return
    found.setdefault(kind, []).append(":".join([policy, *(str(label) for label in labels if label), action]))
