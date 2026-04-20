#!/usr/bin/env bash
set -euo pipefail

# A/B benchmark runner for JiuwenClaw baseline vs JiuwenClaw+OpenViking (Bash version)

REPO_ROOT="$(cd "$(dirname "$0")" && pwd)"
DATASET="${DATASET:-$REPO_ROOT/../openclaw-eval/locomo10_small.json}"
SESSIONS="${SESSIONS:-1-4}"
CONFIG_PATH="${CONFIG_PATH:-$HOME/.jiuwenclaw/config/config.yaml}"
OUTPUT_DIR="${OUTPUT_DIR:-$REPO_ROOT/benchmark_results}"
PYTHON="${PYTHON:-$REPO_ROOT/.venv/Scripts/python.exe}"
BASE_URL="${BASE_URL:-http://127.0.0.1:18790}"

echo "Repository root: $REPO_ROOT"
echo "Config path: $CONFIG_PATH"
echo "Output dir: $OUTPUT_DIR"
echo "Python: $PYTHON"

mkdir -p "$OUTPUT_DIR"

# Clean up any leftover processes from previous runs
stop_agentserver

set_openviking_enabled() {
    local enabled="$1"
    local v
    if [[ "$enabled" == "true" ]]; then
        v="true"
    else
        v="false"
    fi
    "$PYTHON" - "$CONFIG_PATH" "$v" <<'PY'
import sys
p = sys.argv[1]
v = sys.argv[2]

with open(p, 'r', encoding='utf-8') as f:
    lines = f.readlines()

memory_indent = None
openviking_indent = None
replaced = 0

for i, line in enumerate(lines):
    stripped = line.lstrip()
    indent = len(line) - len(stripped)

    if stripped.startswith('memory:'):
        memory_indent = indent
        continue

    if memory_indent is not None and stripped.startswith('openviking:') and indent > memory_indent:
        openviking_indent = indent
        continue

    if openviking_indent is not None and stripped.startswith('enabled:') and indent > openviking_indent:
        lines[i] = line.split('enabled:')[0] + 'enabled: ' + v + '\n'
        replaced += 1
        break

if replaced == 0:
    print('WARNING: could not find memory.openviking.enabled in config', file=sys.stderr)
    sys.exit(1)

with open(p, 'w', encoding='utf-8') as f:
    f.writelines(lines)
print('replaced', replaced, 'occurrence(s)')
PY
}

clear_session_state() {
    local sessions_dir="$HOME/.jiuwenclaw/agent/sessions"
    local checkpoint_dir="$HOME/.jiuwenclaw/.checkpoint"
    if [[ -d "$sessions_dir" ]]; then
        echo "  [cleanup] removing $sessions_dir"
        rm -rf "$sessions_dir"
    fi
    if [[ -d "$checkpoint_dir" ]]; then
        echo "  [cleanup] removing $checkpoint_dir"
        rm -rf "$checkpoint_dir" || true
    fi
}

wait_for_health() {
    local url="$1"
    local timeout_sec="${2:-120}"
    local start_ts end_ts
    start_ts=$(date +%s)
    while true; do
        if curl -s "$url" | grep -q '"status".*"ok"'; then
            echo "  [server] health OK"
            return 0
        fi
        end_ts=$(date +%s)
        if (( end_ts - start_ts >= timeout_sec )); then
            echo "  [server] health check failed after ${timeout_sec}s"
            return 1
        fi
        sleep 1
    done
}

start_agentserver() {
    local label="$1"
    local log_file="$OUTPUT_DIR/agentserver_${label}.log"
    echo "  [server] starting AgentServer (log: $log_file)"
    export JIUWENCLAW_EVAL_ADAPTER=1
    export JIUWENCLAW_EVAL_ADAPTER_PORT=18790
    export JIUWENCLAW_EVAL_ADAPTER_HOST=127.0.0.1
    cd "$REPO_ROOT"
    nohup "$PYTHON" -m jiuwenclaw.app_agentserver > "$log_file" 2>&1 &
    AGENTSERVER_PID=$!
    echo "  [server] PID $AGENTSERVER_PID"
    sleep 2
}

stop_agentserver() {
    if [[ -n "${AGENTSERVER_PID:-}" ]] && kill -0 "$AGENTSERVER_PID" 2>/dev/null; then
        echo "  [server] stopping AgentServer (PID $AGENTSERVER_PID)"
        kill -9 "$AGENTSERVER_PID" 2>/dev/null || true
        wait "$AGENTSERVER_PID" 2>/dev/null || true
    fi
    # Ensure no leftover processes on agent server port (18092) and eval adapter port (18790)
    local port pids
    for port in 18092 18790; do
        pids=$(netstat -ano 2>/dev/null | grep ":$port" | awk '{print $NF}' | sort -u) || true
        for p in $pids; do
            if [[ "$p" =~ ^[0-9]+$ ]]; then
                echo "  [server] killing leftover PID $p on port $port"
                kill -9 "$p" 2>/dev/null || true
            fi
        done
    done
}

parse_ingest_tokens() {
    local path="$1"
    if [[ ! -f "$path" ]]; then
        echo "0,0,0"
        return
    fi
    "$PYTHON" - "$path" <<'PY'
import json, sys
with open(sys.argv[1], 'r', encoding='utf-8') as f:
    data = json.load(f)
total_in = sum(r.get('usage', {}).get('input_tokens', 0) for r in data)
total_out = sum(r.get('usage', {}).get('output_tokens', 0) for r in data)
total = sum(r.get('usage', {}).get('total_tokens', 0) for r in data)
print(f"{total_in},{total_out},{total}")
PY
}

parse_qa_tokens() {
    local path="$1"
    local in_tok=0 out_tok=0 total_tok=0
    if [[ -f "$path" ]]; then
        while IFS= read -r line; do
            if [[ "$line" =~ input_tokens:[[:space:]]*([0-9]+) ]]; then
                in_tok=$((in_tok + BASH_REMATCH[1]))
            fi
            if [[ "$line" =~ output_tokens:[[:space:]]*([0-9]+) ]]; then
                out_tok=$((out_tok + BASH_REMATCH[1]))
            fi
            if [[ "$line" =~ total_tokens:[[:space:]]*([0-9]+) ]]; then
                total_tok=$((total_tok + BASH_REMATCH[1]))
            fi
        done < "$path"
    fi
    echo "$in_tok,$out_tok,$total_tok"
}

parse_judge_score() {
    local path="$1"
    if [[ ! -f "$path" ]]; then
        echo "0,0,0.0"
        return
    fi
    "$PYTHON" - "$path" <<'PY'
import json, sys
with open(sys.argv[1], 'r', encoding='utf-8') as f:
    j = json.load(f)
print(f"{j.get('correct', 0)},{j.get('total', 0)},{j.get('score', 0.0)}")
PY
}

run_benchmark() {
    local label="$1"
    local ov_enabled="$2"

    echo ""
    echo "========================================"
    echo "Benchmark: $label (openviking.enabled=$ov_enabled)"
    echo "========================================"

    set_openviking_enabled "$ov_enabled"
    clear_session_state
    start_agentserver "$label"

    if ! wait_for_health "$BASE_URL/health" 120; then
        stop_agentserver
        return 1
    fi

    local ingest_out="$OUTPUT_DIR/${label}_ingest.txt"
    local ingest_json="${ingest_out}.json"
    local qa_out="$OUTPUT_DIR/${label}_qa.txt"
    local judge_out="$OUTPUT_DIR/${label}_judge.json"

    echo "  [ingest] running ..."
    local ingest_start ingest_end ingest_sec
    ingest_start=$(date +%s)
    "$PYTHON" "$REPO_ROOT/jiuwenclaw/scripts/run_benchmark_jiuwen.py" ingest "$DATASET" --sessions "$SESSIONS" --output "$ingest_out" --base-url "$BASE_URL" || true
    ingest_end=$(date +%s)
    ingest_sec=$((ingest_end - ingest_start))
    echo "  [ingest] elapsed: ${ingest_sec}s"

    echo "  [qa] running ..."
    local qa_start qa_end qa_sec
    qa_start=$(date +%s)
    "$PYTHON" "$REPO_ROOT/jiuwenclaw/scripts/run_benchmark_jiuwen.py" qa "$DATASET" --output "$qa_out" --base-url "$BASE_URL" --parallel 1 || true
    qa_end=$(date +%s)
    qa_sec=$((qa_end - qa_start))
    echo "  [qa] elapsed: ${qa_sec}s"

    echo "  [judge] running ..."
    local merged
    merged="$OUTPUT_DIR/${label}_qa_merged.jsonl"
    rm -f "$merged"
    if compgen -G "$qa_out".*.jsonl > /dev/null; then
        for f in "$qa_out".*.jsonl; do
            cat "$f" >> "$merged"
        done
        "$PYTHON" "$REPO_ROOT/jiuwenclaw/scripts/run_benchmark_jiuwen.py" judge "$merged" --output "$judge_out" || true
    else
        "$PYTHON" "$REPO_ROOT/jiuwenclaw/scripts/run_benchmark_jiuwen.py" judge "${qa_out}.json" --output "$judge_out" || true
    fi

    local itoks
    itoks=$(parse_ingest_tokens "$ingest_json")
    local qatoks
    qatoks=$(parse_qa_tokens "$qa_out")
    local jscore
    jscore=$(parse_judge_score "$judge_out")

    stop_agentserver

    echo "RESULTS:$label:$ov_enabled:$itoks:$qatoks:$jscore:$ingest_sec:$qa_sec"
}

# Run baseline
baseline_line=$(run_benchmark "baseline" "false") || baseline_line=""

# Run OpenViking
ov_line=$(run_benchmark "openviking" "true") || ov_line=""

echo ""
echo "========================================"
echo "Comparison Report"
echo "========================================"
printf "%-12s %8s %8s %10s %12s %12s %10s %10s\n" "Variant" "Correct" "Total" "Accuracy" "QA_InTok" "QA_OutTok" "Ingest(s)" "QA(s)"
printf "%-12s %8s %8s %10s %12s %12s %10s %10s\n" "-------" "-------" "-----" "--------" "--------" "---------" "---------" "------"

print_row() {
    local line="$1"
    local label ov_enabled itoks qatoks jscore ingest_sec qa_sec
    label=$(echo "$line" | awk -F: '{print $2}')
    ov_enabled=$(echo "$line" | awk -F: '{print $3}')
    itoks=$(echo "$line" | awk -F: '{print $4}')
    qatoks=$(echo "$line" | awk -F: '{print $5}')
    jscore=$(echo "$line" | awk -F: '{print $6}')
    ingest_sec=$(echo "$line" | awk -F: '{print $7}')
    qa_sec=$(echo "$line" | awk -F: '{print $8}')

    local in_tok=$(echo "$itoks" | cut -d, -f1)
    local out_tok=$(echo "$qatoks" | cut -d, -f2)
    local correct=$(echo "$jscore" | cut -d, -f1)
    local total=$(echo "$jscore" | cut -d, -f2)
    local score=$(echo "$jscore" | cut -d, -f3)

    local acc="N/A"
    if [[ "$total" -gt 0 ]]; then
        acc=$(printf "%.2f%%" $(echo "$score * 100" | bc -l))
    fi
    printf "%-12s %8s %8s %10s %12s %12s %10s %10s\n" "$label" "$correct" "$total" "$acc" "${in_tok:-0}" "${out_tok:-0}" "${ingest_sec:-0}" "${qa_sec:-0}"
}

[[ -n "$baseline_line" ]] && print_row "$baseline_line"
[[ -n "$ov_line" ]] && print_row "$ov_line"

echo ""
echo "Artifacts saved to: $OUTPUT_DIR"
