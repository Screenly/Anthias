import logging
import sys

from anthias_viewer import WebviewNoDisplayError, main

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
    except Exception:
        logger.exception('Viewer crashed.')
        raise
