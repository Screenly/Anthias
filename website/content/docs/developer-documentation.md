---
title: "Developer Documentation"
description: "Develop and contribute to Anthias: architecture, services, building, and testing."
slug: "development"
aliases:
  - "/docs/developer-documentation/"
---

## Understanding the components that make up Anthias

Here is a high-level overview of the different components that make Anthias:

![Anthias Diagram Overview](/docs/d2/anthias-diagram-overview.svg)

These components and their dependencies are mostly installed and handled with Ansible and Docker.

* The **web app** component (`anthias-server`) serves every HTTP route, behind the Caddy front end, via uvicorn (ASGI). It runs the Django front-end + REST API, serves static assets via WhiteNoise, streams uploaded media at `/anthias_assets/`, and exposes the WebSocket endpoint at `/ws` via Django Channels. `/ws` follows the same authentication switch as the rest of the app: with **Authentication** set to **Basic auth** in Settings, the handshake must carry a logged-in browser session or it is refused; with authentication disabled the endpoint is open, like every other surface on the device. Authorization does not outlive the handshake. Turning authentication on, or rotating the operator's username or password (from the settings page, the API, or the Django admin), closes every open socket; with authentication enabled, any socket that survives the close — the close is best-effort, since it travels over Redis — stops receiving updates from that moment on. (Rotating credentials while authentication is *disabled* closes the sockets too, but a survivor keeps working: in that mode the device is open by contract and there are no credentials in force to revoke.) (That last guarantee covers changes made through the web app, which is the process holding the sockets; a password changed by `manage.py changepassword` on the device relies on the close alone.) Turning authentication *off* also closes them, but a socket that survives that close keeps working, because the device is open by contract in that mode and there is nothing left to revoke. It speaks plain HTTP inside the Docker network only; the **anthias-caddy** front end terminates TLS on ports 80 and 443 for every install (see [TLS / SSL](/docs/#tls--ssl)).
* The **viewer** (`anthias-viewer`) is what drives the screen (e.g., shows web page, image or video). It fetches media from `anthias-server` over HTTP.
* The **Celery** (`anthias-celery`) component is for asynchronously queueing and executing tasks outside the HTTP request-response cycle (e.g., yt-dlp downloads, asset cleanup). It pushes asset-update events to connected WebSocket clients via the Redis-backed Channels layer.
* **Redis** (`redis`) is used as the Celery broker/result backend and as the Channels channel layer.
* **Caddy** (`anthias-caddy`) is the web front end on every install. It owns host ports 80 and 443 (and 8443 for [multi-screen management](/docs/multi-screen/) while the device is a controller or a managed screen), terminates TLS and proxies to `anthias-server`. `anthias-server` generates its configuration.
* The **database** component uses **SQLite** for storing the assets information.

## Dockerized development environment

To simplify development of the server module of Anthias, we've created a Docker container. This is intended to run on your local machine with the Anthias repository mounted as a volume.

> **Important**
>
> * Make sure that you have [installed Docker](https://docs.docker.com/engine/install/) on your machine before proceeding.
> * Anthias is using Docker's [buildx](https://docs.docker.com/engine/reference/commandline/buildx/) for the image builds. This is used both for cross compilation as well as for local caching. You might need to run `docker buildx create --use` first.

Assuming you're in the source code repository, simply run:

```bash
$ ./bin/start_development_server.sh

# The console output was truncated for brevity.
# ...

[+] Running 4/4
 ✔ Network anthias_default                Created                            0.1s
 ✔ Container anthias-redis-1              Started                            0.2s
 ✔ Container anthias-anthias-server-1     Started                            0.3s
 ✔ Container anthias-anthias-celery-1     Started                            0.4s
```

> **Note**
>
> The script first renders the Dockerfiles from their templates inside a helper
> Docker container (Python and [uv](https://docs.astral.sh/uv/) run there, not on
> your machine), then builds and starts the `anthias-server`, `anthias-celery` and
> `redis` containers from `docker-compose.dev.yml`. This keeps the development
> environment consistent across different machines.

Running the command above will start the development server and you should be able to
access the web interface at `http://localhost:8000`.

To stop the development server, run the following:

```bash
docker compose -f docker-compose.dev.yml down
```

## Building containers on the Raspberry Pi

> **Note**
>
> Make sure that you have Docker installed on the device before proceeding.

```bash
$ ENVIRONMENT=production \
    ./bin/generate_dev_mode_dockerfiles.sh
$ MODE=build \
    ./bin/upgrade_containers.sh
```

## Django admin site

Create a superuser account:

```bash
$ export COMPOSE_FILE=docker-compose.dev.yml
$ docker compose exec anthias-server \
    python manage.py createsuperuser
# You will be prompted to enter a username, an email address, and a password.
```

Once you have created a superuser account, you can open the Django admin site at `http://localhost:8000/admin/` (with a trailing slash)
and login with the credentials you just created.


## Testing
### Running the unit tests

Build and start the containers.

```bash
$ uv run python -m tools.image_builder \
  --dockerfiles-only \
  --disable-cache-mounts \
  --service redis \
  --service test
$ docker compose \
    -f docker-compose.test.yml up -d --build
```

Run the unit tests.

```bash
$ docker compose \
    -f docker-compose.test.yml \
    exec anthias-test bash ./bin/prepare_test_environment.sh -s

# Integration and non-integration tests should be run separately as the
# former doesn't run as expected when run together with the latter.

$ docker compose \
    -f docker-compose.test.yml \
    exec anthias-test pytest -n auto -m "not integration"

$ docker compose \
    -f docker-compose.test.yml \
    exec -e ANTHIAS_INTEGRATION_TEST=1 anthias-test \
    pytest -m integration --reuse-db
```

The unit tests (everything except the integration suite) can also run directly on
your machine, without Docker or Redis. `uv sync` compiles the Rust extension, so
this needs a Rust toolchain (see [the Rust extension](#the-rust-extension-anthias_native)):

```bash
$ uv sync --group test
$ uv run pytest -m "not integration"
```

### The QA checklist

We've also provided a [checklist](/docs/qa/) that can serve as a guide for testing Anthias manually.

## Generating CSS and JS files

To get started, you need to start the development server first. See this [section](#dockerized-development-environment)
for details.

### Starting the bundler in development mode

To start [Bun](https://bun.sh/) in development (watch) mode, run the following command:

```bash
$ docker compose -f docker-compose.dev.yml exec anthias-server \
    bun run dev
```

This runs `bun build --watch` for JS/TS and `sass --watch` for SCSS in parallel.
Making changes to the TypeScript, TSX, or SCSS files will automatically trigger a recompilation,
generating the corresponding bundle and CSS files.

### Formatting and linting TypeScript code

To run the linting and formatting checks on the TypeScript code, run the following command:

```bash
$ docker compose -f docker-compose.dev.yml exec anthias-server \
    bun run lint:check
$ docker compose -f docker-compose.dev.yml exec anthias-server \
    bun run format:check
```

If you want to fix the linting errors and formatting issues, run the following command:

```bash
$ docker compose -f docker-compose.dev.yml exec anthias-server \
    bun run lint:fix
$ docker compose -f docker-compose.dev.yml exec anthias-server \
    bun run format:fix
```

### Closing the transpiler

Just press `Ctrl-C` to close the bundler watch.

## Translations

The web interface is translated with Django's standard gettext tooling. English is the source language: every string is written in English in the code, and each other language is a gettext catalog that maps the English text to its translation. The interface ships in German (`de`), Esperanto (`eo`), French (`fr`), Spanish (`es`) and Brazilian Portuguese (`pt-br`).

### How it fits together

| Layer | Marked with | Catalog |
|---|---|---|
| Django templates | `{% load i18n %}`, then `{% translate %}` / `{% blocktranslate %}` | `src/anthias_server/locale/<lang>/LC_MESSAGES/django.po` |
| Python (views, toasts, page context) | `gettext()` / `gettext_lazy()` / `ngettext()` from `django.utils.translation` | the same `django.po` |
| TypeScript bundles | `gettext()` / `ngettext()` / `pgettext()` / `interpolate()` from `static/src/i18n.ts` | `src/anthias_server/locale/<lang>/LC_MESSAGES/djangojs.po` |

* `LANGUAGES` in `src/anthias_server/django_project/settings.py` lists the languages the interface offers. `LOCALE_PATHS` points at the single `src/anthias_server/locale/` directory.
* `anthias_server.lib.i18n.AnthiasLocaleMiddleware` (Django's `LocaleMiddleware`) picks the language for each request: the language cookie set by the picker under **Settings → Language** (Django's `set_language` view at `/i18n/setlang/`), then the browser's `Accept-Language`, then English. The viewer's webview sends the device's system locale as `Accept-Language`, so the splash page follows it too.
* The REST API (`/api/...`) is always English, whatever the client asks for: its messages are part of the versioned API contract. Don't mark strings under `src/anthias_server/api/` for translation.
* The TypeScript bundles read their strings from Django's `JavaScriptCatalog`, served at `/jsi18n/` and loaded by `base.html` before the bundles. `static/src/i18n.ts` wraps it and falls back to the English text when no catalog is loaded (as under `bun test`).
* `.po` files are committed; the compiled `.mo` files are build output and gitignored. The production image compiles them in its `locale-builder` stage (`docker/Dockerfile.server.j2`), the development and test containers on start, all through `bin/compile_translations.sh`.

### Marking strings

Templates:

```django
{% load i18n %}
<h2>{% translate "Display schedule" %}</h2>
<button aria-label="{% translate 'Close' %}">…</button>
{% blocktranslate trimmed with name=asset.name %}
  Delete {{ name }}?
{% endblocktranslate %}
{% blocktranslate count counter=assets|length trimmed %}
  {{ counter }} asset{% plural %}{{ counter }} assets
{% endblocktranslate %}
```

Strings inside Alpine.js expressions or inline scripts are bound to a variable first and escaped for JavaScript:

```django
{% translate "Saving…" as saving_label %}
<span x-text="busy ? '{{ saving_label|escapejs }}' : ''"></span>
```

Python:

```python
from django.utils.translation import gettext as _

toast = ('success', _('Uploaded %(name)s') % {'name': upload_name})
```

Use `gettext_lazy` for anything evaluated at import time (module constants, class attributes) and coerce it with `str()` before it goes into JSON or an HTTP header.

TypeScript:

```ts
import { gettext, interpolate } from './i18n'

store.push('success', interpolate(gettext('Uploaded %(name)s'), { name }))
```

Rules that keep the catalogs usable:

* Mark whole sentences, never fragments glued together, so translators can reorder words.
* Use named placeholders (`%(name)s`), never f-strings, `.format()` or template literals inside a marked string: the extractor only sees string literals.
* Give short, ambiguous words a context (`{% translate "Open" context "verb" %}`, `pgettext('verb', 'Open')`), and leave a `Translators:` comment when the meaning isn't obvious.
* Don't translate brand names, log messages, developer-facing exceptions, or the REST API.

After changing user-facing text, refresh the catalogs and translate what's new:

```bash
$ bin/update_translations.sh
```

The script runs `manage.py makemessages` for both domains and every existing language. It needs GNU gettext (`sudo apt-get install gettext`, or `brew install gettext` on macOS) and the project's Python environment (`uv sync`). New and changed strings appear in the `.po` files with an empty or `fuzzy` translation. `tests/test_i18n.py` fails while any shipped catalog has an untranslated or fuzzy entry, or a translation that drops a placeholder.

### Adding a language

1. Add the language to `LANGUAGES` in `src/anthias_server/django_project/settings.py`, with its name written in the language itself (for example `('de', 'Deutsch')`). Use the [language code Django uses](https://github.com/django/django/blob/main/django/conf/global_settings.py) for it.
2. Create its catalogs:

   ```bash
   $ bin/update_translations.sh de
   ```

   This writes `src/anthias_server/locale/de/LC_MESSAGES/django.po` and `djangojs.po`. Fill in the header (`Language-Team`, `Last-Translator`) and check that `Plural-Forms` matches the language. For a regional variant, pass the locale name rather than the language code: `pt-br` in `LANGUAGES` is `bin/update_translations.sh pt_BR` and lives in `locale/pt_BR/`. A browser asking only for the base language (`pt`) or another region (`pt-PT`) is then served that variant.
3. Translate every entry, in any gettext editor ([Poedit](https://poedit.net/), Weblate, Lokalize) or by hand. Keep placeholders such as `%(name)s` and HTML tags exactly as they appear in the English text. Remove the `fuzzy` flag from entries you've checked.
4. If the date picker has a locale for the language, add it to the Flatpickr locale map in `src/anthias_server/app/static/src/home/flatpickr-locale.ts` and its test.
5. Compile and check:

   ```bash
   $ bin/compile_translations.sh
   $ uv run pytest tests/test_i18n.py
   ```

   Then start the development server, choose the language under **Settings → Language**, and click through the pages. Look for text that is still in English (a string that isn't marked yet) and for translations that are too long for their buttons.
6. Commit the `.po` files and the settings change. Don't commit `.mo` files.

## Linting Python code locally

The project uses `ruff` for linting the Python codebase. While the linter is being run on the CI/CD pipeline,
you can also run it locally. There are several ways to do this.

### Run the linter using `act`

[`act`](https://nektosact.com/) lets you run GitHub Actions locally. This is useful for testing the CI/CD pipeline locally.
See the [act installation instructions](https://nektosact.com/installation/index.html).

After installing and setting up `act`, run the following command:

```bash
$ act -W .github/workflows/python-lint.yaml
```

The command above will run the linter on the all the Python files in the repository. If you want to run the linter
on a specific file, you can try the commands in the next section.

### Running the linter using `uv`

You have to install `uv` first. See the
[uv installation instructions](https://docs.astral.sh/uv/getting-started/installation/).

After installing uv, run the following commands:

```bash
# Install the dependencies
$ uv venv
$ uv pip install --group dev-host
$ uv run ruff check .
```

To run the linter on a specific file, run the following command:

```bash
$ uv run ruff check /path/to/file.py
```

## The Rust extension (`anthias_native`)

Some modules have a Rust implementation in `rust/anthias_native`, a Python
extension module built with [PyO3](https://pyo3.rs/) and
[maturin](https://www.maturin.rs/). Django stays the application: the Python
module is still the public interface and calls into Rust, with Python fallbacks for backup and image processing. The extension covers:

- `backup`: the backup member checks (`src/anthias_server/lib/backup_paths.py`)
  and the backup restore extraction (`recover()` in
  `src/anthias_server/lib/backup_helper.py`).
- `image`: the upload image pipeline in `src/anthias_server/processing.py`
  (decode, pixel cap, low-RAM resize, EXIF orientation, WebP/JPEG/PNG encode)
  for JPEG, PNG, TIFF, BMP, ICO and TGA. HEIC/HEIF, AVIF and JPEG 2000 have no
  Rust decoder and always go through Pillow and pillow-heif, so Pillow stays a
  dependency.
- `cec`: Linux HDMI-CEC adapter discovery and power control through
  `rust/anthias_display`, which adds Anthias' multi-display fan-out and
  bus lock on top of the [cec-rs](https://github.com/Screenly-Labs/cec-rs)
  kernel-CEC crate. The viewer uses the native extension for CEC
  regardless of `ANTHIAS_NATIVE_DISABLE`.
- `necpd`: Sharp/NEC display control and diagnostics
  (`src/anthias_server/lib/necpd.py`, used by the viewer through
  `lib/display_backend.py`). The [necpd](https://github.com/Screenly-Labs/necpd) crate provides the
  protocol, serial and TCP transports, Compute Module UART detection,
  diagnostics and a CLI. The viewer image carries the native wheel and
  uses it regardless of `ANTHIAS_NATIVE_DISABLE`.
- `samsung` and `lg`: Samsung MDC and LG RS-232C display power control
  (`src/anthias_server/lib/samsung.py` and `lib/lg.py`, sharing
  `lib/vendor_display.py`, used by the viewer through
  `lib/display_backend.py`). The protocols come from the
  [samsung-rs](https://github.com/Screenly-Labs/samsung-rs) and
  [lg-rs](https://github.com/Screenly-Labs/lg-rs) crates;
  `rust/anthias_display` maps both into the shared power interface and
  gives lg-rs samsung-rs's serial port, so the wheel links one serial
  implementation. samsung-rs is built without its `tls` feature, so
  PIN-authenticated MDC is not available. Like `necpd`, these require
  the native extension.

Operators choose between these under **Settings → Display control**, or
through `PATCH /api/v2/device_settings`. Both validate with
`lib/display_config.py`, and the viewer picks the backend again when the
settings change. Serial ports are listed from `/sys/class/tty`
(`lib/serial_ports.py`); `viewer_sync_serial_ports` in
`bin/lib/viewer/common.sh` creates the matching device nodes in the viewer
container and gives the viewer access to them.

The restore is where a device reads a file a user uploaded, so it is the part
that has to hold up against hostile input. `rust/anthias_native/src/archive.rs`
reads the tar stream with a fixed memory ceiling, and `restore.rs` writes each
member through a directory handle it has checked, to a hidden file that is then
renamed into place. Python still does the steps around it: the version check,
the database copy through SQLite, the credential reset and the device keys.

### Building it locally

Install Rust with [rustup](https://rustup.rs/). `rust/rust-toolchain.toml` pins
the compiler version, and rustup installs it the first time you build. Then:

```bash
$ uv sync --group test
```

`uv sync` builds the extension and installs it into `.venv`. It rebuilds it
whenever a file under `rust/anthias_native/src/` or a `Cargo.toml` changes. To
force a rebuild:

```bash
$ uv sync --group test --reinstall-package anthias-native
```

The checks CI runs on the Rust code (from `rust/`):

```bash
$ cargo fmt --all --check
$ cargo clippy --all-targets --all-features -- -D warnings
$ cargo test --no-default-features
$ cargo deny check    # needs cargo-deny
```

`cargo test` runs without the `python` feature: that tests the plain Rust code
without linking against libpython. The Python bindings are covered by the
Python tests, which run against both implementations (see
`tests/test_backup_helper.py`, `tests/test_native_backup_paths.py`,
`tests/test_native_backup_restore.py`, `tests/test_processing.py` and
`tests/test_native_image.py`, which compares the Rust and Pillow output pixel
by pixel).

### Fuzzing

The fuzz targets use
[cargo-fuzz](https://rust-fuzz.github.io/book/cargo-fuzz.html) and need a
nightly toolchain (`cargo install cargo-fuzz`).

`rust/fuzz` holds the targets for the restore: `member_validator` checks that
no member name it accepts lands outside the runtime directories, and
`archive_reader` feeds the tar reader arbitrary bytes. From `rust/`:

```bash
$ cargo +nightly fuzz run member_validator -- -max_total_time=300
$ cargo +nightly fuzz run archive_reader -- -max_total_time=300 -malloc_limit_mb=16
```

The `Rust` workflow runs each for a minute on every change.

The image decoders have their own target, which runs from
`rust/anthias_native`:

```bash
$ cargo +nightly fuzz run decode
```

Seeding `fuzz/corpus/decode/` with a few small images of each format first
gets it to the interesting code much sooner.

### How it ships

The images never compile Rust under QEMU. The `native-builder` stage in
`docker/native-builder.j2` runs on the build machine's own architecture and
cross-compiles an abi3 wheel (CPython 3.13 and later) for the board, using zig
as the linker. `uv-builder` then installs that wheel into the image's virtualenv.
The `Rust` workflow builds the same wheels for x86_64, aarch64 and armv7, checks
each one, and keeps them as build artifacts.

To check a wheel on a device, install it into a Python 3.13 virtualenv and run
the check script from a checkout:

```bash
$ python3 -m venv /tmp/venv
$ /tmp/venv/bin/pip install anthias_native-*-manylinux_2_28_armv7l.whl
$ /tmp/venv/bin/python rust/scripts/check_wheel.py
```

It compares every Rust function with its Python version and times both. It
also restores a small archive with hostile members into a scratch directory and
round-trips a generated image through the image module.

To measure a restore on a device, run the benchmark where the server runs. It
builds an archive and restores it with both implementations, each run in a
fresh process, and prints the time and peak memory of each:

```bash
$ python3 rust/scripts/bench_restore.py --assets 8 --asset-kb 65536 --tmp ~/bench
```

`--tmp` should point at the SD card rather than `/tmp`, which is RAM on some
boards. The scratch space needs room for the archive and two copies of the
media.

To measure the image pipeline's peak memory and time on a device, run
`rust/scripts/bench_image.py` in the `anthias-celery` container. It runs the
Rust and Pillow versions on a 50 MP JPEG and a 35 MP PNG, each in a fresh
process.

### Switching back to Python

Set `ANTHIAS_NATIVE_DISABLE` on the `anthias-server` and `anthias-celery`
containers to a comma-separated list of modules (`backup`, `image`), or to
`all`, and restart them. Those modules then run their Python implementation.

### Moving a module to Rust

1. Put the logic in a plain Rust module under `rust/anthias_native/src/` with
   its own `cargo test` tests, and add the Python bindings in `lib.rs`.
2. Keep the Python implementation, and have the Python module pick one with
   `anthias_common.native.enabled('<module>')`.
3. Run the module's existing tests against both implementations, and add the
   functions to `rust/scripts/check_wheel.py`.
4. Add type stubs under `stubs/anthias_native/`.

## The host agent (`anthias_host_agent`)

On Raspberry Pi OS and Debian installs, `anthias-host-agent.service` runs a
small static Rust binary from `rust/anthias_host_agent` on the host. It
publishes host facts the containers can't read themselves (board model, memory,
network addresses) into Redis, and runs a few commands (reboot, shutdown, a
journal snapshot) that the containers publish on Redis. Balena installs have no
host agent.

The binary replaces the Python agent in `src/anthias_host_agent/`. That stays in
the repository as the reference for what the binary must write to Redis, until
the binary has shipped in a release. The contract is described in
`rust/anthias_host_agent/README.md`, and a check runs both agents against a
Redis and compares every key they write:

```bash
$ python3 rust/scripts/check_host_agent.py path/to/anthias-host-agent
```

It needs a Redis on `127.0.0.1:6379` that it can flush, so run it in a
throwaway container. The `Rust` workflow runs it for x86_64, aarch64 and armv7,
and keeps the binaries as build artifacts.

The server image carries the binary for its board. `bin/upgrade_containers.sh`
copies it onto the host (`bin/install_host_agent.sh`) after verifying the
image's signature, so the host agent always comes from the same release as the
containers.

To compare its memory and CPU use on a device, before and after an upgrade:

```bash
$ sudo python3 rust/scripts/measure_host_agent.py --seconds 300
```

## Managing releases
### Creating a new release

Anthias uses CalVer versions, `YYYY.0M.MICRO` (for example `2026.11.1`), tagged
as `v2026.11.1`. To cut a release:

1. Bump the version in `package.json`, `pyproject.toml` (both zero-padded, e.g.
   `2026.11.1`) and `uv.lock` (strict semver, without the leading zero: `2026.6.0` for
   `2026.06.0`), and merge that to `master`.
2. Wait for the `master` Docker build to finish for every board. The release
   pipeline checks that those images exist.
3. Create the GitHub release as a draft, so the tag isn't created yet:

```bash
$ gh release create v2026.11.1 \
    --draft --generate-notes \
    --title 2026.11.1 \
    --target "$(git rev-parse origin/master)"
```

4. Publish it. Publishing creates the tag and starts the pipeline that deploys
   to the balena fleets and builds the disk images attached to the release:

```bash
$ gh release edit v2026.11.1 --draft=false --latest
```

### Delete a broken release

If something is wrong while the release is still a draft, delete the draft;
no tag has been created yet:

```bash
$ gh release delete v2026.11.1
```

## Directories and files explained

In this section, we'll explain the different directories and files that are
present in a Raspberry Pi with Anthias installed.

### `/home/${USER}/anthias/`

* All of the files and folders from the Github repo should be cloned into this directory.
* On installations created before the rename, this directory is `/home/${USER}/screenly/`: the installer migrates it to `anthias/` on upgrade and leaves a back-compat symlink at the old path for one release.

### `/home/${USER}/.anthias/`

* `default_assets.yml`: configuration file which contains the default assets that get added to the assets list if enabled
* `anthias.conf`: configuration file for web interface settings
* `anthias.db` &ndash; database file containing current assets information.
* On pre-rename installations this directory is `~/.screenly/` containing `screenly.conf` / `screenly.db`; the installer migrates them.


### `/etc/systemd/system/`

* `anthias-host-agent.service`: runs the host agent (`/usr/local/bin/anthias-host-agent`, built from `rust/anthias_host_agent/`), which publishes host facts (such as memory and board model) into Redis for the containers, and listens on Redis for commands such as rebooting or shutting down the device.

### `/etc/sudoers.d/anthias_overrides`

* `sudoers` configuration file that allows the Anthias user to execute certain `sudo` commands without being a superuser (i.e., `root`)

### `/usr/share/plymouth/themes/anthias`

* `anthias.plymouth`: Plymouth config file (sets module name, `ImageDir` and `ScriptFile` dir)
* `anthias.script` &ndash; plymouth script file that loads and scales the splash screen image during the boot process
* `splashscreen.png`: the splash screen image that is displayed during the boot process

## Debugging the Anthias WebView

```
export QT_LOGGING_DEBUG=1
export QT_LOGGING_RULES="*.debug=true"
export QT_QPA_EGLFS_DEBUG=1
```

The Anthias WebView is a custom-built web browser based on the [Qt](https://www.qt.io/) toolkit framework.
The browser is assembled with a Dockerfile (`src/anthias_webview/Dockerfile`); the Qt 5 build for the 32-bit boards is driven by `src/anthias_webview/build_qt5.sh`.

For further info on these files and more, browse the [`anthias_webview` source directory on GitHub](https://github.com/Screenly/Anthias/tree/master/src/anthias_webview).

## Related documentation

- [QA checklist](/docs/qa/): the manual testing guide referenced above.
- [Installation options](/docs/install/): set up a device to test your changes on.
- [API reference](/api/): the REST API you'll build against.
- [All documentation](/docs/): the full Anthias documentation index.
