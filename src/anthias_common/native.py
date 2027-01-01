"""Switch between the Rust and the Python version of a module.

Some modules have a Rust implementation in the ``anthias_native``
extension (``rust/anthias_native``). The Python module stays the public
interface and calls into Rust; the Python implementation stays next to
it, runs the same tests, and is what a device falls back to when the
Rust version is switched off.

``ANTHIAS_NATIVE_DISABLE`` is a comma-separated list of module names
(``backup``, ``image``) to run in Python, or ``all``. It is read when a module is
imported, so changing it needs a restart of the container.
"""

import os

DISABLE_ENV = 'ANTHIAS_NATIVE_DISABLE'


def enabled(module: str) -> bool:
    """True unless ``ANTHIAS_NATIVE_DISABLE`` switches ``module`` off."""
    raw = os.environ.get(DISABLE_ENV, '')
    disabled = {part.strip().lower() for part in raw.split(',')}
    return not ({'all', module} & disabled)
