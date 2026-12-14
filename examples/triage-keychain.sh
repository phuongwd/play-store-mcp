#!/bin/sh
# Start the read-only triage preset with a service account key from the macOS Keychain.
#
# The key goes from the Keychain into the server's environment only: it is
# never written to disk, printed or passed on the command line (where `ps`
# would show it). Point an MCP client's stdio command at this script.
#
# Keychain item: PLAY_KEYCHAIN_SERVICE / PLAY_KEYCHAIN_ACCOUNT, store the key
# JSON as the password. Put -w last with no value, so `security` prompts for
# the password instead of taking it on argv, where `ps` would show it. The
# prompt reads one line, so paste the key as compact JSON (`jq -c . key.json`):
#   security add-generic-password -s <service> -a <account> -w
set -eu

: "${PLAY_KEYCHAIN_SERVICE:?set PLAY_KEYCHAIN_SERVICE to the Keychain item service}"
: "${PLAY_KEYCHAIN_ACCOUNT:?set PLAY_KEYCHAIN_ACCOUNT to the Keychain item account}"
repo=$(cd "$(dirname "$0")/.." && pwd)

key=$(security find-generic-password -s "$PLAY_KEYCHAIN_SERVICE" -a "$PLAY_KEYCHAIN_ACCOUNT" -w)
# `security -w` prints a password that contains a newline (pretty-printed JSON) as hex.
case "$key" in
  "{"*) ;;
  *) key=$(printf '%s' "$key" | xxd -r -p) ;;
esac

GOOGLE_PLAY_STORE_CREDENTIALS=$key
export GOOGLE_PLAY_STORE_CREDENTIALS
unset key
exec uv run --quiet --project "$repo" play-store-mcp --preset triage "$@"
