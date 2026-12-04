#!/bin/bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")" && pwd)"
CSV_DIR="${1:-$HOME/surveys}"
URL="${RAIL_CLOUD_URL:-http://20.8.1.15:5173/api/survey}"

if [[ "$URL" != */api/survey ]]; then
  URL="${URL%/}/api/survey"
fi

LATEST="$(ls -1t "$CSV_DIR"/*.csv 2>/dev/null | head -n 1 || true)"
if [ -z "$LATEST" ]; then
  echo "No CSV found in $CSV_DIR"
  exit 1
fi

echo "Uploading: $LATEST"
echo "Endpoint : $URL"

python3 - "$LATEST" "$URL" <<'PY'
import csv
import json
import os
import sys

csv_path = sys.argv[1]
url = sys.argv[2]

with open(csv_path, newline="") as handle:
    rows = list(csv.DictReader(handle))

if not rows:
    raise SystemExit("CSV has no rows")

station_no = ""
station_code = ""
for row in rows:
    station_no = (
        row.get("Station No")
        or row.get("Station Code")
        or row.get("station_no")
        or row.get("stationCode")
        or row.get("station")
        or ""
    ).strip()
    station_code = (
        row.get("Station Code")
        or row.get("station_code")
        or row.get("stationCode")
        or ""
    ).strip()
    if station_no:
        break

if station_no:
    for row in rows:
        row.setdefault("Station No", station_no)
        row.setdefault("station_no", station_no)
        # Keep the two data-entry fields independent.  Older cloud code
        # prefers stationCode when writing the Excel Station Code column.
        row["stationCode"] = (
            row.get("Station Code")
            or row.get("station_code")
            or station_code
            or ""
        ).strip()
        # Legacy files may contain the full data-entry summary here. The
        # cloud database accepts a short reference while the dedicated CSV
        # columns retain the complete station and feature information.
        if len(str(row.get("Reference Point", "")).strip()) > 64:
            row["Reference Point"] = station_no[:64]

payload = json.dumps({
    "filename": os.path.basename(csv_path),
    "station_no": station_no,
    "stationCode": station_code,
    "station_code": station_code,
    "station": station_no,
    "data": rows,
}).encode("utf-8")

payload_path = "/tmp/rail_latest_upload.json"
with open(payload_path, "wb") as handle:
    handle.write(payload)
print(payload_path)
PY

PAYLOAD_PATH="/tmp/rail_latest_upload.json"
curl --fail --show-error --max-time 300 \
  -H Content-Type:application/json \
  --data-binary "@$PAYLOAD_PATH" \
  "$URL"
echo
