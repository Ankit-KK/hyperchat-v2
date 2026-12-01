#!/usr/bin/env bash
# apt-get update + install inside a CI container (Ubuntu or Debian), with a bounded retry and one official-mirror
# fallback. Used by .github/workflows/ci.yml (the repository is mounted at /repo):
#
#   bash /repo/.github/scripts/apt-install.sh nginx curl openssl
#
# 1. The image's own sources (archive/security.ubuntu.com, or deb.debian.org), 3 attempts (retry.sh, 10 and 20 s).
# 2. On failure: the sources are rewritten to one official mirror of the same signed archive (Ubuntu:
#    azure.archive.ubuntu.com, the mirror GitHub's own runners use; Debian: ftp.debian.org and security.debian.org),
#    then 5 attempts (retry.sh, 10-80 s). Signature checking stays on: only the URIs change, no source is trusted.
# `apt-get update --error-on=any` fails on an unreachable mirror (plain `update` only warns and exits 0, so the
# install then failed with "Unable to locate package"). The mirror used is logged on stderr.
# APT_ETC and OS_RELEASE override /etc/apt and /etc/os-release, for tests only.
set -euo pipefail

[ "$#" -gt 0 ] || { echo "apt-install.sh: no package given" >&2; exit 2; }
HERE=$(cd "$(dirname "$0")" && pwd)
APT_ETC=${APT_ETC:-/etc/apt}
export DEBIAN_FRONTEND=noninteractive
ID=$(. "${OS_RELEASE:-/etc/os-release}" && echo "$ID")
case "$ID" in
  ubuntu) REWRITE='s#https?://(archive|security)\.ubuntu\.com/#http://azure.archive.ubuntu.com/#g'
          FALLBACK=azure.archive.ubuntu.com ;;
  debian) REWRITE='s#https?://deb\.debian\.org/debian-security#http://security.debian.org/debian-security#g;
                   s#https?://deb\.debian\.org/debian#http://ftp.debian.org/debian#g'
          FALLBACK="ftp.debian.org + security.debian.org" ;;
  *) echo "apt-install.sh: unsupported distribution '$ID'" >&2; exit 2 ;;
esac

fetch() {  # $1: the retry waits; then the packages
  local delays=$1
  shift
  RETRY_DELAYS="$delays" bash "$HERE/retry.sh" apt-get -o Acquire::Retries=3 update -qq --error-on=any >/dev/null &&
    RETRY_DELAYS="$delays" bash "$HERE/retry.sh" apt-get -o Acquire::Retries=3 install -y -qq "$@" >/dev/null
}

if fetch "10 20" "$@"; then
  echo "apt-install.sh: installed $* from the default mirror" >&2
  exit 0
fi
echo "apt-install.sh: the default mirror failed; falling back to $FALLBACK" >&2
mapfile -t sources < <(find "$APT_ETC" -maxdepth 2 \( -name 'sources.list' -o -name '*.list' -o -name '*.sources' \) \
                         -type f 2>/dev/null)
[ "${#sources[@]}" -gt 0 ] || { echo "apt-install.sh: no apt sources under $APT_ETC" >&2; exit 1; }
sed -E -i "$REWRITE" "${sources[@]}"
grep -qE "${FALLBACK%% *}" "${sources[@]}" || { echo "apt-install.sh: the fallback rewrite matched nothing" >&2; exit 1; }
fetch "10 20 40 80" "$@"
echo "apt-install.sh: installed $* from the fallback mirror $FALLBACK" >&2
