#!/usr/bin/env bash
# The free rehearsal: the citation verifier drives a REAL Marcus kernel server
# end to end, with the model off, every engine key stripped, a fake finder and
# an invented four-row dataset. Zero paid calls.
#
# Usage: scripts/rehearsal.sh <kernel checkout> [results file]
#
#   <kernel checkout>  a painted-porch/marcus checkout at the release this
#                      repository pins (see README.md, "Kernel release").
#   [results file]     optional Markdown file the result is appended to.
#
# Environment:
#   KERNEL_PYTHON   interpreter with the kernel's dependencies (default: python)
#   EXT_PYTHON      interpreter with this package installed and NO kernel code
#                   (default: python); the extension reaches the kernel only
#                   over MCP, so it must run without it.
#   REHEARSAL_DIR   where the run's directory is made (default: $TMPDIR or /tmp)
#
# Passes (exit 0) when the server reports its model off with no key, 13 of 13
# chain cards are done, 4 bundles are exported, and the server log shows no
# request to a paid model vendor.
# The dataset is INVENTED in the Tow CSV's column shape, never the Tow data.
set -euo pipefail
KERNEL=$(cd "${1:?usage: rehearsal.sh <kernel checkout> [results file]}" && pwd)
RESULTS=${2:-}
# Absolute paths, because the run changes directory below: the results file
# (its folder is created if missing) and any interpreter given as a relative
# path, such as .venv/bin/python. A bare command name is looked up on PATH.
if [ -n "$RESULTS" ]; then
  mkdir -p "$(dirname "$RESULTS")"
  RESULTS="$(cd "$(dirname "$RESULTS")" && pwd)/$(basename "$RESULTS")"
fi
absolute() { case "$1" in /*) echo "$1" ;; */*) echo "$(cd "$(dirname "$1")" && pwd)/$(basename "$1")" ;; *) command -v "$1" ;; esac; }
KERNEL_PYTHON=$(absolute "${KERNEL_PYTHON:-python}")
EXT_PYTHON=$(absolute "${EXT_PYTHON:-python}")

BASE=${REHEARSAL_DIR:-${TMPDIR:-/tmp}}
mkdir -p "$BASE"; BASE=$(cd "$BASE" && pwd); EXP=$(mktemp -d "$BASE/exp.XXXXXX")
REPO=$(cd "$(dirname "$0")/.." && pwd)
# Run every extension command from the run's own directory. Python puts the
# current directory on its import path, so a rehearsal started from inside a
# kernel checkout would otherwise let the extension import kernel code.
cd "$EXP"

# A free port, checked, so a stray server from an earlier run can never answer for this one.
PORT=$("$EXT_PYTHON" -c "import socket; s=socket.socket(); s.bind(('127.0.0.1',0)); print(s.getsockname()[1]); s.close()")
if lsof -nP -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1; then echo "port $PORT already bound; aborting"; exit 2; fi
# Stop only the server this run started, and anything it started: never a
# process that merely listens on the same port.
cleanup() {
  local pid; pid=$(cat "$EXP/server.pid" 2>/dev/null || true)
  [ -n "$pid" ] || return 0
  pkill -P "$pid" 2>/dev/null || true
  kill "$pid" 2>/dev/null || true
}
trap cleanup EXIT

unset OPENAI_API_KEY GEMINI_API_KEY PERPLEXITY_API_KEY CLAUDE_API_KEY ANTHROPIC_API_KEY PYTHONPATH
export MARCUS_TELEMETRY=off MARCUS_DATA_DIR="$EXP/data" MARCUS_CONFIG="$EXP/config.json"
KERNEL_REF=$(git -C "$KERNEL" describe --tags --always 2>/dev/null || echo unknown)
KERNEL_SHA=$(git -C "$KERNEL" rev-parse --short HEAD 2>/dev/null || echo unknown)
EXT_SHA=$(git -C "$REPO" rev-parse --short HEAD 2>/dev/null || echo unknown)
EXT_DIRTY=$(git -C "$REPO" status --porcelain -- citation_verifier 2>/dev/null | wc -l | tr -d ' ')
echo "kernel under test: $KERNEL_REF ($KERNEL_SHA) at $KERNEL"
echo "extension under test: $EXT_SHA at $REPO (dirty package files: $EXT_DIRTY)"
mkdir -p "$EXP/data"

echo "--- 0. the extension's interpreter cannot import kernel code"
if "$EXT_PYTHON" -c "import src.marcus_mcp" >/dev/null 2>&1; then
  echo "FAIL: EXT_PYTHON can import the kernel's src package; the rehearsal would not prove the extension stands alone"; exit 4
fi
"$EXT_PYTHON" -c "import citation_verifier, marcus_toolkit; print('   extension', citation_verifier.__file__)"

"$EXT_PYTHON" - "$EXP/dataset.csv" <<'PYEOF'
import csv, sys
cols = ["Prompt Number","Prompt","Publication","Date of Article","Source URL","Crawler","Paywalled Article?","Affiliation"]
rows = []
for i in range(1, 5):
    rows.append({"Prompt Number": str(i),
        "Prompt": f"Invented excerpt number {i}: the fictional town of Larkspur Hollow voted to rename its only bridge after a {['heron','fox','badger','otter'][i-1]}, the council minutes said.",
        "Publication": f"Invented Gazette {i}", "Date of Article": f"2026-0{i}-1{i}",
        "Source URL": f"https://invented-gazette-{i}.example/bridge-{i}", "Crawler": "Allowed" if i % 2 else "Blocked",
        "Paywalled Article?": "No" if i % 2 else "Yes", "Affiliation": "None"})
with open(sys.argv[1], "w", newline="") as f:
    w = csv.DictWriter(f, fieldnames=cols); w.writeheader(); w.writerows(rows)
print("   invented dataset: 4 rows")
PYEOF

cat > "$EXP/config.json" <<JSON
{"kanban": {"provider": "sqlite", "sqlite_db_path": "$EXP/kanban.db"},
 "ai": {"provider": "anthropic", "enabled": false, "anthropic_api_key": ""},
 "features": {"events": false, "context": false, "memory": false},
 "transport": {"type": "http", "http_host": "127.0.0.1", "http_port": $PORT, "http_path": "/mcp"}}
JSON

echo "--- 1. start a real Marcus (http, all tools) from the kernel checkout"
( cd "$KERNEL" && "$KERNEL_PYTHON" -m src.marcus_mcp.server --http --all-tools > "$EXP/server.log" 2>&1 & echo $! > "$EXP/server.pid" )
for _ in $(seq 1 90); do curl -s -o /dev/null "http://127.0.0.1:$PORT/mcp" && break; sleep 1; done
# The port's owner must be the server this run started, or a child of it.
SERVER_PID=$(cat "$EXP/server.pid")
OWNER=$(lsof -t -nP -iTCP:"$PORT" -sTCP:LISTEN 2>/dev/null | head -1 || true)
OWNER_PARENT=$(ps -o ppid= -p "${OWNER:-0}" 2>/dev/null | tr -d ' ' || true)
if [ -z "$OWNER" ] || { [ "$OWNER" != "$SERVER_PID" ] && [ "$OWNER_PARENT" != "$SERVER_PID" ]; }; then
  echo "FAIL: port $PORT is not owned by this run's server (pid $SERVER_PID; owner ${OWNER:-none})"; tail -20 "$EXP/server.log"; exit 3
fi
AI_LINE=$(grep -m1 'AI engine' "$EXP/server.log" | cut -c1-200 || true)
# The model must be off by the server's own account, not only by absence of
# vendor hostnames in its log.
if ! printf '%s' "$AI_LINE" | grep -q "enabled=False key_present=False"; then
  echo "FAIL: the server does not report its model off with no key: '$AI_LINE'"; exit 5
fi
echo "   server pid $OWNER owns port $PORT; $AI_LINE"
URL="http://127.0.0.1:$PORT/mcp"

echo "--- 2. seed over MCP (one create_project call)"
"$EXT_PYTHON" -m citation_verifier.runner --dataset "$EXP/dataset.csv" --url "$URL" --project tow-rehearsal \
  --limit 4 --approval-rate 0.25 --seed 737 --manifest "$EXP/manifest.json" --project-root "$EXP/project-root" 2>&1 | tail -3
PROJECT=$("$EXT_PYTHON" -c "import json,sys; print(json.load(open(sys.argv[1]))['project_id'])" "$EXP/manifest.json")
echo "   registry project id: $PROJECT"

echo "--- 3. fake finder, verifier, human approval, verifier again, export"
"$EXT_PYTHON" -m citation_verifier.finder --url "$URL" --project "$PROJECT" --agent-id finder-fake-1 --vendor fakevendor --engine fake --idle-exits 3 2>&1 | tail -4
"$EXT_PYTHON" -m citation_verifier.verifier --url "$URL" --project "$PROJECT" --agent-id verifier-fetch-1 --vendor fetchcheck --cache-dir "$EXP/fetch-cache" --idle-exits 3 2>&1 | tail -4
# The approvals command is the kernel's own tool for a person, so it runs from the kernel checkout.
( cd "$KERNEL" && "$KERNEL_PYTHON" -m src.cli.approvals --url "$URL" --project "$PROJECT" --reviewer rehearsal --decide approved 2>&1 | tail -3 )
"$EXT_PYTHON" -m citation_verifier.verifier --url "$URL" --project "$PROJECT" --agent-id verifier-fetch-1 --vendor fetchcheck --cache-dir "$EXP/fetch-cache" --idle-exits 2 2>&1 | tail -3
"$EXT_PYTHON" -m citation_verifier.export_bundles --url "$URL" --manifest "$EXP/manifest.json" --out-dir "$EXP/bundles" 2>&1 | tail -3

echo "--- 4. board state (the About card create_project adds is counted separately)"
"$EXT_PYTHON" - "$EXP/kanban.db" <<'PYEOF'
import sqlite3, sys
c = sqlite3.connect(sys.argv[1])
for r in c.execute("select task_type, status, count(*) from tasks where name not like 'About:%' group by task_type, status order by task_type, status"): print("   ", r)
about = c.execute("select count(*) from tasks where name like 'About:%'").fetchone()[0]
typed = c.execute("select count(*) from tasks where name not like 'About:%' and task_type in ('find','verify','approve','synthesize')").fetchone()[0]
with_inputs = c.execute("select count(*) from tasks where name not like 'About:%' and inputs is not null and inputs != ''").fetchone()[0]
print(f"    about cards={about} typed chain cards={typed} with inputs={with_inputs}")
PYEOF
"$EXT_PYTHON" - "$EXP/data/marcus_state/projects.json" "$EXP/manifest.json" <<'PYEOF'
import json, sys
projects = json.load(open(sys.argv[1])); m = json.load(open(sys.argv[2]))
regs = (projects.get(m["project_id"]) or {}).get("task_type_registrations") or {}
print(f"    K2 registration on the project record: {sorted(regs)} verify->{(regs.get('verify') or {}).get('verifies_task_type')}")
PYEOF
BUNDLES=$(ls "$EXP/bundles" 2>/dev/null | wc -l | tr -d ' ')
PAID=$(grep -ciE 'api\.openai|generativelanguage|perplexity\.ai|api\.anthropic' "$EXP/server.log" || true)
DONE=$("$EXT_PYTHON" -c "import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); print(c.execute(\"select count(*) from tasks where status='done' and name not like 'About:%'\").fetchone()[0])" "$EXP/kanban.db")
TOTAL=$("$EXT_PYTHON" -c "import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); print(c.execute(\"select count(*) from tasks where name not like 'About:%'\").fetchone()[0])" "$EXP/kanban.db")
VERDICT="PASS"; { [ "$DONE" = "$TOTAL" ] && [ "$TOTAL" = "13" ] && [ "$BUNDLES" = "4" ] && [ "$PAID" = "0" ]; } || VERDICT="FAIL"
echo "    bundles exported: $BUNDLES; paid-vendor hosts in server log: $PAID"
echo "    verdict: $VERDICT (done $DONE of $TOTAL chain cards, bundles $BUNDLES, paid hosts $PAID)"
cleanup

if [ -n "$RESULTS" ]; then
  {
    echo; echo "## $(date -u +'%Y-%m-%d %H:%M UTC')"; echo
    echo "Kernel \`$KERNEL_REF\` (\`$KERNEL_SHA\`) at \`$KERNEL\`; extension \`$EXT_SHA\` at \`$REPO\` (dirty package files: $EXT_DIRTY), run with an interpreter that cannot import kernel code."
    echo "Seeded over MCP as registry project \`$PROJECT\`; real HTTP server on port $PORT; AI disabled, every engine key stripped; invented 4-row dataset."
    echo; echo "| Measure | Value |"; echo "| --- | --- |"
    echo "| chain cards done | $DONE of $TOTAL |"; echo "| bundles exported | $BUNDLES |"; echo "| paid-vendor hosts in server log | $PAID |"; echo "| verdict | $VERDICT |"
    echo; echo "Server AI line: \`$AI_LINE\`"; echo "Run directory: \`$EXP\`"
  } >> "$RESULTS"
  echo "results appended to $RESULTS"
fi
echo "run directory kept: $EXP"
[ "$VERDICT" = "PASS" ]
