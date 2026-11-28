#!/usr/bin/env bash
set -euo pipefail

# Wrap the Linux installer tarball in a single executable file. On Linux a
# Windows .exe cannot run natively; this is the equivalent one-file launcher:
# double-click/run it and the same Electron installer UI opens, with no manual
# tar extraction step.

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ARCHIVE="${1:-$ROOT/release/installer/wireup-linux-mint-installer.tar.gz}"
OUT="${2:-$ROOT/release/installer/WireUp-Installer}"
MARKER='__WIREUP_EMBEDDED_ARCHIVE__'

[[ -f "$ARCHIVE" ]] || { printf 'Missing installer archive: %s\n' "$ARCHIVE" >&2; exit 1; }
mkdir -p "$(dirname "$OUT")"

cat > "$OUT" <<'HEADER'
#!/usr/bin/env bash
set -euo pipefail

MARKER='__WIREUP_EMBEDDED_ARCHIVE__'
self="$(readlink -f "$0" 2>/dev/null || printf '%s' "$0")"
offset="$(LC_ALL=C grep -aboF "$MARKER" "$self" | tail -n 1 | cut -d: -f1 || true)"
if [[ -z "$offset" ]]; then
  printf 'WireUp installer is corrupt: embedded archive marker not found.\n' >&2
  exit 1
fi
# 0-based marker start + marker length + its newline = first tar byte (1-based).
skip=$((offset + ${#MARKER} + 2))

tmp="$(mktemp -d "${TMPDIR:-/tmp}/wireup-installer.XXXXXX")"
cleanup() { rm -rf "$tmp"; }
trap cleanup EXIT INT TERM

tail -c +"$skip" "$self" | tar -xz -C "$tmp"
status=0
"$tmp/install.sh" "$@" || status=$?
exit "$status"
HEADER
printf '%s\n' "$MARKER" >> "$OUT"
cat "$ARCHIVE" >> "$OUT"
chmod 0755 "$OUT"

printf 'Single-file installer: %s (%s)\n' "$OUT" "$(du -h "$OUT" | cut -f1)"
