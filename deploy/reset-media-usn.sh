#!/usr/bin/env bash
#
# reset-media-usn.sh — resets media.last_usn for every AnkiPaper account.
#
# Usage:
#   ./reset-media-usn.sh /data
#
# The argument is the data directory (the one holding accounts/; passing
# accounts/ itself works too). Every accounts/<account_id>/media.last_usn
# is set to "0".

set -euo pipefail

DATA_DIR="${1:-}"
if [ -z "$DATA_DIR" ]; then
  echo "Usage: $0 <data-dir>" >&2
  echo "  <data-dir>  directory holding accounts/ (e.g. /data)" >&2
  exit 1
fi

if [ -d "$DATA_DIR/accounts" ]; then
  ACCOUNTS_DIR="$DATA_DIR/accounts"
else
  ACCOUNTS_DIR="$DATA_DIR"
fi

if [ ! -d "$ACCOUNTS_DIR" ]; then
  echo "Accounts directory not found: $ACCOUNTS_DIR" >&2
  exit 1
fi

count=0
for usn_file in "$ACCOUNTS_DIR"/*/media.last_usn; do
  [ -f "$usn_file" ] || continue
  printf '0' > "$usn_file"
  echo "  $usn_file -> 0"
  count=$((count + 1))
done

echo "Reset $count file(s)."
