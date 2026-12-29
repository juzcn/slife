#!/usr/bin/env bash
set -euo pipefail

cd /opt/slife
export PATH="${HOME}/.local/bin:/opt/slife/.venv/bin:${PATH}"
export SLIFE_RUNTIME_DIR="${SLIFE_RUNTIME_DIR:-${HOME}/.slife/runtime}"
mkdir -p "${SLIFE_RUNTIME_DIR}"

AGENT="${SLIFE_AGENT:-slife}"
SLIFE=/opt/slife/.venv/bin/slife

# **The one-shot prompt is an argument, not an environment variable.**  A
# credential or a key must not be spelled `-e KEY=...` on the command line, and
# the prompt is the one thing a one-shot run has to say.  `SLIFE_PROMPT` stays
# for a launcher that cannot pass an argument (Compose, a wrapper).
PROMPT="${SLIFE_PROMPT:-}"
if [[ -z "${PROMPT}" && $# -gt 0 ]]; then
    PROMPT="$*"
fi

if [[ -z "${PROMPT}" ]]; then
    exec "${SLIFE}" run --headless --agent "${AGENT}"
fi

"${SLIFE}" run --headless --agent "${AGENT}" &
STACK_PID=$!

cleanup() {
    "${SLIFE}" down --force >/dev/null 2>&1 || true
    kill "${STACK_PID}" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

# **The one-shot is the CLI's probe.**  The stack above is what it asks; the
# task and its terminal reply are `slife probe`'s, so the driver is the same
# one a shell in the image runs and the bench calls.
probe=(--agent "${AGENT}" --prompt "${PROMPT}")
if [[ -n "${SLIFE_BENCH_TURN_TIMEOUT:-}" ]]; then
    probe=(--timeout "${SLIFE_BENCH_TURN_TIMEOUT}" "${probe[@]}")
fi
"${SLIFE}" probe "${probe[@]}"
