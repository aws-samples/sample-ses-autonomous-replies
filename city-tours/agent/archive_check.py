# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""The archive check: a code that shows which version of the agent's instructions and knowledge wrote a reply.

When a reader's own text contains "archive check", the reply ends with a line such as
"Archive check: cobalt-pelican-710". The agent computes the code for every reply from what it
sends the model: its instructions, its tool descriptions, and every tour, newsletter issue and
knowledge file it can read. The code goes in the system prompt and nowhere else, so a reply that
carries the expected code was written with that version in the model's context.
scripts/run_archive_check.py computes the expected code from the checkout and the same tables.

The code shows the version. It does not show that an answer used the knowledge, which the
canary notes and the record of what each answer read show. It is not a secret.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable

# These three strings must match agent/system_prompt.md, which a test checks.
TRIGGER = "archive check"
LINE_PREFIX = "Archive check: "
CODE_LABEL = "Archive check code: "
NOT_FOUND = "not found"

CODE_LINE = re.compile(r"Archive check:\s*([a-z]+-[a-z]+-\d{3}|not found)", re.IGNORECASE)

FIRST_WORDS = (
    "amber brisk cedar copper dapper ember fennel frosty gilded granite hazel indigo jade juniper kelp lunar "
    "maple marble misty nimble ochre opal pebble plum quartz quiet russet saffron sable silver slate sorrel "
    "spruce tawny thistle umber velvet violet willow wintry woolly zesty azure basil bramble cobalt dusky elder "
    "flint garnet heather ivory lilac mossy nutmeg olive pewter rosy sienna tidal topaz walnut wren yarrow"
).split()
SECOND_WORDS = (
    "anchor badger beacon bobbin canyon cormorant dune falcon ferry gannet harbor heron inlet jetty kestrel lagoon "
    "lantern mariner meadow narwhal orchard osprey otter pelican pilot quill raven reef sextant shoal sparrow "
    "tern thicket tiller trellis upland valley warbler wharf yawl zephyr atlas bluff cove delta estuary fjord "
    "grove hollow island keel ledger mesa notch outpost prairie rudder spindle summit tundra vista wicket"
).split()


def _json(value) -> bytes:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")


def entries(prompt: str, response_instructions: str, tool_specs: list[dict], tours: Iterable[dict],
            issues: Iterable[dict], knowledge: Iterable[dict]) -> list[tuple[str, bytes]]:
    """(path, bytes) for every input of the code, sorted by path.

    Departures and bookings are left out: they change with every booking, not with the
    knowledge. Issues and knowledge files count by the content hash stored with them.
    """
    found = [
        ("instructions/prompt.md", prompt.encode("utf-8")),
        ("instructions/response.txt", response_instructions.encode("utf-8")),
        ("instructions/tools.json", _json(tool_specs)),
    ]
    found += [(f"tours/{tour['tourId']}", _json(tour)) for tour in tours]
    found += [(f"issues/{issue['issueId']}", str(issue.get("contentHash", "")).encode("utf-8")) for issue in issues]
    found += [(f"knowledge/{doc['docId']}", str(doc.get("contentHash", "")).encode("utf-8")) for doc in knowledge]
    return sorted(found)


def code(items: list[tuple[str, bytes]]) -> str:
    """<word>-<word>-<three digits>, from the entries in the order given."""
    digest = hashlib.sha256()
    for path, data in items:
        digest.update(path.encode("utf-8"))
        digest.update(b"\x00")
        digest.update(data)
        digest.update(b"\x00")
    value = digest.digest()
    digits = int.from_bytes(value[2:4], "big") % 1000
    return (f"{FIRST_WORDS[value[0] % len(FIRST_WORDS)]}-{SECOND_WORDS[value[1] % len(SECOND_WORDS)]}"
            f"-{digits:03d}")


def read_code(reply: str) -> str:
    """The code at the end of a reply, "not found", or "" when the reply has no such line."""
    match = CODE_LINE.search(reply or "")
    return match.group(1).lower() if match else ""


def state(expected: str, got: str, replied: bool) -> str:
    """passed, stale, missing or stopped."""
    if not replied:
        return "stopped"
    if got == expected:
        return "passed"
    if got in ("", NOT_FOUND):
        return "missing"
    return "stale"


MEANINGS = {
    "passed": "The agent gave the expected code: it answered with this checkout's instructions and the current knowledge.",
    "stale": "The agent gave another code: the deployed instructions or tools differ from this checkout "
             "(run npx cdk deploy), or an older version answered.",
    "missing": "The agent gave no code: the code did not reach the model, or the prompt lacks the archive check rule.",
    "stopped": "The agent sent no reply.",
    "failed": "The call failed, or the reply would be rejected.",
}
