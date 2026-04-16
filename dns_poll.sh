#!/usr/bin/env bash
# Polls A record for git.corp.example ~1000 times/sec for 10 seconds, logs failure rate

HOST="git.corp.example"
DURATION=10
RATE=1000
TOTAL=$((DURATION * RATE))
INTERVAL=$(awk "BEGIN {printf \"%.6f\", 1/$RATE}")

success=0
fail=0

echo "Polling $HOST: ~$RATE req/s for ${DURATION}s ($TOTAL total queries)"
echo "Started at $(date -Iseconds)"

start=$(date +%s%N)

for ((i = 0; i < TOTAL; i++)); do
    if dig +short +tries=1 +timeout=1 A "$HOST" @127.0.0.1 2>/dev/null | grep -qE '^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$'; then
        ((success++))
    else
        ((fail++))
    fi

    # Pace to maintain target rate
    elapsed=$(( ($(date +%s%N) - start) ))
    expected=$(awk "BEGIN {printf \"%d\", ($i + 1) * $INTERVAL * 1000000000}")
    sleep_ns=$((expected - elapsed))
    if ((sleep_ns > 0)); then
        sleep "$(awk "BEGIN {printf \"%.6f\", $sleep_ns / 1000000000}")"
    fi
done

end=$(date +%s%N)
wall_secs=$(awk "BEGIN {printf \"%.2f\", ($end - $start) / 1000000000}")
total=$((success + fail))
fail_pct=$(awk "BEGIN {printf \"%.2f\", ($fail / $total) * 100}")
actual_rate=$(awk "BEGIN {printf \"%.0f\", $total / $wall_secs}")

echo ""
echo "=== Results ==="
echo "Total queries:  $total"
echo "Success:        $success"
echo "Failed:         $fail"
echo "Failure rate:   ${fail_pct}%"
echo "Wall time:      ${wall_secs}s"
echo "Actual rate:    ${actual_rate} req/s"
