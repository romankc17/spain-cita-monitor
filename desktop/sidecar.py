"""Entry point for the bundled desktop sidecar (dashboard and monitor)."""

import sys
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent
if str(PROJECT) not in sys.path:
    sys.path.insert(0, str(PROJECT))


def main():
    arguments = sys.argv[1:]
    monitor = '--monitor' in arguments
    arguments = [argument for argument in arguments if argument != '--monitor']
    from monitor_paths import prepare_data_root

    prepare_data_root()
    sys.argv = [sys.argv[0], *arguments]
    if monitor:
        import proxy_monitor

        proxy_monitor.main()
    else:
        import setup_monitor

        setup_monitor.main()


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, KeyError, TypeError) as error:
        # Connection strings and proxy credentials can appear in parsing exceptions.
        raise SystemExit(f'Setup failed ({type(error).__name__}). Check the private files, network and browser.') from None
