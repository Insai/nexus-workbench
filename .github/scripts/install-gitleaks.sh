#!/usr/bin/env bash
# Install the gitleaks CLI for .github/workflows/secret-scan.yml (INS-4516; copied into nexus-workbench by INS-5166).
# Pinned version, checksum-verified, for whichever Linux arch the runner is
# (hosted ubuntu is x64; self-hosted runners may be arm64). Puts it on PATH.
set -euo pipefail

version="${GITLEAKS_VERSION:-8.18.4}"
[ "$version" = "8.18.4" ] || { echo "::error::checksums below are for 8.18.4; update them with the version"; exit 1; }
case "$(uname -m)" in
  x86_64|amd64) arch=x64; sum=ba6dbb656933921c775ee5a2d1c13a91046e7952e9d919f9bac4cec61d628e7d ;;
  aarch64|arm64) arch=arm64; sum=bf5f7f466ebfade1296c8bd32cf7d3f592c2aa78836aa9980ffbe2cadca7a861 ;;
  *) echo "::error::no gitleaks build for $(uname -m)"; exit 1 ;;
esac
for tool in curl sha256sum tar; do
  command -v "$tool" >/dev/null || { echo "::error::$tool is not on this runner"; exit 1; }
done
tgz="$RUNNER_TEMP/gitleaks.tar.gz"
curl -sSfL -o "$tgz" "https://github.com/gitleaks/gitleaks/releases/download/v${version}/gitleaks_${version}_linux_${arch}.tar.gz"
echo "$sum  $tgz" | sha256sum -c -
mkdir -p "$RUNNER_TEMP/gitleaks"
tar -xzf "$tgz" -C "$RUNNER_TEMP/gitleaks" gitleaks
echo "$RUNNER_TEMP/gitleaks" >> "$GITHUB_PATH"
"$RUNNER_TEMP/gitleaks/gitleaks" version
