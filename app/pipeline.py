"""RTSP splitting pipeline.

One FFmpeg process reads the camera stream once, crops every configured region,
scales it and publishes the result to the bundled MediaMTX RTSP server. MediaMTX
then serves every output path to any RTSP client (VLC, NVR, monitoring app, ...).

Everything runs locally: no cloud service, no account, no internet connection.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time
import urllib.request
from collections import deque
from pathlib import Path
from urllib.parse import quote

from .paths import IS_WINDOWS, app_dir, bin_dir, runtime_dir

MAX_OUTPUTS = 16
NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_URL_CRED_RE = re.compile(r"://[^/@]*:[^/@]*@")
_CREATE_NO_WINDOW = 0x08000000 if IS_WINDOWS else 0

# name -> (ffmpeg encoder arguments, pixel format)
ENCODERS = {
    "libx264": (
        ["-c:v", "libx264", "-preset", "veryfast", "-tune", "zerolatency", "-profile:v", "high"],
        "yuv420p",
    ),
    "h264_nvenc": (
        ["-c:v", "h264_nvenc", "-preset", "p4", "-tune", "ll", "-rc", "cbr"],
        "yuv420p",
    ),
    "h264_qsv": (
        ["-c:v", "h264_qsv", "-preset", "veryfast"],
        "nv12",
    ),
    "h264_amf": (
        ["-c:v", "h264_amf", "-usage", "lowlatency", "-quality", "speed", "-rc", "cbr"],
        "yuv420p",
    ),
}


class ConfigError(ValueError):
    """Invalid user configuration (shown to the user as-is)."""


class PipelineError(RuntimeError):
    """Runtime failure while starting / restarting the pipeline."""


# --------------------------------------------------------------------------- #
# configuration helpers
# --------------------------------------------------------------------------- #

def default_config() -> dict:
    return {
        "input": {"url": "", "username": "", "password": "", "transport": "tcp"},
        "source": {"width": 0, "height": 0, "fps": 25},
        "server": {"port": 8554},
        "encoder": "libx264",
        "audio": False,
        "autoRestart": True,
        "outputs": [],
    }


def to_int(value, default: int = 0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def even(value: int) -> int:
    return int(value) - (int(value) % 2)


def normalize_config(raw: dict) -> dict:
    """Validate a raw UI configuration and return the dict used to build commands.

    Raises ConfigError with a user-facing (Persian) message when something is off.
    Regions are clamped into the source frame and kept even, because H.264 4:2:0
    requires even width/height (and even crop offsets keep chroma aligned).
    """
    if not isinstance(raw, dict):
        raise ConfigError("تنظیمات نامعتبر است.")

    inp = raw.get("input") or {}
    url = str(inp.get("url") or "").strip()
    if not url:
        raise ConfigError("آدرس جریان ورودی (RTSP) را وارد کنید.")
    if "://" not in url:
        raise ConfigError("آدرس ورودی باید کامل باشد، مثلاً rtsp://192.168.1.64:554/stream1")
    transport = "udp" if str(inp.get("transport") or "tcp").lower() == "udp" else "tcp"

    src = raw.get("source") or {}
    sw, sh = even(to_int(src.get("width"))), even(to_int(src.get("height")))
    if sw < 32 or sh < 32:
        raise ConfigError("رزولوشن منبع مشخص نیست؛ ابتدا «اتصال و دریافت رزولوشن» را بزنید.")
    fps_hint = float(src.get("fps") or 0) or 25.0

    srv = raw.get("server") or {}
    port = to_int(srv.get("port"), 8554)
    if not 1 <= port <= 65535:
        raise ConfigError("پورت RTSP خروجی باید بین ۱ تا ۶۵۵۳۵ باشد.")

    encoder = str(raw.get("encoder") or "libx264")
    if encoder not in ENCODERS:
        raise ConfigError("انکودر انتخاب‌شده در این نسخه پشتیبانی نمی‌شود.")

    items = raw.get("outputs") or []
    if not isinstance(items, list) or not items:
        raise ConfigError("حداقل یک خروجی تعریف کنید (از دکمه‌های تقسیم استفاده کنید).")

    outputs: list[dict] = []
    names: set[str] = set()
    for index, item in enumerate(items, start=1):
        if not isinstance(item, dict) or item.get("enabled") is False:
            continue
        name = str(item.get("name") or f"out{index}").strip()
        if not NAME_RE.match(name):
            raise ConfigError(
                f"نام خروجی «{name}» نامعتبر است؛ فقط حروف/اعداد انگلیسی، خط تیره و زیرخط (حداکثر ۳۲ کاراکتر)."
            )
        if name in names:
            raise ConfigError(f"نام خروجی «{name}» تکراری است.")
        names.add(name)

        w = max(16, min(even(to_int(item.get("w")) or sw), sw))
        h = max(16, min(even(to_int(item.get("h")) or sh), sh))
        x = even(min(max(to_int(item.get("x")), 0), sw - w))
        y = even(min(max(to_int(item.get("y")), 0), sh - h))
        w = max(16, min(w, sw - x))
        h = max(16, min(h, sh - y))

        ow = max(16, min(even(to_int(item.get("width")) or w), 4096))
        oh = max(16, min(even(to_int(item.get("height")) or h), 4096))

        bitrate = min(max(to_int(item.get("bitrate"), 2500), 100), 50000)
        out_fps = min(max(to_int(item.get("fps"), 0), 0), 60)

        outputs.append(
            {
                "name": name,
                "x": x,
                "y": y,
                "w": w,
                "h": h,
                "width": ow,
                "height": oh,
                "bitrate": bitrate,
                "fps": out_fps,
            }
        )

    if not outputs:
        raise ConfigError("هیچ خروجی فعالی وجود ندارد؛ حداقل یک خروجی را فعال کنید.")
    if len(outputs) > MAX_OUTPUTS:
        raise ConfigError(f"حداکثر {MAX_OUTPUTS} خروجی هم‌زمان پشتیبانی می‌شود.")

    return {
        "input": {
            "url": url,
            "transport": transport,
            "username": str(inp.get("username") or ""),
            "password": str(inp.get("password") or ""),
        },
        "source": {"width": sw, "height": sh, "fps": fps_hint},
        "server": {"port": port},
        "encoder": encoder,
        "audio": bool(raw.get("audio")),
        "autoRestart": raw.get("autoRestart", True) is not False,
        "outputs": outputs,
    }


def with_credentials(source: dict) -> str:
    """Inject optional username/password into a URL that has no userinfo."""
    url = str(source.get("url") or "").strip()
    user = str(source.get("username") or "")
    password = str(source.get("password") or "")
    if not user:
        return url
    scheme, sep, rest = url.partition("://")
    if not sep:
        return url
    authority, slash, tail = rest.partition("/")
    if "@" in authority:
        return url
    netloc = f"{quote(user, safe='')}:{quote(password, safe='')}@{authority}"
    return f"{scheme}://{netloc}" + (f"/{tail}" if slash else "")


def mask_url(url: str) -> str:
    return _URL_CRED_RE.sub("://***@", url)


# --------------------------------------------------------------------------- #
# small utilities
# --------------------------------------------------------------------------- #

def port_is_free(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((host, port))
            return True
        except OSError:
            return False


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def local_ip() -> str:
    """Best-effort LAN address of this machine (no packet is actually sent)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("10.255.255.255", 1))
        return sock.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        sock.close()


def run_command(cmd: list[str], timeout: float) -> tuple[int, str, str]:
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        creationflags=_CREATE_NO_WINDOW,
    )
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, err = proc.communicate()
        raise PipelineError("پاسخی از دوربین دریافت نشد (زمان انتظار به پایان رسید).")
    return proc.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")


def parse_rate(value: str | None) -> float:
    if not value or value in ("0/0", "N/A"):
        return 0.0
    try:
        if "/" in value:
            num, den = value.split("/", 1)
            return float(num) / float(den) if float(den) else 0.0
        return float(value)
    except (TypeError, ValueError, ZeroDivisionError):
        return 0.0


def friendly_error(text: str) -> str:
    """Translate frequent FFmpeg/ffprobe failures into an actionable message."""
    low = text.lower()
    if "401" in text or "unauthorized" in low:
        return "دوربین دسترسی را رد کرد؛ نام کاربری/رمز عبور را بررسی کنید."
    if "404" in text or "not found" in low:
        return "آدرس استریم روی دوربین پیدا نشد (مسیر یا پورت را بررسی کنید)."
    if "connection refused" in low:
        return "اتصال برقرار نشد؛ دوربین خاموش است یا آدرس/پورت اشتباه است."
    if "timed out" in low or "timeout" in low:
        return "اتصال به دوربین برقرار نشد (timeout)."
    if "invalid data" in low or "could not find codec" in low:
        return "جریان دریافتی قابل خواندن نیست (احتمالاً HTTPS/ONVIF است؛ آدرس RTSP را بررسی کنید)."
    if "no such file" in low:
        return "فایل/برنامه لازم پیدا نشد."
    return "خطا در ارتباط با دوربین."


# --------------------------------------------------------------------------- #
# binaries / log buffer
# --------------------------------------------------------------------------- #

class Binaries:
    def __init__(self) -> None:
        folder = bin_dir()
        ext = ".exe" if IS_WINDOWS else ""
        self.ffmpeg = self._resolve(folder / f"ffmpeg{ext}", "ffmpeg")
        self.ffprobe = self._resolve(folder / f"ffprobe{ext}", "ffprobe")
        self.mediamtx = self._resolve(folder / f"mediamtx{ext}", "mediamtx")

    @staticmethod
    def _resolve(bundled: Path, name: str) -> str:
        if bundled.is_file():
            return str(bundled)
        found = shutil.which(name)
        return found or ""

    def missing(self) -> list[str]:
        return [name for name, path in
                (("ffmpeg", self.ffmpeg), ("ffprobe", self.ffprobe), ("mediamtx", self.mediamtx))
                if not path]


class LogBuffer:
    """Thread-safe ring buffer of (seq, time, source, text) log lines."""

    def __init__(self, size: int = 1200) -> None:
        self._items: deque[dict] = deque(maxlen=size)
        self._lock = threading.Lock()
        self._seq = 0

    def add(self, source: str, text: str) -> None:
        rows = [line for line in str(text).replace("\r", "\n").split("\n") if line.strip()]
        if not rows:
            return
        with self._lock:
            stamp = time.time()
            for line in rows:
                self._seq += 1
                self._items.append({"seq": self._seq, "t": stamp, "src": source, "text": line[:500]})

    def clear(self) -> int:
        with self._lock:
            self._items.clear()
            return self._seq

    def since(self, seq: int = 0, limit: int = 400) -> dict:
        with self._lock:
            items = [i for i in self._items if i["seq"] > seq][-limit:]
            return {"seq": self._seq, "lines": items}

    def tail(self, count: int = 60) -> list[str]:
        with self._lock:
            return [f"[{i['src']}] {i['text']}" for i in list(self._items)[-count:]]


# --------------------------------------------------------------------------- #
# pipeline
# --------------------------------------------------------------------------- #

class Pipeline:
    def __init__(self) -> None:
        self.log = LogBuffer()
        self.bins = Binaries()
        self._lock = threading.RLock()
        self._stop_evt = threading.Event()
        self._running = False
        self.cfg: dict | None = None
        self.started_at: float = 0.0
        self._port = 8554
        self._api_port = 0
        self._proc_ff: subprocess.Popen | None = None
        self._proc_mtx: subprocess.Popen | None = None
        self._watchdog: threading.Thread | None = None
        self._mediamtx_cfg = runtime_dir() / "mediamtx.yml"
        self._restarts = 0

    # -- public API ------------------------------------------------------- #

    def probe(self, source: dict) -> dict:
        if not self.bins.ffprobe:
            raise PipelineError("ffprobe پیدا نشد؛ پوشه bin را کامل کپی کنید.")
        url = with_credentials(source)
        cmd = [self.bins.ffprobe, "-hide_banner", "-v", "error",
               "-print_format", "json", "-show_streams", "-select_streams", "v:0"]
        if url.lower().startswith("rtsp://"):
            cmd += ["-rtsp_transport", "udp" if source.get("transport") == "udp" else "tcp"]
        cmd += ["-i", url]
        rc, out, err = run_command(cmd, timeout=20)
        if rc != 0:
            detail = (err or out).strip().splitlines()
            tail = detail[-1] if detail else "unknown error"
            raise PipelineError(f"{friendly_error(tail + ' ' + (err or ''))} ({mask_url(tail)})")
        try:
            data = json.loads(out)
            stream = (data.get("streams") or [])[0]
            width = int(stream.get("width") or 0)
            height = int(stream.get("height") or 0)
        except (ValueError, IndexError, KeyError, TypeError) as exc:
            raise PipelineError(f"پاسخ ffprobe قابل خواندن نبود: {exc}") from exc
        if width < 32 or height < 32:
            raise PipelineError("رزولوشن جریان دریافتی نامعتبر است.")
        fps = parse_rate(stream.get("avg_frame_rate")) or parse_rate(stream.get("r_frame_rate"))
        return {
            "width": even(width),
            "height": even(height),
            "fps": round(fps, 2) if fps else 0,
            "codec": str(stream.get("codec_name") or ""),
        }

    def snapshot(self, source: dict) -> dict:
        if not self.bins.ffmpeg:
            raise PipelineError("ffmpeg پیدا نشد؛ پوشه bin را کامل کپی کنید.")
        url = with_credentials(source)
        target = runtime_dir() / "snapshot.jpg"
        if target.exists():
            try:
                target.unlink()
            except OSError:
                pass
        cmd = [self.bins.ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-y"]
        if url.lower().startswith("rtsp://"):
            cmd += ["-rtsp_transport", "udp" if source.get("transport") == "udp" else "tcp"]
        cmd += ["-i", url, "-frames:v", "1", "-vf", "scale='min(1280,iw)':-2",
                "-q:v", "4", "-update", "1", str(target)]
        rc, out, err = run_command(cmd, timeout=20)
        if rc != 0 or not target.is_file() or target.stat().st_size == 0:
            detail = (err or out).strip().splitlines()
            tail = detail[-1] if detail else "unknown error"
            raise PipelineError(f"گرفتن تصویر ناموفق بود: {friendly_error(tail + ' ' + (err or ''))}")
        return {"path": str(target), "bytes": target.stat().st_size}

    def start(self, raw_cfg: dict) -> dict:
        with self._lock:
            if self._running:
                raise PipelineError("پخش از قبل در حال اجراست.")
            missing = self.bins.missing()
            if missing:
                raise PipelineError(
                    "این فایل‌ها در پوشه bin پیدا نشدند: " + ", ".join(missing) +
                    " — پوشه bin را در کنار برنامه قرار دهید."
                )
            cfg = normalize_config(raw_cfg)
            self._port = cfg["server"]["port"]
            if not port_is_free("0.0.0.0", self._port):
                raise PipelineError(
                    f"پورت {self._port} آزاد نیست؛ یا برنامه دیگری از آن استفاده می‌کند یا پخش قبلی هنوز بسته نشده است."
                )

            self.log.clear()
            self._stop_evt.clear()
            self._restarts = 0
            self.cfg = cfg
            self._api_port = free_port()

            self._write_mediamtx_config()
            self._spawn_mediamtx()
            try:
                self._wait_for_port(self._port, timeout=10)
            except PipelineError:
                self._kill(self._proc_mtx)
                self._proc_mtx = None
                self.cfg = None
                raise

            try:
                self._proc_ff = self._spawn_ffmpeg(cfg)
            except Exception:
                self._kill(self._proc_mtx)
                self._proc_mtx = None
                self.cfg = None
                raise

            time.sleep(1.2)
            if self._proc_ff.poll() is not None:
                code = self._proc_ff.returncode
                ff_lines = [line for line in self.log.tail(150) if line.startswith("[ffmpeg]")]
                detail = (ff_lines[-1].split("] ", 1)[-1] if ff_lines else "").strip()
                self.stop()
                message = f"پخش آغاز نشد: {friendly_error(detail)}"
                if detail:
                    message += f" ({detail[:160]})"
                self.log.add("app", f"FFmpeg با کد {code} خارج شد.")
                raise PipelineError(message)

            self._running = True
            self.started_at = time.time()
            self._watchdog = threading.Thread(target=self._watch, name="watchdog", daemon=True)
            self._watchdog.start()
            self.log.add("app", f"پخش آغاز شد — {len(cfg['outputs'])} خروجی روی پورت {self._port}")
            return self.status()

    def stop(self) -> dict:
        with self._lock:
            was_running = self._running
            self._running = False
            self._stop_evt.set()
            ff, mtx = self._proc_ff, self._proc_mtx
            self._proc_ff = self._proc_mtx = None
            watchdog = self._watchdog
            self._watchdog = None
        self._kill(ff)
        self._kill(mtx)
        if watchdog and watchdog.is_alive() and watchdog is not threading.current_thread():
            watchdog.join(timeout=5)
        if was_running:
            self.log.add("app", "پخش متوقف شد.")
        with self._lock:
            self.cfg = None
            self.started_at = 0.0
        return self.status()

    def shutdown(self) -> None:
        try:
            self.stop()
        except Exception:  # pragma: no cover - best effort on exit
            pass

    def status(self) -> dict:
        with self._lock:
            running = self._running
            cfg = self.cfg
            started_at = self.started_at
            ff_alive = bool(self._proc_ff and self._proc_ff.poll() is None)
            mtx_alive = bool(self._proc_mtx and self._proc_mtx.poll() is None)
            port = self._port
            restarts = self._restarts
        api = self._read_paths() if (running and mtx_alive) else {}
        host = local_ip()
        outputs = {}
        if cfg:
            for out in cfg["outputs"]:
                name = out["name"]
                info = api.get(name) or {}
                outputs[name] = {
                    "name": name,
                    "url": f"rtsp://{host}:{port}/{name}",
                    "localUrl": f"rtsp://127.0.0.1:{port}/{name}",
                    "ready": bool(info.get("ready")),
                    "readers": len(info.get("readers") or []),
                    "width": out["width"],
                    "height": out["height"],
                    "bitrate": out["bitrate"],
                    "region": {"x": out["x"], "y": out["y"], "w": out["w"], "h": out["h"]},
                }
        return {
            "running": running,
            "ffmpegAlive": ff_alive,
            "mediamtxAlive": mtx_alive,
            "uptime": int(time.time() - started_at) if running and started_at else 0,
            "restarts": restarts,
            "port": port,
            "host": host,
            "outputs": outputs,
            "applied": cfg,
        }

    # -- internals -------------------------------------------------------- #

    def _write_mediamtx_config(self) -> None:
        text = (
            "logLevel: info\n"
            "logDestinations: [stdout]\n"
            "logStructured: false\n"
            "api: true\n"
            f"apiAddress: 127.0.0.1:{self._api_port}\n"
            "metrics: false\n"
            "pprof: false\n"
            "playback: false\n"
            "rtsp: true\n"
            f"rtspAddress: :{self._port}\n"
            "rtspTransports: [tcp]\n"
            "rtspEncryption: \"no\"\n"
            "rtmp: false\n"
            "hls: false\n"
            "webrtc: false\n"
            "srt: false\n"
            "moq: false\n"
            "authInternalUsers:\n"
            "  - user: any\n"
            "    pass:\n"
            "    ips: []\n"
            "    permissions:\n"
            "      - action: publish\n"
            "      - action: read\n"
            "      - action: api\n"
            "paths:\n"
            "  all_others:\n"
        )
        self._mediamtx_cfg.write_text(text, encoding="utf-8")

    def _spawn_mediamtx(self) -> None:
        proc = subprocess.Popen(
            [self.bins.mediamtx, str(self._mediamtx_cfg)],
            cwd=str(self._mediamtx_cfg.parent),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            creationflags=_CREATE_NO_WINDOW,
        )
        self._proc_mtx = proc
        threading.Thread(target=self._pump, args=(proc, "mediamtx"), daemon=True).start()

    def _spawn_ffmpeg(self, cfg: dict) -> subprocess.Popen:
        cmd = self._ffmpeg_command(cfg)
        self.log.add("app", "دستور FFmpeg: " + " ".join(mask_url(part) for part in cmd))
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            creationflags=_CREATE_NO_WINDOW,
        )
        threading.Thread(target=self._pump, args=(proc, "ffmpeg"), daemon=True).start()
        return proc

    def _pump(self, proc: subprocess.Popen, source: str) -> None:
        stream = proc.stderr or proc.stdout
        if stream is None:
            return
        try:
            for raw in iter(stream.readline, b""):
                line = raw.decode("utf-8", "replace").strip()
                if line:
                    self.log.add(source, line)
        except Exception:  # pragma: no cover - stream closed while stopping
            pass

    def _ffmpeg_command(self, cfg: dict) -> list[str]:
        url = with_credentials(cfg["input"])
        transport = cfg["input"]["transport"]
        cmd = [self.bins.ffmpeg, "-hide_banner", "-nostdin", "-nostats", "-loglevel", "info"]

        low = url.lower()
        if low.startswith(("rtsp://", "rtsps://")):
            cmd += ["-rtsp_transport", transport]
            if transport == "tcp":
                cmd += ["-timeout", "15000000"]
        elif low.startswith(("http://", "https://")):
            cmd += ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"]
        else:
            cmd += ["-re"]  # local file: play at natural speed

        cmd += ["-i", url, "-filter_complex", self._filter_graph(cfg)]

        enc_args, pix_fmt = ENCODERS[cfg["encoder"]]
        fps_hint = cfg["source"].get("fps") or 25
        for index, out in enumerate(cfg["outputs"]):
            fps_eff = out["fps"] or fps_hint
            cmd += ["-map", f"[v{index}]"]
            cmd += list(enc_args)
            cmd += ["-pix_fmt", pix_fmt,
                    "-g", str(max(2, int(round(fps_eff)))),
                    "-b:v", f"{out['bitrate']}k",
                    "-maxrate", f"{out['bitrate']}k",
                    "-bufsize", f"{out['bitrate'] * 2}k"]
            if cfg["audio"]:
                cmd += ["-map", "0:a:0?", "-c:a", "aac", "-b:a", "96k", "-ar", "48000", "-ac", "2"]
            cmd += ["-f", "rtsp", "-rtsp_transport", "tcp",
                    f"rtsp://127.0.0.1:{self._port}/{out['name']}"]
        return cmd

    @staticmethod
    def _filter_graph(cfg: dict) -> str:
        outputs = cfg["outputs"]
        count = len(outputs)
        chains: list[str] = []
        if count > 1:
            chains.append("[0:v]split=" + str(count) + "".join(f"[s{i}]" for i in range(count)))
            sources = [f"[s{i}]" for i in range(count)]
        else:
            sources = ["[0:v]"]
        for index, out in enumerate(outputs):
            steps = [f"crop={out['w']}:{out['h']}:{out['x']}:{out['y']}"]
            if out["fps"]:
                steps.append(f"fps={out['fps']}")
            steps.append(f"scale={out['width']}:{out['height']}:flags=lanczos")
            steps.append("setsar=1")
            chains.append(sources[index] + ",".join(steps) + f"[v{index}]")
        return ";".join(chains)

    def _wait_for_port(self, port: int, timeout: float) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self._proc_mtx and self._proc_mtx.poll() is not None:
                tail = " | ".join(self.log.tail(10))
                raise PipelineError(
                    "سرور RTSP (MediaMTX) اجرا نشد." + (f" جزئیات: {tail}" if tail else "")
                )
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.settimeout(0.4)
                if sock.connect_ex(("127.0.0.1", port)) == 0:
                    return
            time.sleep(0.25)
        raise PipelineError("سرور RTSP در زمان مورد انتظار آماده نشد.")

    def _read_paths(self) -> dict:
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{self._api_port}/v3/paths/list", timeout=1.0
            ) as response:
                data = json.loads(response.read().decode("utf-8", "replace"))
            return {item.get("name"): item for item in data.get("items") or []}
        except Exception:
            return {}

    def _watch(self) -> None:
        """Restart FFmpeg when the camera drops, typical for CCTV installations."""
        while not self._stop_evt.wait(2.0):
            with self._lock:
                if not self._running:
                    return
                cfg = self.cfg
                ff = self._proc_ff
                mtx = self._proc_mtx
                mtx_dead = bool(mtx and mtx.poll() is not None)
            if mtx_dead:
                self.log.add("app", "سرور MediaMTX متوقف شد؛ پخش قطع می‌شود.")
                with self._lock:
                    self._running = False
                return
            if ff is None or ff.poll() is None:
                continue
            code = ff.returncode
            if not cfg or not cfg.get("autoRestart", True):
                self.log.add("app", f"FFmpeg متوقف شد (کد {code})؛ اتصال مجدد خودکار خاموش است.")
                with self._lock:
                    self._running = False
                return
            self.log.add("app", f"FFmpeg متوقف شد (کد {code})؛ ۳ ثانیه بعد اتصال مجدد…")
            if self._stop_evt.wait(3.0):
                return
            with self._lock:
                if not self._running:
                    return
                try:
                    self._proc_ff = self._spawn_ffmpeg(cfg)
                    self._restarts += 1
                    self.log.add("app", "اتصال مجدد برقرار شد.")
                except Exception as exc:  # pragma: no cover - rare
                    self.log.add("app", f"اتصال مجدد ناموفق بود: {exc}")

    @staticmethod
    def _kill(proc: subprocess.Popen | None) -> None:
        if proc is None or proc.poll() is not None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
