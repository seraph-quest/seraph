#!/bin/sh
# Install and load the seraph-backend AppArmor profile on this Docker host (#1135):
#   sudo deploy/apparmor/load.sh
# The profile is installed as /etc/apparmor.d/seraph-backend, so the AppArmor
# service loads it again at every boot (a restarted backend container needs it).
# Run it again after updating Seraph or upgrading the distribution's AppArmor.
# AppArmor 4 parsers (Ubuntu 23.10 and newer) take the profile as shipped. AppArmor 3
# parsers (Ubuntu 22.04, Debian 12) do not know the `userns,` rule, and their kernels
# do not mediate user namespaces, so it is installed without that one line.
set -eu
command -v apparmor_parser >/dev/null 2>&1 || { echo "Error: apparmor_parser not found (install apparmor)" >&2; exit 1; }
[ "$(id -u)" -eq 0 ] || { echo "Error: run as root (sudo $0)" >&2; exit 1; }
source_profile="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)/seraph-backend"
# SERAPH_APPARMOR_DIR exists only for the repository's tests (a scratch directory).
target_dir="${SERAPH_APPARMOR_DIR:-/etc/apparmor.d}"
major="$(apparmor_parser --version | sed -n 's/^AppArmor parser version \([0-9][0-9]*\).*/\1/p' | head -n 1)"
if [ -z "$major" ]; then
    echo "Error: could not read the AppArmor parser version" >&2
    exit 1
fi
candidate="$(mktemp)"
trap 'rm -f "$candidate"' EXIT
if [ "$major" -ge 4 ]; then
    cat "$source_profile" > "$candidate"
else
    sed '/^  userns,$/d' "$source_profile" > "$candidate"
fi
# Compile first: a profile that does not parse is never installed for the boot-time load.
apparmor_parser -Q -K "$candidate"
chmod 0644 "$candidate"
mv -f "$candidate" "$target_dir/seraph-backend"
apparmor_parser -r -W "$target_dir/seraph-backend"
echo "seraph-backend installed in $target_dir and loaded (AppArmor parser $major)"
