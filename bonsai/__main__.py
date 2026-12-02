"""
Run the app:   python -m bonsai [--config bonsai.toml] [--port 7860] [--host 0.0.0.0]
"""
from __future__ import annotations

import argparse
import logging
import logging.handlers
import socket
import sys

from . import __version__
from .config import load_settings


def setup_logging(settings) -> None:
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(settings.log_level.upper())
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(fmt)
    root.addHandler(console)
    try:
        settings.log_folder.mkdir(parents=True, exist_ok=True)
        fh = logging.handlers.RotatingFileHandler(settings.log_folder / "bonsai.log",
                                                  maxBytes=5_000_000, backupCount=5, encoding="utf-8")
        fh.setFormatter(fmt)
        root.addHandler(fh)
    except OSError as exc:
        root.warning("File logging disabled: %s", exc)
    for noisy in ("httpx", "matplotlib", "PIL", "uvicorn.access"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def lan_addresses() -> list[str]:
    addrs = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            addrs.add(info[4][0])
    except OSError:
        pass
    try:  # the address used for the default route (no packets are sent)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            addrs.add(s.getsockname()[0])
    except OSError:
        pass
    return sorted(a for a in addrs if not a.startswith("127."))


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="bonsai", description="Bonsai live ship data visualisation")
    ap.add_argument("--config", help="path to bonsai.toml (default: ./bonsai.toml or $BONSAI_CONFIG)")
    ap.add_argument("--host", help="bind address (default from config: 0.0.0.0)")
    ap.add_argument("--port", type=int, help="port (default from config: 7860)")
    ap.add_argument("--version", action="version", version=f"bonsai {__version__}")
    args = ap.parse_args(argv)

    overrides = {k: v for k, v in (("host", args.host), ("port", args.port)) if v is not None}
    settings = load_settings(args.config, **overrides)
    setup_logging(settings)
    log = logging.getLogger("bonsai")
    log.info("Bonsai %s starting (config: %s)", __version__, settings.config_file or "defaults")
    log.info("Nav source: %s", settings.nav_source)

    import uvicorn

    from .server import create_app
    app, svc = create_app(settings)

    log.info("Open on this computer:   http://localhost:%d/", settings.port)
    if settings.host in ("0.0.0.0", "::"):
        for ip in lan_addresses():
            log.info("Open from the ship LAN:  http://%s:%d/", ip, settings.port)
    try:
        uvicorn.run(app, host=settings.host, port=settings.port, log_level="warning",
                    timeout_graceful_shutdown=3)
    finally:
        svc.store.stop()
        log.info("Bonsai stopped")


if __name__ == "__main__":
    main()
