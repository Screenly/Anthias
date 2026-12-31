# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Anthias is an open-source digital signage platform for Raspberry Pi and x86 PCs (formerly Screenly OSE). It manages and displays media assets (images, videos, web pages) on connected screens.

## Architecture

Anthias runs as a set of Docker containers:

- **anthias-server** (port 8080 inside the Docker network in prod, 8000 in dev) — uvicorn (ASGI) serving the Django web app (server-rendered templates with Alpine.js + htmx), REST API, the frontend's static assets (thin TypeScript bundles built by bun, served via WhiteNoise), uploaded media at `/anthias_assets/`, and the WebSocket endpoint at `/ws` (Django Channels with a Redis-backed channel layer). Plain HTTP on `anthias-server:8080` inside the Docker network only; it publishes no host port.
- **anthias-caddy** — the web front end on every install, owning host ports 80 and 443. `anthias-server` generates its JSON config and loads it through Caddy's admin API on a Unix socket in the `anthias-caddy-run` volume (`src/anthias_server/lib/caddy.py`). `:443` serves the web certificate (`lib/web_certificate.py`: the screen's self-signed node certificate from `lib/node_identity.py` by default, an upload from Settings / `bin/enable_ssl.sh --cert`, or Let's Encrypt with `--domain`); `:80` redirects the UI to HTTPS and still serves `/api/*` for one deprecation release. Extra sites register through `caddy.register_server_provider()` and always use the node certificate: `lib/management.py` adds the machine-to-machine site on host port 8443 (`/api/v2/*` only, tagged with an `X-Anthias-Listener` value that is a per-install secret in the Caddy run volume, which also vouches for the forwarded `X-Anthias-Client-Cert`) while the screen is joined to a multi-screen controller (or waiting for approval) or is one, and never while auth is off. A controller is a small CA (`controller/ca.py`, `lib/pki.py`; key under `~/.anthias/ssl/controller/`, created only when neither CA file exists, under an `fcntl` lock, and never replaced when one exists but can't be read: `CaUnavailableError`, shown on Screens; CRL numbers from the `CrlCounter` row; expired revocations pruned; not in backups unless the operator ticks "Include this device's keys", which adds node identity, CA and vault key encrypted with a password via `lib/identity_backup.py`): a join is only a request until the operator approves it on Screens (matching the check code both sides show), then the controller signs the screen's CSR and delivers the client certificate, its CA and its CRL (`POST /api/v2/pairing/certificate`). After that both directions are mutual TLS with CA **and** key pinning (`lib/pki.spki_sha256`, SHA-256 of the SubjectPublicKeyInfo, so renewals for the same key need no re-pin and a cert minted for another key, even with the CA key, is refused): Caddy on a managed screen's 8443 requires a client certificate from the controller's CA and `lib/management.M2MClientCertMiddleware` accepts only a non-revoked controller-role one whose key matches `ManagementController.controller_spki` (taken at join from the controller's node certificate, which must hash to the pinned fingerprint; returned in the join 202 and the approval/renewal payload as `controller_certificate`; screens approved before pins existed learn it from the pinned push handshake and refuse m2m calls until then); the controller's 8443 verifies screen certificates when given and forwards them as `X-Anthias-Client-Cert`, and `controller/push._screen_for` also requires the cert's key to match `Node.public_key_pem`, the key recorded on `JoinRequest.public_key_pem` from the pinned node cert at join, which is also the only key `join.approve()` signs a CSR for. REST calls to screens keep pinning the screen's node certificate fingerprint. A joined screen keeps a WebSocket open to its controller's m2m site (`lib/push.py` → `controller/push.py`, `/api/v2/controller/ws`), identified by that issued certificate, and pushes heartbeats and health; the controller sends CRL updates and renewed certificates back over it (one renewal per connection, only when due; the replaced certificate stays valid until the screen reconnects with the new one), and polls only screens without a live connection. The hourly `controller.tasks.controller_housekeeping` expires join requests, re-signs the CRL and renews over REST (`POST /api/v2/pairing/certificate`, for the key bound at join) the certificates of screens that didn't renew over push. Caddy tags web-interface requests `X-Anthias-Listener: ui` (overwriting any client value); on an approved, managed screen `lib/management.ManagedUILockdownMiddleware` turns those into a redirect to `/managed/` (sign-in and "Leave management" only) and a 403 for `/api/*`, leaving 8443 and in-network callers (viewer, webview) untouched. Every page shows a warning banner while authentication is off.
- **anthias-celery** — Async task queue (asset downloads, cleanup). Runs the same image as `anthias-server` with a CMD override that starts the Celery worker; the two services share the entire root filesystem to avoid duplicating ~825 MB of identical apt content per device. Publishes asset-update events back to the WebSocket consumers via the Channels Redis layer.
- **anthias-viewer** — Drives the display, receives instructions over the Redis pub/sub `anthias.viewer` channel, talks to anthias-server over HTTP.
- **redis** (port 6379) — Celery broker + result backend, Channels channel layer, and the viewer signalling bus (pub/sub channel + per-correlation-ID reply lists).
- **webview** — Qt-based browser for rendering content on the display; fetches `/anthias_assets/` from anthias-server.

Inter-service messaging is all Redis: WebSocket fan-out from Celery to browsers goes via Channels/Redis, and server↔viewer commands/replies use Redis pub/sub on `anthias.viewer` with BLPOP on `anthias.reply.<correlation-id>` for the few request-reply paths. The primary database is SQLite stored at `~/.anthias/anthias.db`, with configuration in `~/.anthias/anthias.conf`. (Pre-rebrand installations have these at `~/.screenly/screenly.db` and `~/.screenly/screenly.conf`; `bin/migrate_legacy_paths.sh` migrates them on upgrade and leaves back-compat symlinks.)

### Key Directories

All application code lives under `src/` (moved there from the old top-level `anthias_app/`, `anthias_django/`, `api/`, `static/src/`, `viewer/`, `lib/`).

- `src/anthias_server/` — the Django server: `app/` (server-rendered templates + Alpine.js/htmx, views, consumers, models, migrations, management commands, and `app/static/src/` TypeScript bundles), `api/` (REST API views/serializers/URLs for v1, v1.1, v1.2, v2), `django_project/` (settings, URLs, ASGI/WSGI), `lib/`
- `src/anthias_common/` — shared Python utilities (Redis, board/low-RAM helpers, device helpers)
- `src/anthias_viewer/` — Viewer service (scheduling, media player, Redis pub/sub messaging)
- `src/anthias_webview/` — C++ Qt WebView (Qt5 for the 32-bit armhf boards Pi 1/2/3; Qt6 for the arm64/x86 boards Pi 3-64/4/5, x86, Rock Pi 4)
- `src/anthias_host_agent/` — the Python host agent, kept as the contract reference for its replacement, `rust/anthias_host_agent`: a static binary run on the host by `anthias-host-agent.service` that publishes host facts (memory, board subtype, IPs) into Redis and runs `hostcmd` commands. The server image carries it; `bin/upgrade_containers.sh` installs it via `bin/install_host_agent.sh` after the signature check. `rust/scripts/check_host_agent.py` checks both agents write identical Redis bytes
- `rust/` — Cargo workspace for the host agent (above) and `anthias_native`, a PyO3/maturin extension with Rust versions of selected modules (today: backup member checks, `lib/backup_paths.py`; the backup restore extraction behind `backup_helper.recover()`; the upload image pipeline in `processing.py` for JPEG/PNG/TIFF/BMP/ICO/TGA, with Pillow kept for HEIC/AVIF/JPEG 2000; cargo-fuzz targets in `rust/fuzz` and `rust/anthias_native/fuzz`; `anthias_native.cec`, HDMI-CEC control from the [cec-rs](https://github.com/Screenly-Labs/cec-rs) kernel-CEC crate with Anthias' fan-out and bus lock in `rust/anthias_display`; `anthias_native.necpd`, Sharp/NEC display control from the [necpd](https://github.com/Screenly-Labs/necpd) crate; and `anthias_native.samsung` / `anthias_native.lg`, Samsung MDC and LG RS-232C power control from the [samsung-rs](https://github.com/Screenly-Labs/samsung-rs) and [lg-rs](https://github.com/Screenly-Labs/lg-rs) crates (`lib/samsung.py`, `lib/lg.py`, `lib/vendor_display.py`); all used by the viewer as alternative display-control backends to CEC via `lib/display_backend.py`, picked by `display_control`, set under Settings → Display control or through v2 `device_settings` (`lib/display_config.py` validates, `lib/serial_ports.py` lists ports, `viewer_sync_serial_ports` in `bin/lib/viewer/common.sh` keeps the viewer container's `/dev` in step with plugged adapters; the viewer applies a change on `reload` without a restart)). The backup and image modules retain Python fallbacks (`ANTHIAS_NATIVE_DISABLE=<module>|all`, `anthias_common/native.py`). HDMI-CEC (`anthias_native.cec`), Sharp/NEC (`anthias_native.necpd`), Samsung and LG (`anthias_native.samsung`, `anthias_native.lg`) require the Rust extension, including when `ANTHIAS_NATIVE_DISABLE` is set. Images install a wheel cross-compiled on the build platform by `docker/native-builder.j2` (never under QEMU); `uv sync` builds it from source, so host-side tests need a Rust toolchain. Docs: the "Rust extension" section of `website/content/docs/developer-documentation.md`
- `docker/` — Dockerfile Jinja2 templates for each service
- `tests/` — Python unit/integration tests
- `bin/` — Shell scripts for install, dev setup, testing, upgrades
- `tools/` — Utilities including Docker image builder (`tools.image_builder`)

### Project knowledge base

Deep, hard-won operational and hardware knowledge distilled from long-running debugging lives in committed skills under `.claude/skills/` (auto-discovered on clone; `.gitignore` un-ignores this path) — start at `.claude/MEMORY.md`:

- **testbed-qa** — validating changes on the physical hardware fleet
- **anthias-hardware** — per-board display/codec/rotation/audio internals
- **anthias-viewer** — viewer/server app internals and subtle bug root-causes
- **anthias-release** — balena/CalVer/CI/Sentry/telemetry operations (reference)
- **cut-release** — step-by-step runbook for cutting a tagged release

## Development Commands

### Dev Environment

```bash
./bin/start_development_server.sh                    # Start full dev environment (Docker)
docker compose -f docker-compose.dev.yml down        # Stop dev server
# Web UI at http://localhost:8000
```

### Frontend (TypeScript + Alpine.js/htmx)

```bash
bun install
bun run dev              # bun build + Tailwind, both in watch mode
bun run build            # Production build
bun run lint:check       # Bootstrap-residue check (bin/check-no-bootstrap.ts)
bun run lint:fix         # ESLint fix
bun run format:check     # Prettier check
bun run format:fix       # Prettier fix
bun test                 # Run tests
```

Inside Docker:
```bash
docker compose -f docker-compose.dev.yml exec anthias-server bun run dev
```

### Python Linting

```bash
uv venv && uv pip install --group dev-host
uv run ruff check .                    # Lint all Python files
uv run ruff check /path/to/file.py     # Lint specific file
```

### Python Tests

#### Local development (no Docker, no Redis required)

The unit suite runs on the host via uv. The root `conftest.py` sets
`ENVIRONMENT=test`, force-mocks `lib.utils.connect_to_redis` for every
test, and stubs `gi`/`pydbus` so viewer modules import without the
distro PyGObject stack. The SQLite test DB lands at
`<repo>/.anthias-test.db` (gitignored); CI overrides via
`ANTHIAS_TEST_DB_PATH` in `docker-compose.test.yml`.

```bash
# One-time host prep: libcec headers (cec wheel build dep). Skip if
# the cec system package is already installed.
sudo apt-get install -y libcec-dev

uv sync --group test
uv run pytest -m "not integration"
```

Integration tests (`-m integration`) drive Playwright (sync API)
against Chromium and still require the Docker stack; use the recipe
below.

#### Docker-based runs (CI parity, integration suite)

```bash
# Build and start test containers
uv run python -m tools.image_builder --dockerfiles-only --disable-cache-mounts --service redis --service test
docker compose -f docker-compose.test.yml up -d --build

# Prepare and run tests (integration and non-integration must be run separately)
docker compose -f docker-compose.test.yml exec anthias-test bash ./bin/prepare_test_environment.sh -s
docker compose -f docker-compose.test.yml exec anthias-test pytest -n auto -m "not integration"
# ANTHIAS_INTEGRATION_TEST=1 pins TEST.NAME to the same SQLite file the
# anthias-server container writes — required for Playwright tests that
# assert on Asset.objects after a browser-driven upload.
# --reuse-db skips pytest-django's destroy-and-recreate cycle so
# uvicorn's open handle stays valid; prepare_test_environment.sh has
# already applied migrations.
docker compose -f docker-compose.test.yml exec -e ANTHIAS_INTEGRATION_TEST=1 anthias-test pytest -m integration --reuse-db

# Coverage (CI uses these flags; --cov reads source/omit from pyproject.toml).
# CI fails the build when total line+branch coverage drops below 80%
# (`fail_under = 80` in [tool.coverage.report]).
docker compose -f docker-compose.test.yml exec anthias-test \
    pytest -n auto -m "not integration" --cov --cov-report=term
```

### Django Admin

```bash
export COMPOSE_FILE=docker-compose.dev.yml
docker compose exec anthias-server python manage.py createsuperuser
# Access at http://localhost:8000/admin/
```

## Coding Conventions

### Python
- Ruff for linting and formatting (line length: 79, single quotes)
- Target Python 3.11+
- Use type hints
- Exclude comments in generated code

### TypeScript
- The UI is server-rendered Django templates driven by Alpine.js + htmx; TypeScript is thin page bundles (`home.ts`, `apps.ts`, `splash.ts`, `vendor.ts`) under `src/anthias_server/app/static/src/`, built by bun. There is no React/Redux SPA.
- No `any` or `unknown` types
- Import order: built-in → third-party → local (alphabetically sorted, blank line between groups)
- Use `rem` instead of `px` in CSS

### Translations (i18n)
- All user-facing web UI text is translatable with Django's gettext tooling: `{% translate %}` / `{% blocktranslate trimmed %}` in templates (`{% load i18n %}` in every template that uses them), `gettext` / `gettext_lazy` in Python, and `gettext` / `interpolate` from `static/src/i18n.ts` in TypeScript. Strings in Alpine expressions or inline scripts: `{% translate "…" as x %}` then `'{{ x|escapejs }}'`.
- Named placeholders only (`%(name)s`), never f-strings / template literals in a marked string. Never translate the REST API (`src/anthias_server/api/`), logs or developer-facing exceptions.
- After changing UI text run `bin/update_translations.sh` and translate the new entries in every `src/anthias_server/locale/*/LC_MESSAGES/*.po`; `tests/test_i18n.py` fails on untranslated or fuzzy entries. `.mo` files are build output (`bin/compile_translations.sh`), never committed. Full guide: "Translations" in `website/content/docs/developer-documentation.md`.

### Qt/C++ (WebView)
- Use macros for Qt5/Qt6 cross-version compatibility

### Django templates
- `{# … #}` only comments out a single line. Anything that wraps to the next line renders verbatim in the page. Use `{% comment %}…{% endcomment %}` for any comment that does not fit on one line.

## Working conventions

Process and workflow rules for this repo (the deeper "why" for each lives in the knowledge-base skills):

- **Fix the root cause; no hacky fallbacks.** Anthias must work out of the box. Prefer fixes at the install / bootstrap / startup-ordering layer (or upstream) over hardcoded values baked into ship-to-customer config. If only a per-container hardcode is possible, surface the tradeoff explicitly.
- **Never `network_mode: host`** for any service. Keep bridge isolation; route host-only data (IPs, MACs, interfaces) via the host agent → Redis.
- **Never break the REST API.** v1, v1.1, v1.2, and v2 are all supported; request/response shape, status codes, and field semantics stay stable per version. A wire-shape change goes through a new API version, never a mutation of an existing one.
- **No `#NNN` in PR bodies.** GitHub auto-links every `#NNN` to a PR/issue and silently cross-references the wrong one. Spell out external references; reserve `#NNN` for a genuine PR/issue in this repo.
- **No `# noqa` / `# type: ignore` suppressions** when a proper idiom fixes the root cause (`from mod import name as name` for re-exports, `_arg` for unused callback args, `__all__` for star-imports).
- **Don't game linters — annotate genuine false positives.** For a real SonarCloud false positive use inline `# NOSONAR` with a reason (http-to-localhost is a safe `python:S5332` FP). Never contort working code to dodge a rule.
- **Run BOTH `ruff check` AND `ruff format --check`** before any Python push — CI runs both. Also `uv run mypy .` project-wide.
- **Open PRs ready-for-review, not draft** (drafts don't trigger Copilot review).
- **Copilot review loop:** re-request via `gh pr edit <pr> --add-reviewer copilot-pull-request-reviewer` (pushes don't auto-trigger); never post `@Copilot` trigger/summary comments; after every push pull Copilot's comments AND resolve the threads the push addressed; iterate until a fresh pass returns no actionable comments.
- **Forum replies (forums.screenly.io): plain, non-technical language.** Lead with what it means for the user, drop jargon, keep it short and warm. No em-dashes. Always link PRs/releases as markdown links, never bare `#NNN`/version text. Only mark Solved what the code confirms.
- **US English website copy** (color, customization, organize/recognize). Paraphrase British third-party UI labels rather than quoting them.
- **New website scripts/bundles are TypeScript** (`.ts`). Apply PageSpeed guardrails by default: defer JS, lazy-load non-LCP images, mark the LCP image `loading="eager"` + `fetchpriority="high"` rather than adding a `rel=preload` (markup the parser can see needs no preload), explicit width/height + `aspect-ratio` for CLS, respect `prefers-reduced-motion`. If a preload is ever genuinely required — a CSS background or JS-injected source — it must be WebP-to-WebP only, and `imagesrcset` must be built with `safeHTMLAttr`: Go's html/template escapes it as a single URL and silently percent-encodes the srcset separators.
- **Audit whole log spans holistically, not naive grep** — a fixed marker set only finds failure modes you predicted. Verify the positive (is it actually playing the right content?), compare before vs after, and treat first-few-minutes post-OTA crash-loops as possible restart transients (re-check current state before flagging).
- **No device identifiers in public CI logs** — Actions logs are world-readable; scripts default to aggregate-only output, per-device detail behind a local-only `--verbose` flag.

## API Versions

The REST API has multiple versions at `/api/v1/`, `/api/v1.1/`, `/api/v1.2/`, and `/api/v2/`. The v2 API (in `src/anthias_server/api/views/v2.py`) is the current primary API using DRF with drf-spectacular for OpenAPI schema generation.
