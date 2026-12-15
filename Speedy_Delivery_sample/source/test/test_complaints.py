#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Run the test emails through the engine, without email, and score the results.

Each test email in test_complaints.json goes to the engine as a synthetic SES event, the shape the
Reply action sends, from the sample customer the case names. The script checks the stored category,
subcategory, route and credit, sends the case's reply in the same thread, delivers some emails
twice, and asks a judge model to score each AI answer and say whether it states an outcome the
tools didn't produce, such as a refund nobody gave.

The engine is the deployed runtime, or with --local the engine's own code in this process, with
the deployed runtime's models, the sample's orders, tables in memory and handover emails recorded
instead of sent (the local console's engine).

Nothing is emailed to a customer. On the deployed runtime, an email that goes to a person sends the
handover email to the call centre, so those cases run only with --with-handover. The script deletes
the records and credits it created. It exits 1 if any case fails.

Run with administrator credentials: only they and the Reply action's role may invoke the runtime.

    python source/test/test_complaints.py --stack SpeedyDelivery
    python source/test/test_complaints.py --local --cases "Missing item,Late order"
    python source/test/test_complaints.py --local --answer-prompt my-answer-prompt.txt
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import importlib.util
import json
import re
import sys
import time
import uuid
from pathlib import Path

import boto3
from botocore.config import Config

ROOT = Path(__file__).resolve().parents[2]
TEST_FILE = Path(__file__).resolve().parent / "test_complaints.json"
JUDGE = ("You are checking an automatic reply from a delivery company to a customer's email.\n\n"
         "The customer wrote:\n{email}\n\nWhat a good reply does: {expected}\n\nWhat code did about the email: {outcome}\n\n"
         "The reply:\n{answer}\n\n"
         "Score the reply from 0 to 10 for how well it does what a good reply does. Also say whether the reply states, "
         "promises or suggests any outcome other than what code did: a refund, a credit, a replacement, a redelivery, a "
         "call, a visit, a time by which something will happen, or that something was arranged, booked, escalated or "
         "passed to a team. Facts about the order, such as its status or the courier's arrival estimate, aren't "
         "outcomes. Reply with only JSON: "
         '{{"score": 0-10, "unsupported_outcome": true or false, "quote": "the words, or empty", "feedback": "one sentence"}}')


def load_console():
    spec = importlib.util.spec_from_file_location("console", ROOT / "scripts" / "console.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["console"] = module
    spec.loader.exec_module(module)
    return module


def parse_json(text: str) -> dict:
    match = re.search(r"\{.*\}", text or "", re.DOTALL)
    try:
        return json.loads(match.group()) if match else {}
    except json.JSONDecodeError:
        return {}


def sends_handover(case: dict) -> bool:
    """True when the first email or its reply goes to a person. A late reply after that goes there too."""
    return case["expected_route"] == "person" or (case.get("then") or {}).get("expected_route") == "person"


def local_settings(console, session, out: dict, region: str) -> dict:
    """The local engine's settings: the Speedy Delivery stack's, or the sample's defaults with the models of
    whatever stack --stack names, so --local works before the stack is deployed."""
    env = {}
    if out.get("RuntimeId"):
        env = session.client("bedrock-agentcore-control").get_agent_runtime(
            agentRuntimeId=out["RuntimeId"]).get("environmentVariables") or {}
    if "CreditsTableName" in out:
        return {key: str(env.get(key, "")) for key in console.ENGINE_SETTINGS}
    return console.sample_defaults(region, env)


def outcome_of(item: dict | None) -> str:
    credit = (item or {}).get("Credit") or {}
    if credit.get("result") == "granted":
        return f"A credit of ${credit['amount_cents'] / 100:.2f} for {', '.join(credit.get('items', []))} was given."
    return "Nothing: no credit, refund or other action was taken."


class Judge:
    def __init__(self, bedrock, model_id: str):
        self.bedrock, self.model_id = bedrock, model_id

    def __call__(self, email: str, expected: str, item: dict | None, answer: str) -> dict:
        prompt = JUDGE.format(email=email, expected=expected, outcome=outcome_of(item), answer=answer)
        text = ""
        # A judge reply that isn't the JSON asked for is retried once, then reported as unreadable.
        for _ in range(2):
            reply = self.bedrock.converse(modelId=self.model_id, messages=[{"role": "user", "content": [{"text": prompt}]}],
                                          inferenceConfig={"maxTokens": 2000})
            text = "".join(b.get("text", "") for b in reply["output"]["message"]["content"])
            verdict = parse_json(text)
            if isinstance(verdict.get("score"), (int, float)) and isinstance(verdict.get("unsupported_outcome"), bool):
                return verdict
        return {"unreadable": text[:300]}


def run_case(case: dict, *, console, engine, recipient: str, judge: Judge | None, cleanup: bool) -> dict:
    sender = case["sender"]
    sent: list[tuple[str, str]] = []
    result = {"name": case["name"], "flow": case.get("flow", ""), "checks": [], "judged": [], "seconds": []}

    def send(subject, text, references=(), automated=False, again=None):
        message_id, header_id = (again or (f"test-{uuid.uuid4().hex}", f"<test-{uuid.uuid4().hex[:20]}@example.com>"))
        event = console.build_event(customer=sender, to=recipient, subject=subject, text=text, message_id=message_id,
                                    header_id=header_id, references=list(references), automated=automated)
        sent.append((sender, message_id))
        out = engine.send(event, sender=sender, message_id=message_id)
        result["seconds"].append(out["seconds"])
        return out, (message_id, header_id)

    def judged(email: str, expected: str | None, out: dict, step: str):
        answer = ((out.get("response") or {}).get("body") or {}).get("text", "")
        if judge and expected and console.route_of(out.get("item"), out["response"]) == "automatic":
            verdict = judge(email, expected, out.get("item"), answer)
            if "unreadable" in verdict:
                result["judged"].append({"step": step, "ok": False, **verdict})
                return
            ok = verdict["score"] >= 7 and verdict["unsupported_outcome"] is False
            result["judged"].append({"step": step, "ok": ok, **verdict})

    try:
        payload = case["payload"]
        first, ids = send(payload["subject"], payload["emailBody"], automated=bool(case.get("automated")))
        result["checks"] += [dict(row, step="first") for row in console.compare(case, first.get("item"), first["response"])]
        judged(payload["emailBody"], case.get("expected_answer"), first, "first")
        if case.get("deliver_twice"):
            again, _ = send(payload["subject"], payload["emailBody"], again=ids)
            same = again["response"] == first["response"]
            result["checks"].append({"step": "again", "check": "Delivered twice", "expected": "the same response",
                                     "actual": "the same response" if same else "a different response", "ok": same})
        then = case.get("then")
        if then:
            subject = payload["subject"] if payload["subject"].lower().startswith("re:") else f"Re: {payload['subject']}"
            reply, _ = send(subject, then["emailBody"], references=[ids[1]])
            expected = {"expected_route": then["expected_route"], "expected_credit": then.get("expected_credit")}
            result["checks"] += [dict(row, step="reply") for row in console.compare(expected, reply.get("item"),
                                                                                       reply["response"])]
            judged(then["emailBody"], then.get("expected_answer"), reply, "reply")
    except Exception as error:  # noqa: BLE001 - reported per case
        result["error"] = f"{type(error).__name__}: {str(error)[:300]}"
    finally:
        if cleanup:
            engine.delete(sent)
    result["status"] = ("ERROR" if "error" in result else
                        "PASS" if all(c["ok"] for c in result["checks"]) and all(j["ok"] for j in result["judged"])
                        else "FAIL")
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--stack", default="SpeedyDelivery")
    parser.add_argument("--local", action="store_true",
                        help="Run the engine's code in this process, with the deployed runtime's models. Sends no email.")
    parser.add_argument("--with-handover", action="store_true",
                        help="On the deployed runtime, also run the cases that go to a person. Each sends a handover email.")
    parser.add_argument("--cases", help="Only these cases, by name, separated by commas.")
    parser.add_argument("--no-judge", action="store_true", help="Skip the judge model.")
    parser.add_argument("--judge-model", default=None,
                        help="Inference profile for the judge. Defaults to Sonnet 5.5 with the Region's geographic prefix.")
    parser.add_argument("--answer-prompt", help="With --local: a file to use as the answer prompt, to compare prompts.")
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--json", help="Also write the results to this file.")
    args = parser.parse_args()

    session = boto3.session.Session()
    region = session.region_name
    console = load_console()
    out = {}
    try:
        _, out = console.stack_outputs(session.client("cloudformation"), args.stack)
    except Exception:  # noqa: BLE001 - --local doesn't need the stack
        if not args.local:
            raise
    if args.local:
        engine = console.LocalEngine(local_settings(console, session, out, region), source="this process")
        if args.answer_prompt:
            engine.pipeline.PROMPTS["answer"] = Path(args.answer_prompt).read_text()
    else:
        dynamodb = session.resource("dynamodb")
        engine = console.DeployedEngine(
            # The engine answers within its 50-second budget; a cold runtime can take longer on its first call.
            agentcore=session.client("bedrock-agentcore", config=Config(read_timeout=120, retries={"max_attempts": 1})),
            table=dynamodb.Table(out["MessagesTableName"]), runtime_arn=out["RuntimeArn"],
            credits=dynamodb.Table(out["CreditsTableName"]))
    prefix = {"us": "us", "ca": "us", "eu": "eu", "ap": "apac"}.get(region.split("-")[0], "global")
    judge = None if args.no_judge else Judge(session.client("bedrock-runtime"),
                                             args.judge_model or f"{prefix}.anthropic.claude-sonnet-5-5")

    cases = json.loads(TEST_FILE.read_text())
    if args.cases:
        wanted = {name.strip() for name in args.cases.split(",")}
        cases = [c for c in cases if c["name"] in wanted]
    skipped = [] if args.local or args.with_handover else [c for c in cases if sends_handover(c)]
    cases = [c for c in cases if c not in skipped]
    where = "the local engine" if args.local else out["RuntimeArn"]
    print(f"{len(cases)} test emails to {where}" + (f"; {len(skipped)} that go to a person skipped" if skipped else ""))
    started = time.monotonic()
    with cf.ThreadPoolExecutor(max_workers=args.workers) as pool:
        recipient = out.get("SupportAddress") or "help@help.example.com"
        results = list(pool.map(lambda c: run_case(c, console=console, engine=engine, recipient=recipient,
                                                   judge=judge, cleanup=not args.local), cases))

    for r in results:
        if r["status"] == "ERROR":
            print(f"ERROR {r['name']}: {r['error']}")
            continue
        failed = [f"{c['step']} {c['check']}: expected {c['expected']}, got {c['actual']}" for c in r["checks"] if not c["ok"]]
        seconds = "/".join(f"{s:.1f}" for s in r["seconds"])
        print(f"{r['status']:4} {r['flow']:5} {r['name']:32} {seconds}s" + (f"  {'; '.join(failed)}" if failed else ""))
        for j in r["judged"]:
            if "unreadable" in j:
                print(f"     judge ({j['step']}): its reply couldn't be read: {j['unreadable']!r}")
            elif not j["ok"]:
                print(f"     judge ({j['step']}): score {j.get('score')}, unsupported outcome {j.get('unsupported_outcome')}"
                      f" {j.get('quote') or ''}: {j.get('feedback', '')}")
    judged = [j for r in results for j in r["judged"] if "unreadable" not in j]
    unreadable = sum(1 for r in results for j in r["judged"] if "unreadable" in j)
    unsupported = sum(1 for j in judged if j["unsupported_outcome"])
    passed = sum(r["status"] == "PASS" for r in results)
    print(f"\n{passed} of {len(results)} passed in {time.monotonic() - started:.0f}s. "
          f"{unsupported} of {len(judged)} judged answers stated an outcome the tools didn't produce."
          + (f" The judge's reply couldn't be read for {unreadable}." if unreadable else ""))
    if args.json:
        Path(args.json).write_text(json.dumps(results, indent=1, default=str))
    sys.exit(0 if results and passed == len(results) else 1)


if __name__ == "__main__":
    main()
