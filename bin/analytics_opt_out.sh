#!/bin/bash
#
# Print `true` when anthias.conf opts out of analytics and error
# reporting, `false` otherwise.
#
# Usage: analytics_opt_out.sh [path/to/anthias.conf]
#        (defaults to ~/.anthias/anthias.conf)
#
# `analytics_opt_out` in [main] is the one switch for everything that
# reports home: Google Analytics, Anthias's own Sentry, and Sentry in the
# anthias-wifi-connect container. The first two read anthias.conf
# themselves. wifi-connect is an upstream image built FROM scratch that
# only takes environment variables, so bin/upgrade_containers.sh calls
# this and renders the answer into docker-compose.yml as
# WIFI_CONNECT_NO_SENTRY. Doing it there is what keeps the opt-out
# across upgrades, since docker-compose.yml is regenerated every run.
#
# Matches the server's reading of the same key (configparser's
# getboolean, see src/anthias_server/settings.py): case-insensitive key,
# `=` or `:`, and 1/yes/true/on for "opted out". Anything else, a
# missing key or a missing file is `false`, the server's default too.
# Always prints exactly one word and exits 0: wifi-connect parses the
# value strictly, and a value it rejects would stop the portal starting.

conf="${1:-${HOME}/.anthias/anthias.conf}"

if [[ ! -f "${conf}" || ! -r "${conf}" ]]; then
    echo false
    exit 0
fi

awk '
    BEGIN { section = ""; value = "" }
    {
        sub(/\r$/, "")
        line = $0
        sub(/^[ \t]+/, "", line)
    }
    line ~ /^[#;]/ { next }
    line ~ /^\[/ {
        section = line
        sub(/^\[/, "", section)
        sub(/\].*$/, "", section)
        next
    }
    section == "main" {
        split_at = match(line, /[=:]/)
        if (!split_at) next
        key = tolower(substr(line, 1, split_at - 1))
        sub(/[ \t]+$/, "", key)
        if (key != "analytics_opt_out") next
        value = tolower(substr(line, split_at + 1))
        gsub(/^[ \t]+|[ \t]+$/, "", value)
    }
    END {
        if (value == "1" || value == "yes" || value == "true" || value == "on")
            print "true"
        else
            print "false"
    }
' "${conf}" 2>/dev/null || echo false
