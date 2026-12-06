#!/usr/bin/env bash
# End-to-end demo against a running API (http://localhost:8000 by default).
#
# Stages:
#   1. seed three equal-length disk images with a known rescue set
#   2. create a preservation job with an exact-size quota
#   3. preserve + verify + issue the retirement permit
#   4. move the source images away, then fetch each archived slot by permit
#      and byte-compare it with the expected original
#
# Requires: curl, jq, python3.
set -euo pipefail

API="${API:-http://localhost:8000}"
WORK="${WORK:-/tmp/rescue-demo}"
JOB="${JOB:-demo-retired-$(date +%s)}"
SEED="$(dirname "$(readlink -f "$0")")/seed_images.py"

echo "== environment =="
curl -fsS "$API/health" | jq .
mkdir -p "$WORK"
python3 -I "$SEED" "$WORK" >/dev/null
readarray -t RESCUE < <(jq -r '.rescue_slots[]' "$WORK/expected.json")

SLOT_SIZE=$(jq -r '.slot_size' "$WORK/expected.json")
QUOTA=$(( ${#RESCUE[@]} * SLOT_SIZE ))

echo "== 1. create job (rescue slots: ${RESCUE[*]}, quota: $QUOTA bytes) =="
curl -fsS -X POST "$API/jobs" \
  -H 'Content-Type: application/json' \
  -d "$(jq -n \
      --arg job "$JOB" \
      --arg snap "$WORK/snapshot.bin" \
      --arg ret "$WORK/retired.bin" \
      --arg kept "$WORK/kept.bin" \
      --argjson quota "$QUOTA" \
      '{job_id:$job, snapshot_path:$snap, retired_path:$ret, kept_path:$kept, quota_bytes:$quota}')" \
  | tee "$WORK/job.json" | jq .

echo "== 2. preserve =="
curl -fsS -X POST "$API/jobs/$JOB/preserve" | tee "$WORK/preserve.json" | jq .

echo "== 3. verify read-back =="
curl -fsS -X POST "$API/jobs/$JOB/verify" | jq '{verified, checks}'

echo "== 4. issue retirement permit =="
curl -fsS -X POST "$API/jobs/$JOB/permit" | tee "$WORK/permit.json" | jq '{permit_id, slots}'

echo "== 5. move source images away =="
curl -fsS -X POST "$API/jobs/$JOB/move-sources" | jq .
for f in snapshot retired kept; do
  test ! -e "$WORK/$f.bin" || { echo "source $f.bin still present"; exit 1; }
done

echo "== 6. fetch archived slots by permit and compare bytes =="
for slot in "${RESCUE[@]}"; do
  curl -fsS "$API/jobs/$JOB/slots/$slot" -o "$WORK/fetched-$slot.bin"
  expected=$(jq -r --arg s "$slot" '.expected_sha256[$s]' "$WORK/expected.json")
  actual=$(python3 -I -c "import hashlib,sys;print(hashlib.sha256(open(sys.argv[1],'rb').read()).hexdigest())" "$WORK/fetched-$slot.bin")
  if [ "$expected" != "$actual" ]; then
    echo "slot $slot MISMATCH: expected $expected got $actual"; exit 1
  fi
  bytes=$(wc -c < "$WORK/fetched-$slot.bin")
  echo "slot $slot: $bytes bytes sha256=$actual OK"
done

echo "== demo complete =="
