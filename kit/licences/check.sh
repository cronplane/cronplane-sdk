#!/bin/sh
# Checks the licences of an action's installed dependencies against the
# policy of the kit (grant.sh), with the exceptions the action lists:
#   check.sh <installed dependencies> <action folder> <SBOM to write>
# The SBOM (SPDX JSON, by Syft) is kept: it is published with the version.
set -eu

installed=$1 action=$2 sbom=$3
kit=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)

# The installed packages only (their own metadata gives the licence): not
# the lockfiles nor the CI files a package from git may carry.
syft scan "dir:$installed" -q -o "spdx-json=$sbom" \
	--override-default-catalogers python-installed-package-cataloger,javascript-package-cataloger
"$kit/grant.sh" "$sbom" "$action"
