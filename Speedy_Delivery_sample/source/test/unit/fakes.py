# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""In-memory stand-ins for the model, the complaints table and the handover email."""
from __future__ import annotations

import json
import threading
import time

ANSWER = ("Hello,\n\nYour order SD-104512 from Greenleaf Market is on its way with Sam, and should arrive in "
          "about 12 minutes.\n\nAnyCompany Speedy Delivery")
REPLIES = {
    "main": json.dumps({"categories": ["Order Status"], "classification_confidence": 0.9, "out_of_scope": False}),
    "sub": json.dumps({"category": "Order Status", "subcategory": "Late order", "classification_confidence": 0.85}),
    "summary": "<summary>Customer Ann Lee asks where order SD-104512 is.</summary>",
    "pii": json.dumps({"found": [{"text": "Ann Lee", "type": "NAME"}]}),
    "check": json.dumps({"NeedsForward": False}),
    "remedy": json.dumps({"items": ["I1"], "problem": "missing"}),
    "answer": ANSWER,
}
MISSING = {"main": json.dumps({"categories": ["Missing or Wrong Item"]}),
           "sub": json.dumps({"category": "Missing or Wrong Item", "subcategory": "Missing item",
                              "classification_confidence": 0.9}),
           "answer": "Hello,\n\nSorry the oat milk was missing.\n\nAnyCompany Speedy Delivery"}


class FakeModel:
    """Answers each step with a canned reply, and records each call with its start time."""

    def __init__(self, replies=None, delays=None, fail=None):
        self.replies = {**REPLIES, **(replies or {})}
        self.delays = delays or {}
        self.fail = fail
        self.calls: list[tuple[str, str, str, float]] = []
        self._lock = threading.Lock()

    def __call__(self, step, system, user):
        with self._lock:
            self.calls.append((step, system, user, time.monotonic()))
        if step == self.fail:
            raise RuntimeError(f"the {step} model call failed")
        time.sleep(self.delays.get(step, 0))
        return self.replies[step]

    def steps(self):
        return [call[0] for call in self.calls]

    def user_text(self, step):
        return next(call[2] for call in self.calls if call[0] == step)


class FakeStore:
    def __init__(self, fail_save=False):
        self.items: dict[tuple[str, str], dict] = {}
        self.handovers: dict[tuple[str, str, bool], set[str]] = {}
        self.answers: dict[tuple[str, str], set[str]] = {}
        self.fail_save = fail_save

    def get(self, sender, message_id):
        return self.items.get((sender, message_id))

    def history(self, sender):
        return sorted((v for (s, _), v in self.items.items() if s == sender), key=lambda i: i.get("ReceivedAt", ""))

    def save(self, item):
        if self.fail_save:
            raise RuntimeError("the table is unavailable")
        self.items[(item["Sender"], item["MessageId"])] = dict(item)

    def reserve_handover(self, sender, day, message_id, limit, *, authenticated=True):
        return self._reserve(self.handovers.setdefault((sender, day, authenticated), set()), message_id, limit)

    def reserve_answer(self, sender, day, message_id, limit):
        return self._reserve(self.answers.setdefault((sender, day), set()), message_id, limit)

    @staticmethod
    def _reserve(counted, message_id, limit):
        if message_id not in counted and len(counted) >= limit:
            return False
        counted.add(message_id)
        return True


class FakeHandover:
    """Records each handover. With contacts, it returns their IDs as Amazon Connect would."""

    def __init__(self, fail=False, contacts=()):
        self.sent: list[dict] = []
        self.fail = fail
        self.contacts = list(contacts)

    def send(self, **email):
        if self.fail:
            raise RuntimeError("SES refused the email")
        self.sent.append(email)
        return self.contacts.pop(0) if self.contacts else True


def ses_event(*, sender="ana@example.com", subject="Where is my order?", text="My order SD-104512 was due at 6:30.",
              message_id="ses-1", header_id="<c1@mail.example.com>", in_reply_to=None, dmarc="PASS",
              extra_headers="", source=None, from_header=None, content=None):
    """An SES receiving event in the shape the Reply action sends."""
    from_header = from_header or f"Customer <{sender}>"
    if content is None:
        headers = f"From: {from_header}\r\nTo: complaints@example.com\r\nSubject: {subject}\r\nMessage-ID: {header_id}\r\n"
        if in_reply_to:
            headers += f"In-Reply-To: {in_reply_to}\r\nReferences: {in_reply_to}\r\n"
        content = f"{headers}{extra_headers}Content-Type: text/plain; charset=utf-8\r\n\r\n{text}\r\n"
    return {"Records": [{"eventSource": "aws:ses", "ses": {
        "mail": {"messageId": message_id, "source": sender if source is None else source,
                 "commonHeaders": {"from": [from_header], "subject": subject}},
        "receipt": {"recipients": ["complaints@example.com"], "dmarcVerdict": {"status": dmarc}},
        "content": content}}]}
