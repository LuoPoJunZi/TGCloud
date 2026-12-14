"""Module entry point for the host uninstall command."""
from __future__ import annotations

import signal

if __name__ == "__main__":
    from tgcloud.deployment.lifecycle.uninstall import main

    def interrupted(_signum, _frame):
        raise KeyboardInterrupt

    for signal_name in ("SIGTERM", "SIGHUP"):
        if hasattr(signal, signal_name):
            signal.signal(getattr(signal, signal_name), interrupted)
    raise SystemExit(main())
