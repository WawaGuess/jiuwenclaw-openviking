# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

"""JiuwenClaw benchmark runner based on openclaw-eval.

Assumes openclaw-eval is a sibling directory:
    H:/OfficeClaw/openclaw-eval

Usage:
    # 1. Start jiuwenclaw agentserver with eval adapter enabled
    cd jiuwenclaw
    JIUWENCLAW_EVAL_ADAPTER=1 python -m jiuwenclaw.app_agentserver

    # 2. Run benchmark (from jiuwenclaw root)
    python scripts/run_benchmark_jiuwen.py ingest ../openclaw-eval/locomo10_small.json --sessions 1-4
    python scripts/run_benchmark_jiuwen.py qa ../openclaw-eval/locomo10_small.json --user <UUID>
    python scripts/run_benchmark_jiuwen.py judge output/ov_answers.txt.json

Differences from upstream run_benchmark.py:
    - Automatically calls POST /reset after each session during ingest.
    - Expects eval adapter at http://127.0.0.1:18790 by default.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path

# Make openclaw-eval importable
# run_benchmark_jiuwen.py lives at <repo>/jiuwenclaw/scripts/ ; openclaw-eval is sibling of repo root.
_OPENCLAW_EVAL_DIR = Path(__file__).resolve().parent.parent.parent.parent / "openclaw-eval"
if str(_OPENCLAW_EVAL_DIR) not in sys.path:
    sys.path.insert(0, str(_OPENCLAW_EVAL_DIR))

import requests
from eval import (
    build_session_messages,
    format_locomo_message,
    load_locomo_data,
    parse_session_range,
    send_message,
    send_message_with_retry,
)
from judge_util import grade_answers, load_answers


def _reset_session(base_url: str, user: str) -> None:
    """Call eval adapter /reset to sync-commit OpenViking and clear session state."""
    try:
        resp = requests.post(
            f"{base_url}/reset",
            json={"user": user},
            timeout=10,
        )
        if resp.status_code >= 400:
            print(f"    [reset] warning: HTTP {resp.status_code}", file=sys.stderr)
    except Exception as e:
        print(f"    [reset] failed: {e}", file=sys.stderr)


def run_ingest(args):
    """Run ingest phase - load conversations into JiuwenClaw."""
    session_range = parse_session_range(args.sessions) if args.sessions else None
    samples = load_locomo_data(args.input, args.sample)
    results = []

    for item in samples:
        sample_id = item["sample_id"]
        user_key = args.user or f"eval-{sample_id}"
        sessions = build_session_messages(item, session_range, tail=args.tail)

        print(f"\n=== Sample {sample_id} ===", file=sys.stderr)
        print(f"    user: {user_key}", file=sys.stderr)
        print(f"    {len(sessions)} session(s) to ingest", file=sys.stderr)

        for sess in sessions:
            meta = sess["meta"]
            msg = sess["message"]
            label = f"{meta['session_key']} ({meta['date_time']})"

            preview = msg.replace("\n", " | ")[:80]
            print(f"  [{label}] {preview}...", file=sys.stderr)

            try:
                reply, usage = send_message(args.base_url, args.token, user_key, msg)
                print(f"    -> {reply[:80]}{'...' if len(reply) > 80 else ''}", file=sys.stderr)
                results.append({
                    "sample_id": sample_id,
                    "session": meta["session_key"],
                    "user": user_key,
                    "reply": reply,
                    "usage": usage,
                })

                # Session boundary reset for JiuwenClaw
                if args.reset:
                    _reset_session(args.base_url, user_key)

            except Exception as e:
                print(f"    -> [ERROR] {e}", file=sys.stderr)
                results.append({
                    "sample_id": sample_id,
                    "session": meta["session_key"],
                    "user": user_key,
                    "reply": f"[ERROR] {e}",
                    "usage": {},
                })

    if args.output:
        with open(args.output, "w", encoding="utf-8") as f:
            for r in results:
                f.write(f"[{r['sample_id']}/{r['session']}] user={r['user']}\n")
                f.write(f"  {r['reply']}\n\n")
        print(f"Results written to {args.output}", file=sys.stderr)

        json_path = args.output + ".json"
        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(results, f, indent=2, ensure_ascii=False)
        print(f"Results (JSON) written to {json_path}", file=sys.stderr)


async def run_sample_qa(item, sample_idx, args, semaphore):
    """Process QA for a single sample."""
    sample_id = item["sample_id"]
    user_key = args.user or f"eval-{sample_id}"
    qas = [q for q in item.get("qa", []) if str(q.get("category", "")) != "5"]
    if args.count is not None:
        qas = qas[:args.count]

    jsonl_path = f"{args.output}.{sample_idx}.jsonl" if args.output else None

    sample_usage = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
    records = []

    async with semaphore:
        print(f"\n=== Sample {sample_id} [{sample_idx}] (user={user_key}) ===", file=sys.stderr)
        print(f"    Running {len(qas)} QA question(s)...", file=sys.stderr)

        jsonl_file = open(jsonl_path, "w", encoding="utf-8") if jsonl_path else None
        try:
            for qi, qa in enumerate(qas, start=1):
                question = qa["question"]
                expected = str(qa["answer"])
                category = qa.get("category", "")
                evidence = qa.get("evidence", [])

                print(f"  [{sample_idx}] Q{qi}/{len(qas)}: {question[:60]}...", file=sys.stderr)

                try:
                    response, usage = await asyncio.to_thread(
                        send_message_with_retry,
                        args.base_url, args.token, user_key, question,
                    )
                    print(f"  [{sample_idx}]   A: {response[:60]}...", file=sys.stderr)
                    print(f"  [{sample_idx}]   tokens: in={usage.get('input_tokens',0)} out={usage.get('output_tokens',0)}", file=sys.stderr)

                    for k in sample_usage:
                        sample_usage[k] += usage.get(k, 0)
                except Exception as e:
                    response = f"[ERROR] {e}"
                    usage = {}
                    print(f"  [{sample_idx}]   A: {response}", file=sys.stderr)

                record = {
                    "sample_id": sample_id,
                    "sample_idx": sample_idx,
                    "qi": qi,
                    "question": question,
                    "expected": expected,
                    "response": response,
                    "category": category,
                    "evidence": evidence,
                    "usage": usage,
                }
                records.append(record)

                if jsonl_file:
                    jsonl_file.write(json.dumps(record, ensure_ascii=False) + "\n")
                    jsonl_file.flush()

        finally:
            if jsonl_file:
                jsonl_file.close()
                print(f"    [{sample_idx}] written to {jsonl_path}", file=sys.stderr)

    return records, sample_usage


def run_qa(args):
    """Run QA phase - send questions and get responses."""
    if not args.input.endswith(".json"):
        print("Error: QA mode only works with LoCoMo JSON files", file=sys.stderr)
        sys.exit(1)

    samples = load_locomo_data(args.input, args.sample)
    parallel = min(args.parallel, 10)
    print(f"    user: {args.user or 'eval-{sample_idx}'}", file=sys.stderr)
    print(f"    parallel: {parallel}", file=sys.stderr)

    async def _run():
        semaphore = asyncio.Semaphore(parallel)
        tasks = [
            run_sample_qa(item, idx + 1, args, semaphore)
            for idx, item in enumerate(samples)
        ]
        return await asyncio.gather(*tasks)

    results_list = asyncio.run(_run())

    total_usage = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
    for _, sample_usage in results_list:
        for k in total_usage:
            total_usage[k] += sample_usage[k]

    print(f"\n    total tokens: in={total_usage['input_tokens']} out={total_usage['output_tokens']} total={total_usage['total_tokens']}", file=sys.stderr)

    if args.output:
        with open(args.output, "w", encoding="utf-8") as f:
            f.write("=== TOTAL USAGE ===\n")
            f.write(f"input_tokens: {total_usage['input_tokens']}\n")
            f.write(f"output_tokens: {total_usage['output_tokens']}\n")
            f.write(f"total_tokens: {total_usage['total_tokens']}\n")
        print(f"Summary written to {args.output}", file=sys.stderr)
    else:
        print("\nDone (no output file requested).", file=sys.stderr)


def run_judge(args):
    """Run judge - grade QA responses using LLM."""
    answers = load_answers(args.input)
    print(f"Loaded {len(answers)} answers from {args.input}", file=sys.stderr)

    graded = asyncio.run(grade_answers(
        answers,
        base_url=args.base_url,
        api_key=args.token,
        model=args.model,
    ))

    correct = sum(1 for g in graded if g["grade"])
    total = len(graded)
    score = correct / total if total > 0 else 0.0

    print(f"\nResults: {correct}/{total} correct ({score:.2%})")

    categories = {}
    for g in graded:
        cat = g.get("category", "unknown")
        categories.setdefault(cat, {"correct": 0, "total": 0})
        categories[cat]["total"] += 1
        if g["grade"]:
            categories[cat]["correct"] += 1

    if len(categories) > 1:
        print("\nPer-category scores:")
        for cat in sorted(categories):
            c = categories[cat]
            pct = c["correct"] / c["total"] if c["total"] > 0 else 0.0
            print(f"  Category {cat}: {c['correct']}/{c['total']} ({pct:.2%})")

    if args.output:
        with open(args.output, "w", encoding="utf-8") as f:
            json.dump(
                {"score": score, "correct": correct, "total": total, "grades": graded},
                f,
                indent=2,
                ensure_ascii=False,
            )
        print(f"\nGrades written to {args.output}", file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(description="JiuwenClaw benchmark runner")
    parser.add_argument(
        "mode",
        choices=["ingest", "qa", "judge"],
        help="Mode: ingest, qa, judge"
    )
    parser.add_argument("input", help="Path to test file")
    parser.add_argument("--output", default=None, help="Path to output file")
    parser.add_argument(
        "--base-url",
        default="http://127.0.0.1:18790",
        help="Eval adapter URL (default: http://127.0.0.1:18790)",
    )
    parser.add_argument(
        "--token",
        default=os.environ.get("OPENCLAW_GATEWAY_TOKEN", "dummy"),
        help="Auth token",
    )
    parser.add_argument("--sample", type=int, default=None, help="Sample index")
    parser.add_argument("--sessions", default=None, help="Session range, e.g. '1-4'")
    parser.add_argument(
        "--tail",
        default="[]",
        help="Tail message appended after conversation",
    )
    parser.add_argument("--count", type=int, default=None, help="QA: number of questions")
    parser.add_argument("--user", default=None, help="QA: user UUID from ingest")
    parser.add_argument("-p", "--parallel", type=int, default=1, help="QA: parallel samples")
    parser.add_argument(
        "--reset",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Ingest: call /reset after each session (default: on)",
    )
    parser.add_argument("--model", default="gpt-4o-mini", help="Judge model")

    args = parser.parse_args()

    if args.mode == "ingest":
        run_ingest(args)
    elif args.mode == "qa":
        run_qa(args)
    elif args.mode == "judge":
        run_judge(args)


if __name__ == "__main__":
    main()
