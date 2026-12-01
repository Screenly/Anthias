#!/usr/bin/env bash
# Real QtWebEngine navigation/reset regressions, served by a local HTTP server.
# Requires the production Qt development modules plus QtTest. No display needed.
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p src/anthias_webview/tests/build-interactive
cd src/anthias_webview/tests/build-interactive
qmake6 ../interactive.pro
make -j"${JOBS:-2}"
QT_QPA_PLATFORM=offscreen QT_QUICK_BACKEND=software \
    QTWEBENGINE_CHROMIUM_FLAGS="${QTWEBENGINE_CHROMIUM_FLAGS:-} --disable-gpu" \
    ./InteractiveTests "$@"
