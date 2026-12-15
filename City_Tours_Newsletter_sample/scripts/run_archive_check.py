#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Run the archive check against the deployed City Tours agent, with no email.

Usage, from the City_Tours_Newsletter_sample folder:
    python3 scripts/run_archive_check.py              # ask the deployed agent, and compare its code
    python3 scripts/run_archive_check.py --expected   # only print the code a reply should end with

The script works out the code the agent should give from this checkout's instructions and tool
descriptions and the live tours, issues and knowledge tables. It then sends the deployed agent
an email event like the one the Reply action sends, from a synthetic guest, asking "What does
this newsletter cover? archive check", and compares the code at the end of the reply:

    passed    the agent answered with this checkout's instructions and the current knowledge
    stale     another code: the deployed instructions or tools differ from this checkout
              (run npx cdk deploy), or an older version answered
    missing   no code: it did not reach the model, or the prompt lacks the archive check rule
    stopped   the agent sent no reply
    failed    the call failed, or the reply would be rejected

It sends no email. The synthetic guest, archive-check@example.invalid, makes no bookings, and
its record is deleted from the readers table afterwards. Each run is one agent invocation, with
the cost of one reply. It exits 0 only when the check passes.

Calling the runtime directly skips SES, so the event says the sender passed DMARC. The runtime
trusts what its caller sends: only the Reply action's role and your own administrators can
invoke it.

For a reply that came by email, run it with --expected and compare the code with the line
"Archive check: ..." at the end of the reply.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys
import time
import uuid

AGENT = pathlib.Path(__file__).resolve().parent.parent / "agent"
QUESTION = "What does this newsletter cover? archive check"
SENDER = "archive-check@example.invalid"


def ses_event(message_id: str, subject: str, text: str) -> dict:
    """An email event in the shape the Reply action sends, from the synthetic guest."""
    content = (f"From: Archive check <{SENDER}>\r\nTo: city-tours@example.invalid\r\nSubject: {subject}\r\n"
               f"Message-ID: {message_id}\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n{text}\r\n")
    return {"Records": [{"eventSource": "aws:ses", "ses": {
        "mail": {"messageId": message_id, "source": SENDER,
                 "commonHeaders": {"from": [f"Archive check <{SENDER}>"], "subject": subject}},
        "receipt": {"recipients": ["city-tours@example.invalid"], "dmarcVerdict": {"status": "PASS"}},
        "content": content,
    }}]}


def consulted_from_log(logs, log_group: str, message_id: str, since_ms: int) -> str:
    """What the answer read, from the runtime's log line for this message, or ""."""
    for _ in range(10):
        events = logs.filter_log_events(logGroupName=log_group, startTime=since_ms,
                                        filterPattern=f'"Answered {message_id}"').get("events", [])
        if events:
            return events[-1]["message"].partition(" from: ")[2].strip()
        time.sleep(3)
    return ""


def load_agent(outputs: dict[str, str]):
    """The agent's own modules, reading the stack's tables, so the code is computed as the agent does."""
    os.environ.update({
        "TOURS_TABLE": outputs["ToursTableName"],
        "DEPARTURES_TABLE": outputs["DeparturesTableName"],
        "BOOKINGS_TABLE": outputs["BookingsTableName"],
        "ISSUES_TABLE": outputs["IssuesTableName"],
        "KNOWLEDGE_TABLE": outputs["KnowledgeTableName"],
    })
    sys.path.insert(0, str(AGENT))
    import archive_check  # noqa: PLC0415  (from agent/)
    import main  # noqa: PLC0415
    import tours  # noqa: PLC0415

    return archive_check, main, tours


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--stack-name", default="CityTours")
    parser.add_argument("--expected", action="store_true", help="Only print the code a reply should end with.")
    parser.add_argument("--show-reply", action="store_true", help="Also print the agent's whole reply.")
    args = parser.parse_args()

    import boto3
    from botocore.config import Config

    stack = boto3.client("cloudformation").describe_stacks(StackName=args.stack_name)["Stacks"][0]
    outputs = {output["OutputKey"]: output["OutputValue"] for output in stack.get("Outputs", [])}
    archive_check, agent_main, tours = load_agent(outputs)

    store = tours.DynamoStore()
    issues = store.list_issues()
    expected = agent_main.archive_code(store.list_tours(), issues, store.list_knowledge())
    if args.expected:
        print(expected)
        return
    # Only asking the agent needs this client; --expected works with any boto3.
    if "bedrock-agentcore" not in boto3.session.Session().get_available_services():
        raise SystemExit(f"boto3 {boto3.__version__} has no bedrock-agentcore client. Upgrade boto3.")

    latest = max(issues, key=lambda issue: int(issue.get("issue", 0)), default=None)
    subject = f"Re: {latest['title']}" if latest else "Re: AnyCompany City Tours"
    message_id = f"<archive-check-{uuid.uuid4().hex}@example.invalid>"
    print(f"Expected code: {expected}")
    print(f"Asking the agent: {QUESTION!r}, subject {subject!r}")

    result, state, got, reply = None, "failed", "", ""
    started_ms = int(time.time() * 1000)
    readers = boto3.resource("dynamodb").Table(outputs["ReadersTableName"])
    try:
        client = boto3.client("bedrock-agentcore", config=Config(read_timeout=90, retries={"max_attempts": 1}))
        response = client.invoke_agent_runtime(
            agentRuntimeArn=outputs["RuntimeArn"], qualifier="DEFAULT",
            runtimeSessionId=f"archive-check-{uuid.uuid4().hex}",
            contentType="application/json", accept="application/json",
            payload=json.dumps(ses_event(message_id, subject, QUESTION)).encode("utf-8"),
        )
        result = json.loads(response["response"].read())
        body = result.get("body") if isinstance(result.get("body"), dict) else {}
        reply = body.get("text") if result.get("disposition") == "REPLY" and isinstance(body.get("text"), str) else ""
        got = archive_check.read_code(reply)
        state = archive_check.state(expected, got, bool(reply.strip()))
    except Exception as error:  # noqa: BLE001 - reported as the failed state
        print(f"The call failed: {error}")
    finally:
        # The synthetic guest the agent added for this run.
        readers.delete_item(Key={"email": SENDER})

    print(f"Code in the reply: {got or 'none'}")
    print(f"Result: {state}. {archive_check.MEANINGS[state]}")
    if result:
        consulted = consulted_from_log(boto3.client("logs"), outputs["RuntimeLogGroup"], message_id, started_ms)
        print(f"The answer read: {consulted or 'not found in the runtime log yet'}")
        if args.show_reply:
            print(f"\n{reply}")
    raise SystemExit(0 if state == "passed" else 1)


if __name__ == "__main__":
    main()
