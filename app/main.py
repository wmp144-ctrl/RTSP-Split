"""Desktop launcher: starts the local server and opens the application window."""

from __future__ import annotations

import argparse
import signal
import socket
import sys
import threading
import time
import webbrowser

from .paths import APP_NAME, VERSION
from .server import AppContext, create_server

DEFAULT_PORT = 8760


def _pick_port(preferred: int) -> int:
    for port in range(preferred, preferred + 40):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _block_forever() -> None:
    stop = threading.Event()

    def _handle(*_args) -> None:
        stop.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _handle)
        except (ValueError, OSError):
            pass
    while not stop.is_set():
        stop.wait(0.5)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="rtsp-split",
        description="Offline RTSP splitter: one camera input, several RTSP outputs.",
    )
    parser.add_argument("--port", type=int, default=0, help="UI port (default: first free 8760+)")
    parser.add_argument("--host", default="127.0.0.1", help="UI bind address")
    parser.add_argument("--no-window", action="store_true", help="serve only, do not open a window")
    parser.add_argument("--browser", action="store_true", help="open the UI in the default browser")
    args = parser.parse_args(argv)

    ctx = AppContext()
    port = args.port or _pick_port(DEFAULT_PORT)
    try:
        server = create_server(ctx, args.host, port)
    except OSError as exc:
        print(f"Cannot start UI server on {args.host}:{port}: {exc}", file=sys.stderr)
        return 1

    threading.Thread(target=server.serve_forever, name="ui-server", daemon=True).start()
    url = f"http://127.0.0.1:{port}/"
    if ctx.extracted:
        print("Unpacked bundled runtime: " + ", ".join(ctx.extracted), flush=True)
    missing = ctx.binaries_status()["missing"]
    if missing:
        print("WARNING: missing binaries: " + ", ".join(missing), file=sys.stderr)
    print(f"{APP_NAME} {VERSION} — UI: {url}  (Ctrl+C to quit)", flush=True)

    try:
        if args.no_window:
            _block_forever()
        else:
            opened = False
            if not args.browser:
                try:
                    import webview  # type: ignore

                    webview.create_window(
                        f"{APP_NAME} — تقسیم استریم دوربین",
                        url,
                        width=1340,
                        height=920,
                        min_size=(1040, 680),
                    )
                    webview.start()
                    opened = True
                except Exception:
                    opened = False
            if not opened:
                webbrowser.open(url)
                _block_forever()
    finally:
        ctx.pipeline.shutdown()
        server.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
