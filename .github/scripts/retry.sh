#!/usr/bin/env bash
# Run a command, and run it again if it fails: for dependency installs (pip,
# Poetry) that a PyPI download cut short can fail ("ChunkedEncodingError ...
# IncompleteRead") and a rerun fixes. Only wrap commands that are safe to
# repeat: pip and `poetry install` are, against the same venv.
#
#   .github/scripts/retry.sh [--attempts N] [--delay SECONDS] [--] COMMAND [ARG...]
#
# Makes up to N attempts (default 3), waiting SECONDS (default 10) times the
# attempt number before each retry. Adds no output when the first attempt
# succeeds, a ::warning:: for each failed attempt it retries, and an ::error::
# with the attempt count when the last attempt fails, then exits with that
# attempt's status.
set -uo pipefail

attempts=3
delay=10
while [ $# -gt 0 ]; do
  case "$1" in
    --attempts) attempts="$2"; shift 2 ;;
    --delay) delay="$2"; shift 2 ;;
    --) shift; break ;;
    *) break ;;
  esac
done
if [ $# -eq 0 ]; then
  echo "usage: $0 [--attempts N] [--delay SECONDS] [--] COMMAND [ARG...]" >&2
  exit 2
fi

attempt=1
while :; do
  "$@" && exit 0
  status=$?
  if [ "$attempt" -ge "$attempts" ]; then
    echo "::error::'$*' failed after $attempt attempts (exit $status)"
    exit "$status"
  fi
  wait=$((delay * attempt))
  echo "::warning::'$*' failed (exit $status, attempt $attempt of $attempts); retrying in ${wait}s"
  sleep "$wait"
  attempt=$((attempt + 1))
done
