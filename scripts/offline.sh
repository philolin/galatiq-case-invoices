#!/usr/bin/env bash
# Run a command in a fresh network namespace (loopback only), as the current user, with no xAI key.
# Proves the pipeline needs no network. Linux only; needs passwordless sudo (GitHub-hosted runners have it).
set -euo pipefail
# Loopback is brought up so a local server (the review page) works; nothing leaves the machine.
user="$(id -un)"
exec sudo unshare --net -- sh -c 'python3 "$0" && u="$1" && shift && exec sudo -u "$u" "$@"' "$(dirname "$0")/loopback_up.py" "$user" env -u XAI_API_KEY -u GEMINI_API_KEY -u LLM_PROVIDER PATH="$PATH" HOME="$HOME" PYTHONUNBUFFERED=1 COLUMNS="${COLUMNS:-140}" "$@"
