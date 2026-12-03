"""Desktop launcher: starts the local server and opens the application window."""

from __future__ import annotations

import argparse
import signal
import socket
import sys
import threading
import time
import traceback
import webbrowser

from .paths import APP_NAME, VERSION, runtime_dir
from .server import AppContext, create_server

DEFAULT_PORT = 8760
LOG_MAX_BYTES = 1_000_000


def _log_file():
    return runtime_dir() / "app.log"


def write_log(text: str) -> None:
    """Append to runtime/app.log (rotated at 1 MB). Never raises."""
    try:
        path = _log_file()
        if path.is_file() and path.stat().st_size > LOG_MAX_BYTES:
            rotated = path.with_name("app.log.1")
            try:
                if rotated.exists():
                    rotated.unlink()
                path.replace(rotated)
            except OSError:
                pass
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        lines = str(text).rstrip().splitlines() or [""]
        with path.open("a", encoding="utf-8") as handle:
            for line in lines:
                handle.write(f"{stamp} {line}\n")
    except Exception:  # pragma: no cover - logging must never break the app
        pass


def say(message: str) -> None:
    """Log to file and print only when a console exists (windowed build has none)."""
    write_log(message)
    stream = sys.stdout
    if stream is None:
        return
    try:
        print(message, flush=True)
    except Exception:  # pragma: no cover
        pass


def install_error_logging() -> None:
    def excepthook(exc_type, exc, tb) -> None:
        write_log("".join(traceback.format_exception(exc_type, exc, tb)))
        say(f"Unhandled error: {exc_type.__name__}: {exc}")

    def thread_hook(args) -> None:
        if args.exc_type is SystemExit:
            return
        write_log("".join(traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback)))
        say(f"Unhandled thread error: {args.exc_type.__name__}: {args.exc_value}")

    sys.excepthook = excepthook
    threading.excepthook = thread_hook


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
    install_error_logging()

    parser = argparse.ArgumentParser(
        prog="rtsp-split",
        description="Offline RTSP splitter: one camera input, several RTSP outputs.",
    )
    parser.add_argument("--port", type=int, default=0, help="UI port (default: first free 8760+)")
    parser.add_argument("--host", default="127.0.0.1", help="UI bind address")
    parser.add_argument("--no-window", action="store_true", help="serve only, do not open a window")
    parser.add_argument("--browser", action="store_true", help="open the UI in the default browser")
    args = parser.parse_args(argv)

    try:
        ctx = AppContext()
    except Exception as exc:
        say(f"Cannot initialise the application: {exc}")
        return 1

    port = args.port or _pick_port(DEFAULT_PORT)
    try:
        server = create_server(ctx, args.host, port)
    except OSError as exc:
        say(f"Cannot start UI server on {args.host}:{port}: {exc}")
        return 1

    threading.Thread(target=server.serve_forever, name="ui-server", daemon=True).start()
    url = f"http://127.0.0.1:{port}/"

    if ctx.extracted:
        say("Unpacked bundled runtime: " + ", ".join(ctx.extracted))
    missing = ctx.binaries_status()["missing"]
    if missing:
        say("WARNING: missing binaries: " + ", ".join(missing))
    say(f"{APP_NAME} {VERSION} — UI: {url} (log: {_log_file()})")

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
                except Exception as exc:
                    say(f"Native window unavailable ({exc}); falling back to the browser.")
                    opened = False
            if not opened:
                try:
                    webbrowser.open(url)
                except Exception as exc:  # pragma: no cover
                    say(f"Cannot open a browser: {exc}")
                _block_forever()
    finally:
        ctx.pipeline.shutdown()
        server.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
