#!/usr/bin/env bash
# Run a command in a fresh network namespace (loopback only), as the current user, with no xAI key.
# Proves the pipeline needs no network. Linux only; needs passwordless sudo (GitHub-hosted runners have it).
set -euo pipefail
exec sudo unshare --net -- sudo -u "$(id -un)" env -u XAI_API_KEY -u GEMINI_API_KEY -u LLM_PROVIDER PATH="$PATH" HOME="$HOME" PYTHONUNBUFFERED=1 COLUMNS="${COLUMNS:-140}" "$@"
