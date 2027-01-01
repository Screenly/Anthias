#!/bin/bash

# vim: tabstop=4 shiftwidth=4 softtabstop=4
# -*- sh-basic-offset: 4 -*-

# Install the host agent (anthias-host-agent.service) from an Anthias
# server image.
#
# The agent is a static Rust binary (rust/anthias_host_agent) that the
# server image carries at /usr/local/lib/anthias/anthias-host-agent but
# never runs. upgrade_containers.sh calls this with the server image it has
# just pulled and verified, so the host side always comes from the same
# signed release as the containers, with no separate download to trust.
#
# Usage: install_host_agent.sh <server image>

set -euo pipefail

IMAGE="${1:?usage: $0 <server image>}"
SOURCE=/usr/local/lib/anthias/anthias-host-agent
TARGET=/usr/local/bin/anthias-host-agent
UNIT=anthias-host-agent.service

WORKDIR="$(mktemp -d)"
CONTAINER=""
function cleanup() {
    if [[ -n "${CONTAINER}" ]]; then
        sudo docker rm -f "${CONTAINER}" >/dev/null 2>&1 || true
    fi
    sudo rm -rf "${WORKDIR}"
}
trap cleanup EXIT

# `docker create` never starts anything; it only gives `docker cp` a
# filesystem to read from.
CONTAINER="$(sudo docker create "${IMAGE}")"
sudo docker cp "${CONTAINER}:${SOURCE}" "${WORKDIR}/anthias-host-agent"

# Catches a missing file or a binary for the wrong architecture before it
# replaces a working one.
if ! VERSION="$(sudo "${WORKDIR}/anthias-host-agent" --version)"; then
    echo "The host agent in ${IMAGE} does not run on this host." >&2
    exit 1
fi

CHANGED=false
if ! sudo cmp -s "${WORKDIR}/anthias-host-agent" "${TARGET}"; then
    # Install next to the target and rename over it: atomic, and a running
    # agent keeps executing the file it started from until it's restarted.
    sudo install -m 0755 -o root -g root \
        "${WORKDIR}/anthias-host-agent" "${TARGET}.new"
    sudo mv -f "${TARGET}.new" "${TARGET}"
    CHANGED=true
    echo "Installed ${VERSION} to ${TARGET}."
fi

# Ansible installs and starts the unit before the containers are pulled.
# On a fresh install, or the first upgrade from the Python agent, the
# binary wasn't there yet and ConditionFileIsExecutable skipped the start,
# so start it now. Restart it when the binary changed.
if systemctl cat "${UNIT}" >/dev/null 2>&1; then
    if [[ "${CHANGED}" = true ]] || ! systemctl is-active --quiet "${UNIT}"; then
        sudo systemctl restart "${UNIT}"
    fi

    # The Python agent's venv stays until the binary is running, so the
    # unit can fall back to it (see the unit's ExecStart). Once the unit
    # is up on the binary, the venv is dead weight: remove it.
    #
    # A unit installed before the binary existed runs the Python agent
    # from the venv and nothing else. Ansible replaces it, but someone
    # who runs upgrade_containers.sh straight after a `git pull` skips
    # ansible and keeps the old unit, which is still active here because
    # it is running Python. Removing the venv then would kill the host
    # agent on its next start, so leave it until the unit can run the
    # binary. Ask systemd for the effective ExecStart rather than reading
    # the unit file: a drop-in can override it.
    AGENT_USER="$(systemctl show -p User --value "${UNIT}")"
    AGENT_HOME="$(getent passwd "${AGENT_USER:-root}" | cut -d: -f6)"
    LEGACY_VENV="${AGENT_HOME}/installer_venv"
    if [[ -n "${AGENT_HOME}" && -d "${LEGACY_VENV}" ]]; then
        EXEC_START="$(systemctl show -p ExecStart --value "${UNIT}")"
        if [[ "${EXEC_START}" != *"${TARGET}"* ]]; then
            echo "${UNIT} still runs the Python host agent, so" \
                 "${LEGACY_VENV} stays. Re-run the Anthias installer to" \
                 "switch it to ${TARGET}." >&2
            exit 0
        fi
        sleep 2
        if systemctl is-active --quiet "${UNIT}"; then
            sudo rm -rf "${LEGACY_VENV}"
            echo "Removed the retired host agent venv at ${LEGACY_VENV}."
        fi
    fi
fi
