import logging
import sys

from anthias_viewer import WebviewNoDisplayError, main
from anthias_viewer.dbus_errors import SessionBusClosedError

logger = logging.getLogger(__name__)

if __name__ == '__main__':
    try:
        main()
    except WebviewNoDisplayError as exc:
        # An unplugged or switched-off screen, not a crash: no error
        # report. Exit non-zero so `restart: always` brings the container
        # back, and start_viewer.sh then waits for a display.
        logger.warning('%s', exc)
        sys.exit(1)
    except SessionBusClosedError as exc:
        # The planned way out of a closed session bus: the container
        # restart brings up a fresh dbus-run-session and webview within
        # seconds. Recovery working, so a WARNING, not a crash report
        # (Sentry ANTHIAS-1V).
        logger.warning('%s', exc)
        sys.exit(1)
    except Exception:
        logger.exception('Viewer crashed.')
        raise
