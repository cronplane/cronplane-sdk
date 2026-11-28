#!/bin/sh
# Checks the licences of an SBOM against the policy of the kit (grant.yaml),
# with the exceptions the action lists:
#   grant.sh <SBOM> <action folder>
# An exception is a line of <action folder>/licence-exceptions.txt:
#   <package>  # <reason>
set -eu

sbom=$1 action=$2
kit=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
config=$(mktemp)
trap 'rm -f "$config"' EXIT

grep -v '^ignore-packages:' "$kit/grant.yaml" > "$config"
echo 'ignore-packages:' >> "$config"
exceptions="$action/licence-exceptions.txt"
if [ -f "$exceptions" ]; then
	while IFS= read -r line || [ -n "$line" ]; do
		case $line in '' | '#'*) continue ;; esac
		package=$(printf '%s' "$line" | sed 's/[[:space:]]*#.*$//')
		reason=$(printf '%s' "$line" | sed -n 's/^[^#]*#[[:space:]]*//p')
		# A package name only: nothing else reaches the configuration.
		if ! printf '%s' "$package" | grep -Eq '^[A-Za-z0-9@/._-]+$'; then
			echo "licence-exceptions.txt: '$package' is not a package name" >&2
			exit 1
		fi
		if [ -z "$reason" ]; then
			echo "licence-exceptions.txt: $package has no reason (# why it is accepted)" >&2
			exit 1
		fi
		printf '  - "%s"\n' "$package" >> "$config"
	done < "$exceptions"
fi

# grant refuses an OR as soon as one alternative is refused: the kit keeps
# the first alternative the policy allows, in a copy (the SBOM kept is
# the one written).
chosen=$(mktemp)
trap 'rm -f "$config" "$chosen"' EXIT
uv run --quiet --project "$kit/../python" cronplane-kit choose "$sbom" --policy "$kit/grant.yaml" --out "$chosen"
grant check -c "$config" "$chosen"
