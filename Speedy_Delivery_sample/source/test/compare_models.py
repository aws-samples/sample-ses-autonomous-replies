#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Time the complaint pipeline's steps on several Bedrock models, and check their answers.

Every step runs on every test complaint with every model setting, in one shuffled run, so each
setting sees the same service conditions. The report gives the median and slowest time per step
and setting, how often the answer matches test_complaints.json, and how often it matches the
model the stack uses today. It also estimates the whole pipeline's time for each pairing of a
small-step setting with a large-step setting.

    python compare_models.py --probe       # one tiny request per setting, to check parameters
    python compare_models.py --repeats 3
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import pathlib
import random
import re
import statistics
import sys
import time
from collections import Counter, defaultdict

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

SOURCE = pathlib.Path(__file__).resolve().parents[1]
AGENT = SOURCE / "agent-code"
sys.path.insert(0, str(AGENT))
import pipeline  # noqa: E402
TEST_FILE = SOURCE / "test" / "test_complaints.json"
TODAY = "opus-4.5 (today)"

SMALL_STEPS = ("main", "sub", "forward", "pii")
LARGE_STEPS = ("summary", "answer")

_today = {"modelId": "eu.anthropic.claude-opus-4-5-20251101-v1:0",
          "inferenceConfig": {"maxTokens": 2048, "temperature": 0.2}}
SMALL_STEP_SETTINGS = {
    TODAY: _today,
    "haiku-5.5 low effort": {"modelId": "eu.anthropic.claude-haiku-5-5",
                             "inferenceConfig": {"maxTokens": 4096},
                             "additionalModelRequestFields": {"output_config": {"effort": "low"}}},
    "haiku-5.5 no thinking": {"modelId": "eu.anthropic.claude-haiku-5-5",
                              "inferenceConfig": {"maxTokens": 2048},
                              "additionalModelRequestFields": {"thinking": {"type": "disabled"}}},
    "sonnet-5.5 low effort": {"modelId": "eu.anthropic.claude-sonnet-5-5",
                              "inferenceConfig": {"maxTokens": 4096},
                              "additionalModelRequestFields": {"output_config": {"effort": "low"}}},
    # Sonnet 5.5 rejects thinking "disabled"; "between_tools" is its way to turn thinking off.
    "sonnet-5.5 no thinking": {"modelId": "eu.anthropic.claude-sonnet-5-5",
                               "inferenceConfig": {"maxTokens": 2048},
                               "additionalModelRequestFields": {"thinking": {"type": "between_tools"}}},
}
LARGE_STEP_SETTINGS = {
    TODAY: _today,
    "opus-5.5 default effort": {"modelId": "eu.anthropic.claude-opus-5-5",
                                "inferenceConfig": {"maxTokens": 8192}},
}

# The pipeline's own prompts, so the benchmark measures what the engine sends.
PROMPTS = {"main": pipeline.PROMPTS["main"], "forward": pipeline.PROMPTS["check"], "pii": pipeline.PROMPTS["pii"],
           "summary": pipeline.PROMPTS["summary"], "answer": pipeline.PROMPTS["answer"]}


def sub_prompt(category: str) -> str:
    return pipeline.sub_prompt([category])


def parse_json(text: str):
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if not match:
        return None
    try:
        return json.loads(match.group())
    except json.JSONDecodeError:
        return None


def request_for(step: str, case: dict) -> tuple[str, str]:
    text = case["payload"]["emailBody"]
    if step == "sub":
        return sub_prompt(case["expected_category"]), text
    if step == "forward":
        return PROMPTS["forward"], json.dumps({
            "category": case["expected_category"] or "", "subcategory": case["expected_subcategory"] or "",
            "email": text})
    return PROMPTS[step], text


def judge(step: str, case: dict, text: str):
    """(matches the test file, a comparable form of the answer). None where nothing is checked."""
    if step in LARGE_STEPS:
        return None, None
    if step == "pii":
        # The step lists the personal data it finds, and the pipeline replaces it. Scored without the
        # pipeline's own backstop, so the score is the model's.
        redacted = pipeline.redact(case["payload"]["emailBody"], text, backstop=False)
        leaked = [v for v in case.get("pii_values", []) if v.lower() in redacted.lower()]
        return (not leaked and isinstance((parse_json(text) or {}).get("found"), list)), None
    parsed = parse_json(text)
    if parsed is None:
        return False, "unparseable"
    if step == "main":
        categories = sorted(c for c in parsed.get("categories", []) if isinstance(c, str))
        out_of_scope = bool(parsed.get("out_of_scope")) or not categories
        if case["expected_category"] == "Out of Scope":
            return out_of_scope, ("out_of_scope",) if out_of_scope else tuple(categories)
        return case["expected_category"] in categories, tuple(categories)
    if step == "sub":
        got = str(parsed.get("subcategory", "")).strip().lower()
        if not case.get("expected_subcategory"):
            return None, got
        return got == case["expected_subcategory"].lower(), got
    if step == "forward":
        # The check's own job: whether the text needs a person, whatever the category rules say.
        flagged = parsed.get("NeedsForward")
        if not isinstance(flagged, bool):
            return False, "unparseable"
        return flagged is bool(case.get("expected_content_flagged", False)), flagged
    raise ValueError(step)


def ask_model(client, setting: dict, system: str, user: str):
    request = {"modelId": setting["modelId"], "system": [{"text": system}],
               "messages": [{"role": "user", "content": [{"text": user}]}],
               "inferenceConfig": setting["inferenceConfig"]}
    if "additionalModelRequestFields" in setting:
        request["additionalModelRequestFields"] = setting["additionalModelRequestFields"]
    started = time.perf_counter()
    response = client.converse(**request)
    seconds = time.perf_counter() - started
    text = "".join(block["text"] for block in response["output"]["message"]["content"] if "text" in block)
    return text, seconds, response


def probe(client) -> None:
    checks = {**{f"small: {k}": v for k, v in SMALL_STEP_SETTINGS.items()},
              **{f"large: {k}": v for k, v in LARGE_STEP_SETTINGS.items()},
              "haiku-5.5 with temperature 0.2": {"modelId": "eu.anthropic.claude-haiku-5-5",
                                                 "inferenceConfig": {"maxTokens": 256, "temperature": 0.2}},
              "sonnet-5.5 with temperature 0.2": {"modelId": "eu.anthropic.claude-sonnet-5-5",
                                                  "inferenceConfig": {"maxTokens": 256, "temperature": 0.2}}}
    for name, setting in checks.items():
        try:
            text, seconds, _ = ask_model(client, setting, "Answer in one word.", "Say OK.")
            print(f"ACCEPTED  {name}: {text.strip()[:40]!r} in {seconds:.1f}s")
        except ClientError as error:
            print(f"REJECTED  {name}: {error.response['Error']['Code']}: {error.response['Error']['Message'][:200]}")


def build_tasks(cases: list[dict], repeats: int, steps: tuple[str, ...]) -> list[dict]:
    tasks = []
    for repeat in range(repeats):
        for case in cases:
            if case.get("automated") or not case.get("expected_category"):
                continue  # automated mail reaches no model, and a case without a category can't be scored
            out_of_scope = case["expected_category"] == "Out of Scope"
            for step in steps:
                if out_of_scope and step in ("sub", "forward"):
                    continue  # the pipeline doesn't run these for out-of-scope mail
                settings = LARGE_STEP_SETTINGS if step in LARGE_STEPS else SMALL_STEP_SETTINGS
                for name in settings:
                    tasks.append({"repeat": repeat, "case": case["name"], "step": step, "setting": name})
    return tasks


def run_one(client, task: dict, cases_by_name: dict) -> dict:
    case = cases_by_name[task["case"]]
    settings = LARGE_STEP_SETTINGS if task["step"] in LARGE_STEPS else SMALL_STEP_SETTINGS
    system, user = request_for(task["step"], case)
    try:
        text, seconds, response = ask_model(client, settings[task["setting"]], system, user)
    except ClientError as error:
        return {**task, "error": f"{error.response['Error']['Code']}: {error.response['Error']['Message'][:200]}"}
    ok, answer = judge(task["step"], case, text)
    usage = response.get("usage", {})
    return {**task, "seconds": seconds, "latency_ms": response.get("metrics", {}).get("latencyMs"),
            "input_tokens": usage.get("inputTokens"), "output_tokens": usage.get("outputTokens"),
            "ok": ok, "answer": answer, "text": text[:600]}


def percentile(values: list[float], p: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round(p * (len(ordered) - 1)))]


def report(results: list[dict]) -> None:
    errors = [r for r in results if "error" in r]
    done = [r for r in results if "error" not in r]

    # Today's most common answer per complaint and step, to measure agreement against.
    today_answers = defaultdict(Counter)
    for r in done:
        if r["setting"] == TODAY and r["answer"] is not None:
            today_answers[(r["case"], r["step"])][json.dumps(r["answer"])] += 1

    print("\nPer step: seconds per request (median / slowest), answers matching the test file and today's model")
    print(f"{'step':8} {'setting':26} {'n':>3} {'median':>7} {'slowest':>8} {'out tok':>8} {'test file':>10} {'today':>7} {'errors':>6}")
    for step in SMALL_STEPS + LARGE_STEPS:
        settings = LARGE_STEP_SETTINGS if step in LARGE_STEPS else SMALL_STEP_SETTINGS
        for name in settings:
            rows = [r for r in done if r["step"] == step and r["setting"] == name]
            failed = sum(1 for r in errors if r["step"] == step and r["setting"] == name)
            if not rows:
                print(f"{step:8} {name:26} {0:>3} {'-':>7} {'-':>8} {'-':>8} {'-':>10} {'-':>7} {failed:>6}")
                continue
            seconds = [r["seconds"] for r in rows]
            checked = [r for r in rows if r["ok"] is not None]
            matches = f"{sum(r['ok'] for r in checked)}/{len(checked)}" if checked else "n/a"
            agree = [r for r in rows if r["answer"] is not None and today_answers.get((r["case"], step))]
            same = sum(1 for r in agree if json.dumps(r["answer"]) == today_answers[(r["case"], step)].most_common(1)[0][0])
            agreement = f"{same}/{len(agree)}" if agree else "n/a"
            tokens = statistics.median(r["output_tokens"] or 0 for r in rows)
            print(f"{step:8} {name:26} {len(rows):>3} {statistics.median(seconds):>7.1f} {max(seconds):>8.1f} "
                  f"{tokens:>8.0f} {matches:>10} {agreement:>7} {failed:>6}")

    # The pipeline: main, then subcategory and summary together, then PII, forwarding and the
    # answer together. Out-of-scope mail runs main, then summary, then PII on the summary.
    by_key = {(r["repeat"], r["case"], r["step"], r["setting"]): r["seconds"] for r in done}
    print("\nWhole pipeline, estimated from the step times: seconds (median / slowest), and runs over 50 s")
    print(f"{'small steps':26} {'summary and answer':26} {'n':>3} {'median':>7} {'slowest':>8} {'> 50 s':>7}")
    cases = {r["case"] for r in done}
    repeats = {r["repeat"] for r in done}
    for small in SMALL_STEP_SETTINGS:
        for large in LARGE_STEP_SETTINGS:
            totals = []
            for repeat in repeats:
                for case in cases:
                    t = lambda step, s: by_key.get((repeat, case, step, s))
                    if case == "Out of Scope - Travel":
                        parts = [t("main", small), t("summary", large), t("pii", small)]
                        if None not in parts:
                            totals.append(sum(parts))
                        continue
                    parts = [t("main", small), t("sub", small), t("summary", large),
                             t("pii", small), t("forward", small), t("answer", large)]
                    if None in parts:
                        continue
                    main, sub, summary, pii, forward, answer = parts
                    totals.append(main + max(sub, summary) + max(pii, forward, answer))
            if totals:
                over = sum(1 for x in totals if x > 50)
                print(f"{small:26} {large:26} {len(totals):>3} {statistics.median(totals):>7.1f} {max(totals):>8.1f} {over:>7}")

    if errors:
        print(f"\n{len(errors)} requests failed. First few:")
        for r in errors[:5]:
            print(f"  {r['step']} / {r['setting']} / {r['case']}: {r['error']}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--probe", action="store_true", help="Send one tiny request per setting and stop.")
    parser.add_argument("--steps", nargs="+", choices=SMALL_STEPS + LARGE_STEPS, default=list(SMALL_STEPS + LARGE_STEPS),
                        help="Time only these steps. The whole-pipeline estimate needs all of them.")
    parser.add_argument("--output", type=pathlib.Path, default=None, help="Where to write every result as JSON.")
    args = parser.parse_args()

    client = boto3.client("bedrock-runtime", config=Config(
        read_timeout=120, connect_timeout=10, retries={"max_attempts": 1, "mode": "standard"},
        max_pool_connections=max(10, args.workers)))
    print(f"Region {client.meta.region_name}")
    if args.probe:
        probe(client)
        return

    cases = json.loads(TEST_FILE.read_text())
    cases_by_name = {c["name"]: c for c in cases}
    tasks = build_tasks(cases, args.repeats, tuple(args.steps))
    random.Random(args.seed).shuffle(tasks)
    print(f"{len(tasks)} requests, {args.workers} at a time")

    started = time.perf_counter()
    results = []
    with cf.ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = [pool.submit(run_one, client, task, cases_by_name) for task in tasks]
        for count, future in enumerate(cf.as_completed(futures), 1):
            results.append(future.result())
            if count % 50 == 0:
                print(f"  {count}/{len(tasks)} done, {time.perf_counter() - started:.0f}s")
    print(f"Finished in {time.perf_counter() - started:.0f}s")

    output = args.output or pathlib.Path(f"/tmp/compare-models-{time.strftime('%Y%m%d-%H%M%S')}.json")
    output.write_text(json.dumps(results, indent=2))
    print(f"Results: {output}")
    report(results)


if __name__ == "__main__":
    main()
