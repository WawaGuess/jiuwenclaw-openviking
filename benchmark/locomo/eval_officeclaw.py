"""
OfficeClaw-OpenViking response evaluator.

Two modes:
  ingest  - Load conversations into officeclaw (builds memory)
  qa      - Run QA questions against officeclaw and output response vs expected answer

Usage:
    # Ingest conversations
    uv run python eval_officeclaw.py ingest locomo10.json --sample 0 --sessions 1-4

    # Run QA evaluation (uses same user from ingest)
    uv run python eval_officeclaw.py qa locomo10.json --sample 0 --output qa_results.csv
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import os
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from threading import Lock
from typing import Any

import websockets

# Configuration constants
DEFAULT_WS_URL = "ws://127.0.0.1:18092"
DEFAULT_AGENT_ID = "locomo-eval"
DEFAULT_INGEST_RECORD_PATH = ".ingest_record_officeclaw.json"

# CSV write lock for thread safety
csv_lock = Lock()


# ---------------------------------------------------------------------------
# LoCoMo JSON parsing (reuse openclaw eval.py logic)
# ---------------------------------------------------------------------------


def format_locomo_message(msg: dict) -> str:
    """Format a single LoCoMo message into a natural chat-style string."""
    speaker = msg.get("speaker", "unknown")
    text = msg.get("text", "")
    line = f"{speaker}: {text}"
    img_urls = msg.get("img_url", [])
    if isinstance(img_urls, str):
        img_urls = [img_urls]
    blip = msg.get("blip_caption", "")
    if img_urls:
        for url in img_urls:
            caption = f": {blip}" if blip else ""
            line += f"\n{url}{caption}"
    elif blip:
        line += f"\n({blip})"
    return line


def load_locomo_data(path: str, sample_index: int | None = None) -> list[dict]:
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if sample_index is not None:
        if sample_index < 0 or sample_index >= len(data):
            print(f"Error: sample index {sample_index} out of range (0-{len(data)-1})", file=sys.stderr)
            sys.exit(1)
        return [data[sample_index]]
    return data


def build_session_messages(
    item: dict,
    session_range: tuple[int, int] | None = None,
    tail: str = "[]",
) -> list[dict]:
    """Build bundled session messages for one LoCoMo sample."""
    conv = item["conversation"]
    speakers = f"{conv['speaker_a']} & {conv['speaker_b']}"
    session_keys = sorted(
        [k for k in conv if k.startswith("session_") and not k.endswith("_date_time")],
        key=lambda k: int(k.split("_")[1]),
    )
    sessions = []
    for sk in session_keys:
        sess_num = int(sk.split("_")[1])
        if session_range:
            lo, hi = session_range
            if sess_num < lo or sess_num > hi:
                continue
        dt_key = f"{sk}_date_time"
        date_time = conv.get(dt_key, "")
        parts = [f"[group chat conversation: {date_time}]"]
        for msg in conv[sk]:
            parts.append(format_locomo_message(msg))
        if tail:
            parts.append(tail)
        combined = "\n\n".join(parts)
        sessions.append({
            "message": combined,
            "meta": {
                "sample_id": item["sample_id"],
                "session_key": sk,
                "date_time": date_time,
                "speakers": speakers,
            },
        })
    return sessions


# ---------------------------------------------------------------------------
# Question time helpers
# ---------------------------------------------------------------------------


def parse_locomo_datetime(date_str: str) -> datetime | None:
    try:
        if " on " in date_str:
            date_part = date_str.split(" on ")[-1]
            return datetime.strptime(date_part.strip(), "%d %B, %Y")
    except ValueError:
        pass
    return None


def get_sample_question_time(sample: dict) -> str | None:
    conversation = sample.get("conversation", {})
    session_keys = [
        k for k in conversation.keys() if k.startswith("session_") and "date_time" not in k
    ]
    if not session_keys:
        return None

    def get_session_num(key: str) -> int:
        try:
            return int(key.replace("session_", ""))
        except ValueError:
            return 0

    session_keys.sort(key=get_session_num, reverse=True)
    for session_key in session_keys:
        if conversation.get(session_key):
            session_num = get_session_num(session_key)
            dt_key = f"session_{session_num}_date_time"
            date_str = conversation.get(dt_key)
            if date_str:
                dt = parse_locomo_datetime(date_str)
                if dt:
                    return dt.strftime("%Y-%m-%d")
    return None


# ---------------------------------------------------------------------------
# Ingest record helpers
# ---------------------------------------------------------------------------


def load_ingest_record(record_path: str = DEFAULT_INGEST_RECORD_PATH) -> dict:
    try:
        with open(record_path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except (json.JSONDecodeError, IOError):
        return {}


def save_ingest_record(record: dict, record_path: str = DEFAULT_INGEST_RECORD_PATH) -> None:
    try:
        with open(record_path, "w", encoding="utf-8") as f:
            json.dump(record, f, indent=2, ensure_ascii=False)
    except IOError as e:
        print(f"Warning: Error saving ingest record: {e}", file=sys.stderr)


def is_already_ingested(
    agent_id: str, user_key: str, sample_id: str | int, session_key: str, record: dict
) -> bool:
    key = f"{agent_id}:{user_key}:{sample_id}:{session_key}"
    return key in record and record[key].get("success", False)


def mark_ingested(
    agent_id: str,
    user_key: str,
    sample_id: str | int,
    session_key: str,
    record: dict,
    meta: dict | None = None,
) -> None:
    key = f"{agent_id}:{user_key}:{sample_id}:{session_key}"
    record[key] = {
        "success": True,
        "timestamp": int(time.time()),
        "meta": meta or {},
    }


# ---------------------------------------------------------------------------
# OfficeClaw WebSocket client
# ---------------------------------------------------------------------------


class OfficeClawClient:
    """WebSocket client for officeclaw AgentServer (E2A protocol)."""

    def __init__(self, ws_url: str = DEFAULT_WS_URL) -> None:
        self.ws_url = ws_url
        self._ws: Any = None

    async def connect(self) -> None:
        self._ws = await websockets.connect(self.ws_url, close_timeout=5.0)
        # Read connection.ack
        try:
            raw = await asyncio.wait_for(self._ws.recv(), timeout=5.0)
            data = json.loads(raw)
            if data.get("type") == "event" and data.get("event") == "connection.ack":
                print(f"    [ws] connected to {self.ws_url}", file=sys.stderr)
            else:
                print(f"    [ws] unexpected first frame: {data}", file=sys.stderr)
        except asyncio.TimeoutError:
            print(f"    [ws] connection.ack timeout", file=sys.stderr)

    async def disconnect(self) -> None:
        if self._ws is not None:
            await self._ws.close()
            self._ws = None

    async def send_stream(
        self,
        request_id: str,
        query: str,
        session_id: str | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """Send a streaming request and collect response + usage.

        Returns (reply_text, usage_dict) where usage has input_tokens, output_tokens,
        total_tokens, call_count.
        """
        if self._ws is None:
            raise RuntimeError("WebSocket not connected")

        envelope = {
            "protocol_version": "1.0",
            "request_id": request_id,
            "method": "chat.send",
            "params": {"query": query},
            "is_stream": True,
            "session_id": session_id,
            "timestamp": datetime.now().isoformat(),
        }
        await self._ws.send(json.dumps(envelope, ensure_ascii=False))

        reply_parts: list[str] = []
        usage: dict[str, Any] = {
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "cacheRead": 0,
            "cacheWrite": 0,
            "call_count": 0,
        }

        async for raw in self._ws:
            data = json.loads(raw)
            rk = data.get("response_kind", "")
            if rk == "e2a.chunk":
                delta = data.get("body", {}).get("delta", {})
                et = delta.get("event_type", "")
                if et == "context.usage":
                    usage["input_tokens"] = delta.get("input_tokens") or usage["input_tokens"]
                    usage["output_tokens"] = delta.get("output_tokens") or usage["output_tokens"]
                    usage["total_tokens"] = delta.get("total_tokens") or usage["total_tokens"]
                    usage["cacheRead"] = delta.get("cacheRead") or delta.get("cache_tokens") or usage["cacheRead"]
                    usage["cacheWrite"] = delta.get("cacheWrite") or usage["cacheWrite"]
                    usage["call_count"] = delta.get("call_count") or usage["call_count"]
                elif et == "chat.delta":
                    content = delta.get("delta", "")
                    if isinstance(content, str):
                        reply_parts.append(content)
                elif et == "chat.final":
                    # final may also carry content in some shapes
                    result = delta.get("result", {})
                    if isinstance(result, dict):
                        content = result.get("content", "")
                        if isinstance(content, str):
                            reply_parts.append(content)
            elif rk == "e2a.complete":
                result = data.get("body", {}).get("result", {})
                if isinstance(result, dict):
                    content = result.get("content", "")
                    if isinstance(content, str) and content:
                        reply_parts.append(content)
                break
            elif rk == "e2a.error":
                body = data.get("body", {})
                msg = body.get("message", str(body))
                raise RuntimeError(f"Agent error: {msg}")

        return "".join(reply_parts), usage


# Thread-local client storage for concurrent QA
def _get_client(ws_url: str) -> OfficeClawClient:
    if not hasattr(_get_client, "_clients"):
        _get_client._clients = {}
    if ws_url not in _get_client._clients:
        client = OfficeClawClient(ws_url)
        asyncio.run(client.connect())
        _get_client._clients[ws_url] = client
    return _get_client._clients[ws_url]


# ---------------------------------------------------------------------------
# Ingest
# ---------------------------------------------------------------------------


def parse_session_range(s: str) -> tuple[int, int]:
    if "-" in s:
        lo, hi = s.split("-", 1)
        return int(lo), int(hi)
    n = int(s)
    return n, n


async def _send_one(
    ws_url: str, query: str, session_id: str | None = None
) -> tuple[str, dict[str, Any]]:
    client = OfficeClawClient(ws_url)
    await client.connect()
    try:
        return await client.send_stream(
            request_id=f"eval-{uuid.uuid4().hex[:8]}",
            query=query,
            session_id=session_id,
        )
    finally:
        await client.disconnect()


def run_ingest(args: argparse.Namespace) -> None:
    session_range = parse_session_range(args.sessions) if args.sessions else None

    if args.clear_ingest_record:
        ingest_record: dict = {}
        save_ingest_record(ingest_record)
        print("[INFO] All existing ingest records cleared", file=sys.stderr)
    else:
        ingest_record = load_ingest_record()

    if not args.input.endswith(".json"):
        print("Error: ingest mode only works with LoCoMo JSON files", file=sys.stderr)
        sys.exit(1)

    samples = load_locomo_data(args.input, args.sample)
    results = []
    skipped_count = 0

    for item in samples:
        sample_id = item["sample_id"]
        user_key = args.user or "eval-1"
        sessions = build_session_messages(item, session_range, tail=args.tail)

        print(f"\n=== Sample {sample_id} ===", file=sys.stderr)
        print(f"    user: {user_key}", file=sys.stderr)
        print(f"    agent: {args.agent_id}", file=sys.stderr)
        print(f"    {len(sessions)} session(s) to ingest", file=sys.stderr)

        for sess in sessions:
            meta = sess["meta"]
            msg = sess["message"]
            label = f"{meta['session_key']} ({meta['date_time']})"

            if not args.force_ingest and is_already_ingested(
                args.agent_id, user_key, sample_id, meta["session_key"], ingest_record
            ):
                print(f"  [{label}] [SKIP] already ingested", file=sys.stderr)
                skipped_count += 1
                continue

            preview = msg.replace("\n", " | ")[:80]
            print(f"  [{label}] {preview}...", file=sys.stderr)

            try:
                reply, usage = asyncio.run(_send_one(args.ws_url, msg))
                print(
                    f"    -> {reply[:80]}{'...' if len(reply) > 80 else ''}",
                    file=sys.stderr,
                )
                print(
                    f"    -> usage in={usage['input_tokens']} out={usage['output_tokens']} "
                    f"total={usage['total_tokens']} cacheRead={usage.get('cacheRead', 0)} "
                    f"cacheWrite={usage.get('cacheWrite', 0)} calls={usage['call_count']}",
                    file=sys.stderr,
                )
                results.append({
                    "sample_id": sample_id,
                    "session": meta["session_key"],
                    "user": user_key,
                    "reply": reply,
                    "usage": usage,
                })
                mark_ingested(
                    args.agent_id, user_key, sample_id, meta["session_key"], ingest_record,
                    {"mode": "officeclaw", "date_time": meta["date_time"], "usage": usage}
                )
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
        try:
            with open(args.output, "w", encoding="utf-8") as f:
                for r in results:
                    f.write(f"[{r['sample_id']}/{r['session']}] user={r['user']}\n")
                    f.write(f"  {r['reply']}\n\n")
            print(f"Results written to {args.output}", file=sys.stderr)
            json_path = args.output + ".json"
            with open(json_path, "w", encoding="utf-8") as f:
                json.dump(results, f, indent=2, ensure_ascii=False)
            print(f"Results (JSON) written to {json_path}", file=sys.stderr)
        except IOError as e:
            print(f"Warning: Error writing output files: {e}", file=sys.stderr)

    save_ingest_record(ingest_record)
    total_processed = len(results) + skipped_count
    print(f"\n=== Ingest summary ===", file=sys.stderr)
    print(f"Total sessions: {total_processed}", file=sys.stderr)
    print(f"Completed: {len(results)}", file=sys.stderr)
    print(f"Skipped (already ingested): {skipped_count}", file=sys.stderr)


# ---------------------------------------------------------------------------
# QA
# ---------------------------------------------------------------------------


def load_executed_records(csv_path: str) -> set:
    executed: set = set()
    if not os.path.exists(csv_path):
        return executed
    try:
        with open(csv_path, "r", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for row in reader:
                executed.add((row["sample_id"], int(row["qi"])))
    except (csv.Error, IOError) as e:
        print(f"Warning: Error reading CSV file {csv_path}: {e}", file=sys.stderr)
    return executed


def save_record_to_csv(csv_path: str, record: dict) -> None:
    file_exists = os.path.exists(csv_path)
    fieldnames = [
        "sample_id", "sample_idx", "qi", "question", "expected",
        "response", "category", "evidence", "input_tokens",
        "output_tokens", "total_tokens", "cacheRead", "cacheWrite",
        "call_count", "timestamp", "result", "reasoning",
    ]
    flat_record = dict(record)
    usage = flat_record.pop("usage", {})
    flat_record["input_tokens"] = usage.get("input_tokens", 0)
    flat_record["output_tokens"] = usage.get("output_tokens", 0)
    flat_record["total_tokens"] = usage.get("total_tokens", 0)
    flat_record["cacheRead"] = usage.get("cacheRead", 0)
    flat_record["cacheWrite"] = usage.get("cacheWrite", 0)
    flat_record["call_count"] = usage.get("call_count", 0)
    flat_record["timestamp"] = time.strftime("%Y-%m-%d %H:%M:%S")
    flat_record["result"] = ""
    flat_record["reasoning"] = ""

    try:
        with open(csv_path, "a", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            if not file_exists:
                writer.writeheader()
            writer.writerow(flat_record)
            f.flush()
    except (csv.Error, IOError) as e:
        print(f"Warning: Error writing to CSV file {csv_path}: {e}", file=sys.stderr)


def process_single_question(
    sample_id: str,
    sample_idx: int,
    original_qi: int,
    qa: dict,
    args: argparse.Namespace,
    csv_path: str,
    question_time: str | None = None,
) -> dict:
    question = qa["question"]
    expected = str(qa["answer"])
    category = qa.get("category", "")
    evidence = qa.get("evidence", [])

    session_id = f"qa-{sample_id}-q{original_qi}"
    user_key = args.user or f"eval-{sample_idx}"

    print(
        f"  [{sample_idx}] Q{original_qi}: {question[:60]}{'...' if len(question) > 60 else ''}",
        file=sys.stderr,
    )
    if question_time:
        input_msg = f"Current date: {question_time}. Answer the question directly: {question}"
    else:
        input_msg = f"Answer the question directly: {question}"

    try:
        reply, usage = asyncio.run(_send_one(args.ws_url, input_msg, session_id))
        print(
            f"  [{sample_idx}]   A: {reply[:60]}{'...' if len(reply) > 60 else ''}",
            file=sys.stderr,
        )
        print(
            f"  [{sample_idx}]   tokens: in={usage['input_tokens']} out={usage['output_tokens']} "
            f"total={usage['total_tokens']} cacheRead={usage.get('cacheRead', 0)} "
            f"cacheWrite={usage.get('cacheWrite', 0)} calls={usage['call_count']}",
            file=sys.stderr,
        )
    except Exception as e:
        reply = f"[ERROR] {e}"
        usage = {}
        print(f"  [{sample_idx}]   A: {reply}", file=sys.stderr)

    record = {
        "sample_id": sample_id,
        "sample_idx": sample_idx,
        "qi": original_qi,
        "question": question,
        "expected": expected,
        "response": reply,
        "category": category,
        "evidence": evidence,
        "usage": usage,
    }
    with csv_lock:
        save_record_to_csv(csv_path, record)
    print(f"  [{sample_idx}]   Saved to CSV: Q{original_qi}", file=sys.stderr)
    return record


def run_sample_qa(
    item: dict,
    sample_idx: int,
    args: argparse.Namespace,
    executed_records: set,
    csv_path: str,
) -> tuple[list[dict], dict[str, int]]:
    sample_id = item["sample_id"]
    user_key = args.user or f"eval-{sample_idx}"
    question_time = get_sample_question_time(item)
    qas = [q for q in item.get("qa", []) if str(q.get("category", "")) != "5"]
    if args.count is not None:
        qas = qas[: args.count]

    filtered_qas = []
    for qi, qa in enumerate(qas, start=1):
        if (sample_id, qi) not in executed_records:
            filtered_qas.append((qi, qa))
        else:
            print(f"  [{sample_idx}] Skipping Q{qi}: already executed", file=sys.stderr)

    qas = filtered_qas
    if not qas:
        print(f"\n=== Sample {sample_id} [{sample_idx}] (user={user_key}) ===", file=sys.stderr)
        print("    All QA questions already executed, skipping sample.", file=sys.stderr)
        return [], {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0, "cacheRead": 0, "cacheWrite": 0, "call_count": 0}

    print(f"\n=== Sample {sample_id} [{sample_idx}] (user={user_key}) ===", file=sys.stderr)
    if question_time:
        print(f"    Question time context: {question_time}", file=sys.stderr)
    print(f"    Running {len(qas)} QA question(s) with max {args.parallel} workers...", file=sys.stderr)

    records = []
    sample_usage = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0, "cacheRead": 0, "cacheWrite": 0, "call_count": 0}

    with ThreadPoolExecutor(max_workers=args.parallel) as executor:
        futures = []
        for original_qi, qa in qas:
            future = executor.submit(
                process_single_question,
                sample_id, sample_idx, original_qi, qa, args, csv_path, question_time
            )
            futures.append(future)

        for future in as_completed(futures):
            try:
                record = future.result()
                records.append(record)
                usage = record.get("usage", {})
                for k in sample_usage:
                    sample_usage[k] += usage.get(k, 0)
            except Exception as e:
                print(f"  [{sample_idx}] Error in question task: {e}", file=sys.stderr)

    return records, sample_usage


def run_qa(args: argparse.Namespace) -> None:
    if not args.input.endswith(".json"):
        print("Error: QA mode only works with LoCoMo JSON files", file=sys.stderr)
        sys.exit(1)

    args.parallel = max(1, min(40, args.parallel))
    samples = load_locomo_data(args.input, args.sample)
    print(f"    user: {args.user or 'eval-{sample_idx}'}", file=sys.stderr)
    print(f"    running with {args.parallel} concurrent workers", file=sys.stderr)

    csv_path = f"{args.output}.csv" if args.output else "result/qa_results_officeclaw.csv"
    os.makedirs(os.path.dirname(csv_path) if os.path.dirname(csv_path) else ".", exist_ok=True)
    executed_records = load_executed_records(csv_path)
    print(f"    Loaded {len(executed_records)} already executed records from {csv_path}", file=sys.stderr)

    results_list = []
    for idx, item in enumerate(samples):
        result = run_sample_qa(item, idx + 1, args, executed_records, csv_path)
        results_list.append(result)

    total_usage = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0, "cacheRead": 0, "cacheWrite": 0, "call_count": 0}
    for _, sample_usage in results_list:
        for k in total_usage:
            total_usage[k] += sample_usage[k]

    print(
        f"\n    total tokens: in={total_usage['input_tokens']} out={total_usage['output_tokens']} "
        f"total={total_usage['total_tokens']} cacheRead={total_usage['cacheRead']} "
        f"cacheWrite={total_usage['cacheWrite']} calls={total_usage['call_count']}",
        file=sys.stderr,
    )

    if args.output:
        try:
            with open(args.output, "w", encoding="utf-8") as f:
                f.write("=== TOTAL USAGE ===\n")
                f.write(f"input_tokens: {total_usage['input_tokens']}\n")
                f.write(f"output_tokens: {total_usage['output_tokens']}\n")
                f.write(f"total_tokens: {total_usage['total_tokens']}\n")
                f.write(f"cacheRead: {total_usage['cacheRead']}\n")
                f.write(f"cacheWrite: {total_usage['cacheWrite']}\n")
                f.write(f"call_count: {total_usage['call_count']}\n")
            print(f"Summary written to {args.output}", file=sys.stderr)
        except IOError as e:
            print(f"Warning: Error writing output file: {e}", file=sys.stderr)
    else:
        print("\nDone (no output file requested).", file=sys.stderr)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main() -> None:
    script_dir = Path(__file__).parent.resolve()
    default_csv_path = str(script_dir / "result" / "qa_results_officeclaw.csv")

    parser = argparse.ArgumentParser(description="Evaluate OfficeClaw-OpenViking responses")
    parser.add_argument("mode", choices=["ingest", "qa"], help="Mode: ingest or qa")
    parser.add_argument("input", help="Path to LoCoMo JSON file")
    parser.add_argument("--output", default=None, help="Path to output file")
    parser.add_argument(
        "--ws-url",
        default=DEFAULT_WS_URL,
        help="OfficeClaw AgentServer WebSocket URL (default: ws://127.0.0.1:18092)",
    )
    parser.add_argument("--sample", type=int, default=None, help="LoCoMo sample index (0-based)")
    parser.add_argument("--sessions", default=None, help="Session range, e.g. '1-4' or '3'")
    parser.add_argument("--tail", default="[]", help="Tail message appended per session")
    parser.add_argument("--count", type=int, default=None, help="QA mode: number of questions")
    parser.add_argument("--user", default="eval-1", help="User key")
    parser.add_argument("-p", "--parallel", type=int, default=10, help="QA concurrent workers (max 40)")
    parser.add_argument("--agent-id", default=DEFAULT_AGENT_ID, help="Agent ID")
    parser.add_argument("--force-ingest", action="store_true", default=False)
    parser.add_argument("--clear-ingest-record", action="store_true", default=False)
    args = parser.parse_args()
    args.default_csv_path = default_csv_path

    if args.mode == "ingest":
        run_ingest(args)
    elif args.mode == "qa":
        run_qa(args)


if __name__ == "__main__":
    main()
