#!/usr/bin/env bash
# Deterministic requests for recording Keploy test cases against the API (default http://localhost:8000).
# Only reads and guardrail errors: nothing here changes the ledger, so replay is repeatable.
# Approve/reject (which change state) are covered by pytest (tests/test_api.py).
set -u
BASE="${1:-http://localhost:8000}"
get()  { curl -s -o /dev/null --max-time 10 "$BASE$1"; echo "GET  $1"; }
post() { curl -s -o /dev/null --max-time 10 -X POST "$BASE$1" "${@:2}"; echo "POST $1"; }

get /health
get /months/2026-11/summary
get /months/2026-11/draft
get /months/2026-11/bills
get /months/2026-11/review
get /months/2026-10/summary            # a month with nothing in it
get /months/2026-13/draft              # invalid month -> 422
get /months/november/draft             # invalid month -> 422
post "/bills/check?month=2026-11" --data-binary ""                                  # empty body -> 400
post "/bills/check?month=2026-11" --data-binary "plain text, not an image"          # not an image -> 400
post "/bills/check?month=nope" --data-binary "x"                                    # bad month -> 422
post /review/999999/approve            # unknown id -> 404
post /review/999999/reject             # unknown id -> 404
