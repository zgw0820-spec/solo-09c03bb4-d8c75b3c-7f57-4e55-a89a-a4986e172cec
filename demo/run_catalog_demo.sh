#!/usr/bin/env bash
# End-to-end demo of the archive-cabinet disk catalogue against a running API.
#
# Stages:
#   1. seed two shelved preservation volumes (disk-a, disk-b), each with a
#      signed permit for the same task but only part of the replay slots
#   2. register both disks read-only and record their catalogue versions
#   3. replay lookup: no single disk has every slot -> per-slot candidates,
#      and a slot neither disk archived is reported as missing
#   4. rescan disk-a with the observed version after adding the missing slot
#   5. replay lookup again: disk-a alone now fetches all slots
#   6. stale-version rescan is refused, current catalogue kept
#   7. offline lookup: the disks are unmounted (mock "pull disk"), still answers
#      because the catalogue is durable and never reads the mount at lookup time
#   8. rescan while unplugged explains the failure and keeps the current version
#
# Requires: curl, jq, python3.
set -euo pipefail

API="${API:-http://localhost:8000}"
WORK="${WORK:-/tmp/rescue-catalog-demo}"
PREFIX="${PREFIX:-demo-$(date +%s)}"
SEED="$(dirname "$(readlink -f "$0")")/seed_catalog.py"

echo "== environment =="
curl -fsS "$API/health" | jq .
rm -rf "$WORK"
python3 -I "$SEED" "$WORK" >/dev/null
DISK_A=$(jq -r '.disks["A-001"]' "$WORK/expected-catalog.json")
DISK_B=$(jq -r '.disks["B-002"]' "$WORK/expected-catalog.json")

REQUEST=$(jq -c '{task_id, slots: [.requested_sha256 | to_entries[] | {index:(.key|tonumber), sha256:.value}]}' "$WORK/expected-catalog.json")

echo "== 1. register disk A (slots 3,5) and disk B (slots 4,5) =="
curl -fsS -X POST "$API/catalog/disks" -H 'Content-Type: application/json' \
  -d "$(jq -n --arg lbl "$PREFIX-A-001" --arg mount "$DISK_A" '{"label":$lbl, mount_path:$mount}')" \
  | tee "$WORK/register-a.json" | jq '{"label", version, tasks}'
curl -fsS -X POST "$API/catalog/disks" -H 'Content-Type: application/json' \
  -d "$(jq -n --arg lbl "$PREFIX-B-002" --arg mount "$DISK_B" '{"label":$lbl, mount_path:$mount}')" \
  | tee "$WORK/register-b.json" | jq '{"label", version, tasks}'

VERSION_A=$(jq -r '.version' "$WORK/register-a.json")

# Include one slot nobody has archived, so the lookup must report a gap.
REQUEST_WITH_GAP=$(jq -c --argjson idx "$(jq '.absent_slot' "$WORK/expected-catalog.json")" \
  --arg sha "$(jq -r '.absent_sha256' "$WORK/expected-catalog.json")" \
  '. as $r | {task_id, slots: ([.requested_sha256 | to_entries[] | {index:(.key|tonumber), sha256:.value}]
   + [{index:$idx, sha256:$sha}])}' "$WORK/expected-catalog.json")

echo "== 2. replay lookup before the rescan (expect no single complete disk) =="
curl -fsS -X POST "$API/catalog/lookup" -H 'Content-Type: application/json' \
  -d "$REQUEST_WITH_GAP" | tee "$WORK/lookup-before.json" \
  | jq '{complete, complete_disks, missing_slots, per_slot: [.per_slot[] | {index, candidates, missing}]}'

if jq -e '.complete == true' "$WORK/lookup-before.json" >/dev/null; then
  echo "unexpected: a disk was declared complete before the rescan"; exit 1
fi
jq -e --argjson idx "$(jq '.absent_slot' "$WORK/expected-catalog.json")" \
  '.missing_slots == [$idx]' "$WORK/lookup-before.json" >/dev/null \
  || { echo "expected the unarchived slot to be missing before the rescan"; exit 1; }

echo "== 3. add the missing slot to disk A, then rescan it with version $VERSION_A =="
SEED_DIR="$(dirname "$SEED")"
python3 -I - "$DISK_A" "$SEED_DIR" <<'PY'
import sys
sys.path.insert(0, sys.argv[2])
from seed_catalog import DISK_A as ALL, write_disk
spec = dict(ALL); spec["slots"] = {3: 3303, 4: 3404, 5: 3505}
write_disk(sys.argv[1], spec)
PY
curl -fsS -X POST "$API/catalog/disks/$PREFIX-A-001/rescan" -H 'Content-Type: application/json' \
  -d "{\"version\": $VERSION_A}" | tee "$WORK/rescan-ok.json" \
  | jq '{"label", version, slots: [.tasks[].slots | map(.index)]}'

echo "== 4. replay lookup after the rescan (expect disk A alone complete) =="
curl -fsS -X POST "$API/catalog/lookup" -H 'Content-Type: application/json' \
  -d "$REQUEST" | tee "$WORK/lookup-after.json" \
  | jq '{complete, complete_disks, missing_slots}'
jq -e --arg lbl "$PREFIX-A-001" \
  '.complete and (.complete_disks | length == 1) and (.complete_disks[0].label == $lbl)' \
  "$WORK/lookup-after.json" >/dev/null \
  || { echo "expected disk A to be the single complete disk"; exit 1; }

echo "== 5. stale rescan with version $VERSION_A is refused, current kept =="
HTTP_CODE=$(curl -sS -o "$WORK/rescan-stale.json" -w '%{http_code}' \
  -X POST "$API/catalog/disks/$PREFIX-A-001/rescan" -H 'Content-Type: application/json' \
  -d "{\"version\": $VERSION_A}")
jq '{error: .detail.error, current_version: .detail.current_version, kept: [.detail.current_catalogue.tasks[].slots | map(.index)]}' "$WORK/rescan-stale.json"
test "$HTTP_CODE" = "409" || { echo "expected HTTP 409, got $HTTP_CODE"; exit 1; }
jq -e '.detail.current_catalogue.version == 2' "$WORK/rescan-stale.json" >/dev/null \
  || { echo "stale rescan altered the catalogue"; exit 1; }

echo "== 6. offline lookup: pull the disks, catalogue still answers =="
mv "$DISK_A" "$DISK_A.unplugged"
mv "$DISK_B" "$DISK_B.unplugged"
curl -fsS -X POST "$API/catalog/lookup" -H 'Content-Type: application/json' \
  -d "$REQUEST" | tee "$WORK/lookup-offline.json" \
  | jq '{complete, complete_disks, checked_disks}'
jq -e --arg lbl "$PREFIX-A-001" \
  '.complete and (.complete_disks[0].label == $lbl)' "$WORK/lookup-offline.json" >/dev/null \
  || { echo "offline lookup lost the catalogue"; exit 1; }

echo "== 7. rescan while unplugged explains the failure and keeps version 2 =="
HTTP_CODE=$(curl -sS -o "$WORK/rescan-offline.json" -w '%{http_code}' \
  -X POST "$API/catalog/disks/$PREFIX-A-001/rescan" -H 'Content-Type: application/json' \
  -d '{"version": 2}')
jq '{detail}' "$WORK/rescan-offline.json"
test "$HTTP_CODE" = "503" || { echo "expected HTTP 503, got $HTTP_CODE"; exit 1; }
curl -fsS "$API/catalog/disks/$PREFIX-A-001" | jq -e '.version == 2' >/dev/null \
  || { echo "failed rescan altered the catalogue"; exit 1; }

mv "$DISK_A.unplugged" "$DISK_A"
mv "$DISK_B.unplugged" "$DISK_B"

echo "== catalog demo complete =="
