#!/bin/sh
# Refresh the portal code the bot runs in-process (see writes.py):
#   vendor/intrasite  <- New Intrasite V2 FMS Engine (fms_raise / fms_submit)
#   vendor/hrms       <- HRMS People leave rules (core/policy.py)
# Run after the engine or the leave rules change in together-we-can, then
# commit. Usage: tools/sync_vendor.sh [/path/to/together-we-can]
set -eu
SRC=${1:-"$HOME/Desktop/together-we-can"}
HERE=$(cd "$(dirname "$0")/.." && pwd)
mkdir -p "$HERE/vendor/intrasite" "$HERE/vendor/hrms"
for f in fms_engine.py fms_common.py db_pool.py fms_task_sheet.py fms_menu_names.py \
         transfer_employee_tasks.py scaffolding_stages.py process_change_links.py; do
  cp "$SRC/New Intrasite V2/$f" "$HERE/vendor/intrasite/$f"
done
cp "$SRC/HRMS/core/policy.py" "$HERE/vendor/hrms/policy.py"
( cd "$SRC" && git rev-parse --short HEAD ) > "$HERE/vendor/SOURCE_COMMIT"
echo "vendored from together-we-can $(cat "$HERE/vendor/SOURCE_COMMIT")"
