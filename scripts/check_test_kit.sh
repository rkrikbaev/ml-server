#!/usr/bin/env bash
# Run /predict -> /tasks for every test-kit model and compare the final status.
# Usage: scripts/check_test_kit.sh [BASE_URL]   (default http://localhost:8030)
set -u

BASE_URL=${1:-http://localhost:${PORT:-8030}}
OBJECT_REF=/root/FP/PROJECT/TEST/load
TIMEOUT_S=${TIMEOUT_S:-60}

# model_id:expected final status
CASES="test_prophet:200 test_ar:200 test_naive:200 test_fallback:200 none:200 test_no_fallback:500 test_missing:503"

json_field() {
    python3 -c "import json,sys
try:
    d = json.load(sys.stdin)
except ValueError:
    sys.exit()
print(d.get('$1') or (d.get('data') or {}).get('$1') or '')"
}

failed=0
for case in $CASES; do
    model=${case%%:*}
    expected=${case##*:}

    task_id=$(curl -s "$BASE_URL/predict/$model?version_alias=Production&object_ref=$OBJECT_REF" | json_field task_id)
    if [ -z "$task_id" ]; then
        echo "FAIL $model: /predict returned no task_id"
        failed=1
        continue
    fi

    status=202
    for _ in $(seq 1 "$TIMEOUT_S"); do
        body=$(curl -s "$BASE_URL/tasks/$task_id")
        status=$(echo "$body" | json_field status)
        [ "$status" != "202" ] && break
        sleep 1
    done

    summary=$(echo "$body" | python3 -c "import json,sys
d = json.load(sys.stdin)
out = (d.get('data') or {}).get('output') or []
if out:
    print(f'{len(out)} points, first {out[0][:2]}, last {out[-1][:2]}')
else:
    print(str(d.get('message', ''))[:120], str(d.get('details', ''))[:120])")

    if [ "$status" = "$expected" ]; then
        echo "ok   $model: $status  $summary"
    else
        echo "FAIL $model: got $status, expected $expected  $summary"
        failed=1
    fi
done

exit $failed
