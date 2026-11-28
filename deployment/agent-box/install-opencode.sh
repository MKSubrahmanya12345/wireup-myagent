#!/usr/bin/env sh
# Install the pinned OpenCode release whose MCP client includes the OpenCode
# session ID in remote tools/call metadata. Without that metadata WireUp cannot
# safely associate a shared MCP credential with the current tenant.
set -eu

version="${OPENCODE_VERSION:-2.2.5}"
case "$(uname -m)" in
  x86_64|amd64) asset="opencode-linux-x64-baseline.tar.gz" ;;
  aarch64|arm64) asset="opencode-linux-arm64.tar.gz" ;;
  *) echo "Unsupported OpenCode host architecture: $(uname -m)" >&2; exit 1 ;;
esac
base="https://github.com/anomalyco/opencode/releases/download/v${version}"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT HUP INT TERM

curl --fail --location --silent --show-error "${base}/${asset}" -o "${tmp}/${asset}"
curl --fail --location --silent --show-error "${base}/SHA256SUMS" -o "${tmp}/SHA256SUMS"
expected="$(awk -v name="$asset" '$2 == name { print $1; exit }' "${tmp}/SHA256SUMS")"
if [ -z "$expected" ]; then
  echo "No SHA256SUMS entry for ${asset} in OpenCode ${version}" >&2
  exit 1
fi
actual="$(sha256sum "${tmp}/${asset}" | awk '{ print $1 }')"
if [ "$actual" != "$expected" ]; then
  echo "OpenCode ${version} checksum mismatch for ${asset}" >&2
  exit 1
fi

tar -xzf "${tmp}/${asset}" -C "$tmp" opencode
install -m 0755 "${tmp}/opencode" /usr/local/bin/opencode
opencode --version
