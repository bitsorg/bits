#!/usr/bin/env bash
set -eu

cd "$(dirname "$0")/.."
TMP=$(mktemp -d 2>/dev/null || mktemp -d -t bitsshellcheck)
trap 'rm -rf "$TMP"' EXIT

sed -e 's/%([A-Za-z_]*)s/:/g' -e 's/%%/%/g' \
  src/bits/build/scripts/build_template.sh > "$TMP/build_template.sh"

scripts=()
while IFS= read -r f; do scripts+=("$f"); done < <(
  git ls-files '*.sh' ':!:tests/' ':!:src/bits/build/scripts/build_template.sh')
shellcheck --severity=error --exclude=SC1087 "$@" \
  "$TMP/build_template.sh" "${scripts[@]}" bits aliBuild
