"""python -m edi_gateway [--once]

Environment: FTZ_APP_URL, FTZ_GATEWAY_TOKEN (same value as the app's), FTZ_GATEWAY_ID, FTZ_GATEWAY_CREDENTIALS (JSON), FTZ_GATEWAY_TRANSPORT
(loopback), FTZ_GATEWAY_JOURNAL (file), FTZ_GATEWAY_POLL (seconds), FTZ_GATEWAY_MAX_ATTEMPTS, FTZ_GATEWAY_PAUSED=1 to stop sending."""
import os
import signal
import sys
import threading

from .client import AppClient, AppError
from .credentials import Credentials
from .runner import Gateway, Journal
from .transports import ConfigError, make_transport


def main(argv=None):
    argv = argv if argv is not None else sys.argv[1:]
    token, url = os.environ.get("FTZ_GATEWAY_TOKEN", ""), os.environ.get("FTZ_APP_URL", "")
    if not token or not url:
        sys.exit("Set FTZ_APP_URL and FTZ_GATEWAY_TOKEN.")
    name = os.environ.get("FTZ_GATEWAY_TRANSPORT", "loopback")
    try:
        transport = make_transport(name)
    except ConfigError as e:
        sys.exit(str(e))
    if name == "loopback":
        sys.stderr.write("*** SIMULATOR: batches go to an offline test stand-in. Nothing is sent to CBP. CERT jobs only. ***\n")
    gw = Gateway(AppClient(url, token, os.environ.get("FTZ_GATEWAY_ID", "gateway-1")), transport, Credentials.from_env(),
                 Journal(os.environ.get("FTZ_GATEWAY_JOURNAL")), max_attempts=int(os.environ.get("FTZ_GATEWAY_MAX_ATTEMPTS", "6")))
    if "--once" in argv:
        try:
            print(gw.run_once())
        except AppError as e:
            sys.exit(f"The app refused or could not be reached: {e}")
        return
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    gw.serve(stop, int(os.environ.get("FTZ_GATEWAY_POLL", "15")))


if __name__ == "__main__":
    main()
