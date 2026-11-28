#!/usr/bin/env bash
# Reassemble HackBox.pt from its shards and verify it against HackBox.pt.sha256.
# Usage: run this script from inside the folder that holds HackBox.pt.part-000 .. part-009.
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -f HackBox.pt.sha256 ]; then
    echo "HackBox.pt.sha256 not found next to this script" >&2
    exit 1
fi

echo "Checking shard checksums..."
sha256sum -c parts.sha256

echo "Joining shards..."
cat HackBox.pt.part-* > HackBox.pt

echo "Verifying reassembled file..."
if sha256sum -c HackBox.pt.sha256; then
    echo "OK: HackBox.pt reassembled and verified."
else
    echo "Checksum mismatch after reassembly." >&2
    exit 1
fi
