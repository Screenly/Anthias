#!/bin/bash

# Compile every .po catalog under src/ into the .mo file Django loads.
# .mo files are build output (gitignored): the production image runs
# this in its locale-builder stage, the dev and test containers on
# start. Plain msgfmt rather than `manage.py compilemessages` so it
# needs no Python environment, only GNU gettext.
#
# `--check` fails the build on a broken entry, e.g. a translation that
# drops or renames a %(name)s placeholder its English source has.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

if ! command -v msgfmt > /dev/null; then
    echo "msgfmt not found: install GNU gettext first." >&2
    exit 1
fi

count=0
while IFS= read -r -d '' po; do
    msgfmt --check --output-file="${po%.po}.mo" "$po"
    count=$((count + 1))
done < <(find "$REPO_ROOT/src" -path '*/locale/*/LC_MESSAGES/*.po' -print0)

echo "Compiled $count translation catalog(s)."
