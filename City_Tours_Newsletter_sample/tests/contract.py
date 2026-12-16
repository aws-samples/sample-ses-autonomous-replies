# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""The rules the Reply action applies to an engine response, checked locally.

The rules are those of "Output" in the reply engine contract,
https://docs.aws.amazon.com/ses/latest/dg/autonomous-replies-reply-engine.html, and of
"Reply engine response" in
https://docs.aws.amazon.com/ses/latest/dg/eb-rules-actions.html#eb-rules-actions-reply. The Reply
action fails a response that breaks the first group, and no reply is sent. It ignores a context
entry that breaks the second group, so the entry never reaches a later rule. One rule here is
stricter than the pages: 256 KB is taken as 256,000 bytes.
"""

import re

DISPOSITIONS = ("REPLY", "NO_REPLY", "STOP", "CLOSE_CONVERSATION")
BODY_KEYS = ("text", "html")
MAX_BODY_BYTES = 256_000
MAX_RESPONSE_BYTES = 5 * 1024 * 1024
MAX_CONTEXT_BYTES = 8 * 1024
CONTEXT_KEY = re.compile(r"[A-Za-z0-9_.-]{1,64}")
CONTEXT_VALUE = re.compile(r"[\x20-\x7E]{0,256}")


def response_errors(response, response_bytes=None):
    """Why the Reply action would reject this response, or an empty list."""
    if not isinstance(response, dict):
        return ["the response is not a JSON object"]
    errors = []
    if response_bytes is not None and response_bytes > MAX_RESPONSE_BYTES:
        errors.append(f"the response is {response_bytes} bytes, over 5 MiB")
    disposition = response.get("disposition")
    if disposition not in DISPOSITIONS:
        errors.append(f"disposition {disposition!r} is not one of {', '.join(DISPOSITIONS)}")
    if disposition != "REPLY":
        return errors

    body = response.get("body")
    if body is not None and not isinstance(body, dict):
        return errors + ["body is not an object with text or html"]
    body = body or {}
    unknown = sorted(set(body) - set(BODY_KEYS))
    if unknown:
        errors.append(f"body has keys other than text and html: {', '.join(unknown)}")
    for key in BODY_KEYS:
        value = body.get(key)
        if value is not None and not isinstance(value, str):
            errors.append(f"body.{key} is not a string")
        elif value and len(value.encode("utf-8")) > MAX_BODY_BYTES:
            errors.append(f"body.{key} is over 256 KB")
    texts = [body.get(key) for key in BODY_KEYS if isinstance(body.get(key), str)]
    if not any(text.strip() for text in texts) and not response.get("attachments"):
        errors.append("REPLY has no body.text, no body.html and no attachment")
    return errors


def ignored_context_entries(response):
    """The context entries the Reply action would drop, with the reason for each."""
    context = response.get("context") if isinstance(response, dict) else None
    if context is None:
        return []
    if not isinstance(context, dict):
        return [("context", "not an object")]
    ignored = []
    size = 0
    for key, value in context.items():
        if not CONTEXT_KEY.fullmatch(key):
            ignored.append((key, "the key is not 1-64 of A-Z a-z 0-9 _ . -"))
        elif isinstance(value, (dict, list)) or value is None:
            ignored.append((key, "the value is not a string, a number or a boolean"))
        elif not CONTEXT_VALUE.fullmatch(str(value)):
            ignored.append((key, "the value is not 0-256 printable ASCII characters"))
        elif size + len(key) + len(str(value).strip()) > MAX_CONTEXT_BYTES:
            ignored.append((key, "the context is over 8 KB"))
        else:
            size += len(key) + len(str(value).strip())
    return ignored


def body_text(response):
    """The plain-text body of a REPLY response, or an empty string."""
    body = response.get("body") if isinstance(response, dict) else None
    return (body.get("text") or "") if isinstance(body, dict) else ""
