"""Local HTTP API + static file server for the desktop UI.

The server only listens on the loopback interface, so nothing is exposed to the
network except the RTSP outputs themselves.
"""

from __future__ import annotations

import json
import platform
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from .paths import VERSION, app_dir, ensure_runtime, runtime_dir, static_dir
from .pipeline import ConfigError, Pipeline, PipelineError, default_config

MAX_BODY = 512 * 1024


def _report_exception() -> None:
    """Print a traceback only when a console/stream exists (windowed builds have none)."""
    try:
        traceback.print_exc()
    except Exception:
        pass


_STATIC_TYPES = {
    "/": "text/html; charset=utf-8",
    "/index.html": "text/html; charset=utf-8",
    "/style.css": "text/css; charset=utf-8",
    "/app.js": "application/javascript; charset=utf-8",
}


class AppContext:
    """Shared state between HTTP handlers: pipeline, saved configuration."""

    def __init__(self) -> None:
        self.extracted = ensure_runtime()
        self.pipeline = Pipeline()
        if self.extracted:
            self.pipeline.log.add(
                "app", "فایل‌های اجرایی از بسته فشرده باز شدند: " + ", ".join(self.extracted)
            )
        self.static = static_dir()
        self.config_path = app_dir() / "config.json"
        self.snapshot_path = runtime_dir() / "snapshot.jpg"
        self._config_lock = threading.Lock()

    # -- persisted UI configuration --------------------------------------- #

    def load_config(self) -> dict:
        cfg = default_config()
        try:
            raw = json.loads(self.config_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return cfg
        if not isinstance(raw, dict):
            return cfg
        for section in ("input", "source", "server"):
            if isinstance(raw.get(section), dict):
                cfg[section].update({k: v for k, v in raw[section].items() if k in cfg[section]})
        for key in ("encoder", "encoderPreset", "scaleQuality", "audio", "autoRestart"):
            if key in raw:
                cfg[key] = raw[key]
        if isinstance(raw.get("outputs"), list):
            cfg["outputs"] = [o for o in raw["outputs"] if isinstance(o, dict)][:16]
        return cfg

    def save_config(self, cfg: dict) -> None:
        if not isinstance(cfg, dict):
            return
        with self._config_lock:
            tmp = self.config_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.config_path)

    # -- misc -------------------------------------------------------------- #

    def binaries_status(self) -> dict:
        missing = self.pipeline.bins.missing()
        return {
            "ok": not missing,
            "missing": missing,
            "ffmpeg": self.pipeline.bins.ffmpeg,
            "mediamtx": self.pipeline.bins.mediamtx,
        }


def _safe_child(folder: Path, name: str) -> Path | None:
    candidate = (folder / name).resolve()
    try:
        candidate.relative_to(folder.resolve())
    except ValueError:
        return None
    return candidate if candidate.is_file() else None


def make_handler(ctx: AppContext):
    class Handler(BaseHTTPRequestHandler):
        server_version = f"RTSPSplit/{VERSION}"
        protocol_version = "HTTP/1.1"
        timeout = 30  # a stalled client must not hold a worker thread forever

        # -- plumbing ---------------------------------------------------- #

        def log_message(self, *args) -> None:  # keep the console quiet
            return

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            if self.command != "HEAD":
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        def _json(self, payload: dict, code: int = 200) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send(code, body, "application/json; charset=utf-8")

        def _error(self, message: str, code: int = 400, extra: dict | None = None) -> None:
            payload = {"ok": False, "error": message}
            if extra:
                payload.update(extra)
            self._json(payload, code)

        def _origin_ok(self) -> bool:
            origin = self.headers.get("Origin")
            if not origin:
                return True
            host = self.headers.get("Host") or ""
            return origin.endswith(host) or "127.0.0.1" in origin or "localhost" in origin

        def _body(self) -> dict:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return {}
            if length <= 0:
                return {}
            if length > MAX_BODY:
                raise ConfigError("حجم درخواست بیش از حد مجاز است.")
            raw = self.rfile.read(length)
            try:
                data = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                raise ConfigError("بدنه درخواست معتبر نیست.")
            return data if isinstance(data, dict) else {}

        # -- routes ------------------------------------------------------ #

        def do_HEAD(self) -> None:
            self.do_GET()

        def do_GET(self) -> None:
            try:
                parsed = urlparse(self.path)
                path = unquote(parsed.path)
                query = parse_qs(parsed.query)

                if path in _STATIC_TYPES:
                    name = "index.html" if path == "/" else path.lstrip("/")
                    file_path = _safe_child(ctx.static, name)
                    if not file_path:
                        return self._error("فایل رابط کاربری پیدا نشد.", 404)
                    return self._send(200, file_path.read_bytes(), _STATIC_TYPES[path])

                if path == "/api/state":
                    runtime = ctx.pipeline.status()
                    return self._json({
                        "ok": True,
                        "config": ctx.load_config(),
                        "runtime": runtime,
                        "binaries": ctx.binaries_status(),
                        "localIp": runtime["host"],
                        "version": VERSION,
                        "platform": platform.system(),
                        "appDir": str(app_dir()),
                    })

                if path == "/api/status":
                    return self._json({"ok": True, "runtime": ctx.pipeline.status()})

                if path == "/api/log":
                    try:
                        since = int((query.get("since") or ["0"])[0] or 0)
                    except ValueError:
                        since = 0
                    return self._json({"ok": True, **ctx.pipeline.log.since(since)})

                if path == "/api/snapshot.jpg":
                    if not ctx.snapshot_path.is_file():
                        return self._error("تصویری ذخیره نشده است.", 404)
                    return self._send(200, ctx.snapshot_path.read_bytes(), "image/jpeg")

                if path == "/favicon.ico":
                    return self._send(204, b"", "image/x-icon")

                return self._error("مسیر یافت نشد.", 404)
            except (BrokenPipeError, ConnectionResetError):
                return
            except Exception:
                _report_exception()
                return self._error("خطای داخلی سرور.", 500)

        def do_POST(self) -> None:
            try:
                if not self._origin_ok():
                    return self._error("درخواست از مبدأ نامعتبر رد شد.", 403)
                path = urlparse(self.path).path
                body = self._body()

                if path == "/api/probe":
                    source = body.get("input") or {}
                    info = ctx.pipeline.probe(source)
                    return self._json({"ok": True, "stream": info})

                if path == "/api/snapshot":
                    source = body.get("input") or {}
                    info = ctx.pipeline.snapshot(source)
                    return self._json({
                        "ok": True,
                        "url": f"/api/snapshot.jpg?v={int(info['bytes'])}-{int(time.time())}",
                    })

                if path == "/api/start":
                    cfg = body.get("config")
                    if not isinstance(cfg, dict):
                        raise ConfigError("تنظیمات ارسال نشد.")
                    runtime = ctx.pipeline.start(cfg)
                    try:
                        ctx.save_config(cfg)
                    except OSError:
                        pass
                    return self._json({"ok": True, "runtime": runtime})

                if path == "/api/stop":
                    return self._json({"ok": True, "runtime": ctx.pipeline.stop()})

                if path == "/api/config":
                    cfg = body.get("config")
                    if not isinstance(cfg, dict):
                        raise ConfigError("تنظیمات ارسال نشد.")
                    ctx.save_config(cfg)
                    return self._json({"ok": True})

                return self._error("مسیر یافت نشد.", 404)
            except ConfigError as exc:
                return self._error(str(exc), 400)
            except PipelineError as exc:
                return self._error(str(exc), 409, {"log": ctx.pipeline.log.tail(30)})
            except (BrokenPipeError, ConnectionResetError):
                return
            except Exception:
                _report_exception()
                return self._error("خطای داخلی سرور.", 500)

    return Handler


def create_server(ctx: AppContext, host: str, port: int) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), make_handler(ctx))
    server.daemon_threads = True
    return server
