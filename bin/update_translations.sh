#!/bin/bash

# Re-extract translatable strings into the .po catalogs under
# src/anthias_server/locale/. Run after adding or changing user-facing
# text, then translate the new/fuzzy entries and commit the .po files.
#
#   bin/update_translations.sh          # refresh every existing language
#   bin/update_translations.sh de fr    # also start catalogs for de, fr
#
# Two gettext domains, both Django's standard tooling:
#   django    templates + Python (`{% translate %}`, `gettext()`)
#   djangojs  the TypeScript bundles (`gettext()` from static/src/i18n.ts)
#
# Needs GNU gettext (`apt-get install gettext` / `brew install gettext`)
# and the project's Python environment (`uv sync`).
#
# See "Translations" in website/content/docs/developer-documentation.md.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SERVER_DIR="$REPO_ROOT/src/anthias_server"
LOCALE_DIR="$SERVER_DIR/locale"

if ! command -v xgettext > /dev/null; then
    echo "xgettext not found: install GNU gettext first." >&2
    exit 1
fi

PYTHON=(python)
if [[ -z "${VIRTUAL_ENV:-}" ]] && command -v uv > /dev/null; then
    PYTHON=(uv run --project "$REPO_ROOT" python)
fi

LANG_ARGS=()
for code in "$@"; do
    LANG_ARGS+=(--locale "$code")
done
if [[ ${#LANG_ARGS[@]} -eq 0 ]]; then
    LANG_ARGS=(--all)
fi

# File names without line numbers keep a re-run from rewriting every
# entry whenever unrelated code moves up or down a few lines.
COMMON_ARGS=(
    --add-location=file
    --no-obsolete
    --ignore 'locale/*'
    --ignore 'app/static/dist/*'
    --ignore '*.test.ts'
)

mkdir -p "$LOCALE_DIR"
cd "$SERVER_DIR"
export PYTHONPATH="$REPO_ROOT/src${PYTHONPATH:+:$PYTHONPATH}"
export DJANGO_SETTINGS_MODULE=anthias_server.django_project.settings

"${PYTHON[@]}" -m anthias_server.manage makemessages \
    --domain django --extension html,txt,py \
    "${LANG_ARGS[@]}" "${COMMON_ARGS[@]}"

"${PYTHON[@]}" -m anthias_server.manage makemessages \
    --domain djangojs --extension ts \
    "${LANG_ARGS[@]}" "${COMMON_ARGS[@]}"
