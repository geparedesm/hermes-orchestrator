#!/usr/bin/env bash
# Approval-controlled platform update (MASTER_SPEC section 79; docs/operations.md):
#   snapshot -> update -> health check -> (rollback/restore on failure)
#
# 1. scripts/update.sh <version>                 requests the UPDATE approval and stops
# 2. approve it: ho approval approve <id>, the Dashboard, or /orch approve <id> (an allowed approver)
# 3. scripts/update.sh <version> <approval id>   consumes the approval, backs up, builds and starts <version>
#    from this checkout, checks health, and rolls back to the backup and the previous version on failure.
set -euo pipefail
cd "$(dirname "$0")/.."
TO="${1:?usage: scripts/update.sh <version> [approval id]}"
APPROVAL="${2:-}"
PROJECT="${HO_COMPOSE_PROJECT:-hermes-orchestrator}"
ENV_FILE="${HO_ENV_FILE:-.env}"
dc() { docker compose -p "$PROJECT" --env-file "$ENV_FILE" "$@"; }
ho() { dc exec -T control-plane ho "$@"; }
field() { python3 -c "import json,sys; d=json.load(sys.stdin); print(eval(sys.argv[1], {'d': d}))" "$1"; }

if [[ -z "$APPROVAL" ]]; then
  ID="$(ho update request "$TO" | field 'd["id"]')"
  echo "update to $TO requested: approval $ID"
  echo "approve it (ho approval approve $ID, the Dashboard, or /orch approve $ID), then run: scripts/update.sh $TO $ID"
  exit 0
fi

# Every run leaves its output next to the backups, so a failed update explains itself afterwards.
LOG_DIR="${HO_BACKUP_DIR:-./backups}"
mkdir -p "$LOG_DIR"
LOG="$LOG_DIR/update-$TO-$(date -u +%Y%m%dT%H%M%SZ).log"
exec > >(tee -a "$LOG") 2>&1
echo "log: $LOG"
# The health check after the update is the same one: if the running stack already fails it, the update could only
# roll back (2026-10-24: three updates built for an hour and rolled back because WhatsApp was down). Fix it first;
# the approval is not consumed.
if ! scripts/check.sh; then
  echo "the running platform fails its health check; fix that first (approval $APPROVAL is still unused)" >&2
  exit 1
fi
FROM="$(grep -E '^HO_VERSION=' "$ENV_FILE" | cut -d= -f2 || true)"
FROM="${FROM:-dev}"
# The approval names the version it authorizes: deploy only that one.
APPROVED="$(ho approval show "$APPROVAL" | field 'd["subject"].get("to_version", "") if d["action"] == "UPDATE" else ""')"
if [[ "$APPROVED" != "$TO" ]]; then
  echo "approval $APPROVAL authorizes '${APPROVED:-no platform update}', not $TO" >&2
  exit 1
fi
# Consume the approval first: the snapshot then contains the started update, so its record survives a rollback.
STARTED="$(ho update start "$APPROVAL")"
RUN="$(field 'd["id"]' <<<"$STARTED")"
[[ "$(field 'd["to_version"]' <<<"$STARTED")" == "$TO" ]] || { echo "the consumed approval is for another version" >&2; exit 1; }
echo "== snapshot (update $RUN: $FROM -> $TO)"
BACKUP="$(HO_BACKUP_DIR="${HO_BACKUP_DIR:-./backups}" scripts/backup.sh | tail -1 | sed 's/^backup complete: //')"
echo "backup $BACKUP"

# Each version tags ~20 worker images (up to 6 GB each): old tags filled the disk and a full disk fails the health
# check after the build, so the update rolled back (2026-12-29). Remove version tags other than the ones kept
# (rmi without -f leaves images a container still uses) and dangling layers; the build cache stays, or the next
# build starts from scratch and takes over an hour.
prune_old_tags() {
  local keep=" $* " tag
  docker images --format '{{.Repository}}:{{.Tag}}' | grep -E '^hermes-orchestrator/[a-z0-9-]+:([0-9]{4}\.[0-9]{2}\.[0-9]{2}-[0-9]+|dev)$' |
    while read -r tag; do [[ "$keep" == *" ${tag##*:} "* ]] || docker rmi "$tag" >/dev/null 2>&1 || true; done || true
  docker image prune -f >/dev/null 2>&1 || true
}
disk_percent() { df -P / | awk 'NR == 2 { sub("%", "", $5); print $5 }'; }
if (( $(disk_percent) >= ${HO_UPDATE_PRUNE_PERCENT:-75} )); then
  echo "== disk $(disk_percent)% full: removing image tags older than $FROM"
  prune_old_tags "$FROM"
  echo "disk now $(disk_percent)%"
fi

echo "== update"
cp "$ENV_FILE" "$ENV_FILE.pre-update"
set_version() { if grep -qE '^HO_VERSION=' "$ENV_FILE"; then sed -i.bak "s/^HO_VERSION=.*/HO_VERSION=$1/" "$ENV_FILE" && rm -f "$ENV_FILE.bak"; else echo "HO_VERSION=$1" >> "$ENV_FILE"; fi; }
# init-secrets.sh only adds secrets a newer version needs (existing files are kept).
if scripts/init-secrets.sh >/dev/null && HO_VERSION="$TO" make images >/dev/null && set_version "$TO" && dc up -d --build --wait >/dev/null && scripts/check.sh; then
  ho update finish "$RUN" SUCCEEDED --note "updated from $FROM; backup $BACKUP" >/dev/null
  echo "update to $TO succeeded"
  prune_old_tags "$FROM" "$TO"  # the previous version stays for a rollback
  exit 0
fi

echo "== update failed: rolling back to $FROM" >&2
HO_ROLLBACK_VERSION="$FROM" scripts/rollback.sh "$BACKUP"
ho update finish "$RUN" ROLLED_BACK --note "health check failed after updating to $TO; restored $BACKUP" >/dev/null
echo "rolled back to $FROM" >&2
exit 1
