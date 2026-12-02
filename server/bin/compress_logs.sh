#!/usr/bin/env bash
# Compression of rotated OpenLiteSpeed logs, run every few minutes by log-compress.timer.
#
# With QUIC_DEBUG=1 every instance writes the lsquic debug log, several GB per hour
# under load, and OpenLiteSpeed rotates it at rollingSize (error.log.<date>.<n>)
# without compressing it. The text compresses about 16:1 with zstd level 3 at
# roughly 200 MB/s per core, so compressing each rotated file once it is closed
# keeps the disk from filling during a campaign. Only rotated files untouched for
# MIN_AGE_MIN minutes are taken: OpenLiteSpeed renames the live file and reopens
# a new one, so a quiet rotated file is complete. zstd verifies the frame before
# --rm deletes the source, and the compressed file keeps the source's mtime, so the
# time span of every log stays readable. The live error.log is never touched.
set -euo pipefail

readonly LOG_ROOT="${1:?usage: compress_logs.sh <ols log root> [min age minutes]}"
readonly MIN_AGE_MIN="${2:-1}"

find "$LOG_ROOT" -type f \( -name 'error.log.*' -o -name 'access.log.*' \) ! -name '*.zst' \
    -mmin "+$MIN_AGE_MIN" -print0 |
    while IFS= read -r -d '' file; do
        zstd -q -3 -T1 --rm "$file"
    done
