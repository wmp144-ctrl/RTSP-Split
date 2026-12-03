"""RTSP splitting pipeline.

One FFmpeg process reads the camera stream once, crops every configured region,
scales it and publishes the result to the bundled MediaMTX RTSP server. MediaMTX
then serves every output path to any RTSP client (VLC, NVR, monitoring app, ...).

Everything runs locally: no cloud service, no account, no internet connection.

Stability notes
---------------
* start/stop are serialised, while status polling never blocks on a long action;
* the watchdog restarts FFmpeg with exponential backoff when the camera drops;
* a stall (socket open, no frames arriving) is detected through the MediaMTX API
  byte counters and recovers by reconnecting;
* if the RTSP server itself dies, the whole stack is rebuilt;
* children are placed in a kill-on-close Windows job object (app/procguard.py),
  so a crashed application cannot leave FFmpeg eating CPU behind;
* FFmpeg decodes the camera exactly once regardless of the output count.
"""

from __future__ import annotations

import json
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

from .paths import IS_WINDOWS, bin_dir, runtime_dir
from .procguard import ProcessGuard

MAX_OUTPUTS = 16
NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_URL_CRED_RE = re.compile(r"://[^/@]*:[^/@]*@")
_CREATE_NO_WINDOW = 0x08000000 if IS_WINDOWS else 0

RESTART_MIN_DELAY = 3.0
RESTART_MAX_DELAY = 30.0
STALL_TIMEOUT = 35.0
_WATCH_INTERVAL = 2.0

ENCODER_PRESETS = ("ultrafast", "veryfast", "faster")
SCALE_FLAGS = ("bilinear", "bicubic", "lanczos")
DEFAULT_PRESET = "veryfast"
DEFAULT_SCALE = "bicubic"

# encoder -> (codec arguments, pixel format, preset flag, preset mapping)
ENCODERS = {
    "libx264": (
        ["-c:v", "libx264", "-tune", "zerolatency", "-profile:v", "high"],
        "yuv420p",
        "-preset",
        {"ultrafast": "ultrafast", "veryfast": "veryfast", "faster": "faster"},
    ),
    "h264_nvenc": (
        ["-c:v", "h264_nvenc", "-tune", "ll", "-rc", "cbr"],
        "yuv420p",
        "-preset",
        {"ultrafast": "p1", "veryfast": "p4", "faster": "p5"},
    ),
    "h264_qsv": (
        ["-c:v", "h264_qsv"],
        "nv12",
        "-preset",
        {"ultrafast": "veryfast", "veryfast": "faster", "faster": "medium"},
    ),
    "h264_amf": (
        ["-c:v", "h264_amf", "-usage", "lowlatency", "-rc", "cbr"],
        "yuv420p",
        "-quality",
        {"ultrafast": "speed", "veryfast": "balanced", "faster": "quality"},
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
        "encoderPreset": DEFAULT_PRESET,
        "scaleQuality": DEFAULT_SCALE,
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

    preset = str(raw.get("encoderPreset") or DEFAULT_PRESET)
    if preset not in ENCODER_PRESETS:
        preset = DEFAULT_PRESET
    scale = str(raw.get("scaleQuality") or DEFAULT_SCALE)
    if scale not in SCALE_FLAGS:
        scale = DEFAULT_SCALE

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
        # Never ask the encoder for more frames than the camera delivers.
        if out_fps and fps_hint and out_fps >= round(fps_hint):
            # Same as the camera frame rate: let frames pass untouched (no fps filter).
            out_fps = 0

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
        "encoderPreset": preset,
        "scaleQuality": scale,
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


_ip_cache: tuple[float, str] = (0.0, "")


def local_ip(refresh: float = 15.0) -> str:
    """Best-effort LAN address of this machine (cached, no packet is sent)."""
    global _ip_cache
    now = time.monotonic()
    stamp, value = _ip_cache
    if value and now - stamp < refresh:
        return value
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("10.255.255.255", 1))
        value = sock.getsockname()[0]
    except OSError:
        value = value or "127.0.0.1"
    finally:
        sock.close()
    _ip_cache = (now, value)
    return value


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
    if "already in use" in low:
        return "پورت یا منبع مورد نیاز در حال استفاده است."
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
        self.guard = ProcessGuard()

        self._lock = threading.RLock()      # protects the fields below
        self._op_lock = threading.Lock()    # serialises start()/stop()
        self._stop_evt = threading.Event()
        self._running = False
        self._run_id = 0
        self.cfg: dict | None = None
        self.started_at = 0.0

        self._port = 8554
        self._api_port = 0
        self._proc_ff: subprocess.Popen | None = None
        self._proc_mtx: subprocess.Popen | None = None
        self._watchdog: threading.Thread | None = None

        self._ff_started = 0.0
        self._last_progress = 0.0
        self._last_bytes = 0
        self._backoff = RESTART_MIN_DELAY
        self._restarts = 0

        self._mediamtx_cfg = runtime_dir() / "mediamtx.yml"

    # -- public API ------------------------------------------------------- #

    def probe(self, source: dict) -> dict:
        if not self.bins.ffprobe:
            raise PipelineError("ffprobe پیدا نشد؛ پوشه bin را کامل کپی کنید.")
        url = with_credentials(source)
        cmd = [self.bins.ffprobe, "-hide_banner", "-v", "error",
               "-print_format", "json", "-show_streams", "-select_streams", "v:0"]
        if url.lower().startswith("rtsp://"):
            cmd += ["-rtsp_transport", "udp" if source.get("transport") == "udp" else "tcp",
                    "-timeout", "10000000"]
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
            cmd += ["-rtsp_transport", "udp" if source.get("transport") == "udp" else "tcp",
                    "-timeout", "10000000"]
        cmd += ["-i", url, "-frames:v", "1", "-vf", "scale='min(1280,iw)':-2",
                "-q:v", "4", "-update", "1", str(target)]
        rc, out, err = run_command(cmd, timeout=20)
        if rc != 0 or not target.is_file() or target.stat().st_size == 0:
            detail = (err or out).strip().splitlines()
            tail = detail[-1] if detail else "unknown error"
            raise PipelineError(f"گرفتن تصویر ناموفق بود: {friendly_error(tail + ' ' + (err or ''))}")
        return {"path": str(target), "bytes": target.stat().st_size}

    def start(self, raw_cfg: dict) -> dict:
        with self._op_lock:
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
            port = cfg["server"]["port"]
            if not port_is_free("0.0.0.0", port):
                raise PipelineError(
                    f"پورت {port} آزاد نیست؛ یا برنامه دیگری از آن استفاده می‌کند یا پخش قبلی هنوز بسته نشده است."
                )

            self.log.clear()
            self._stop_evt.clear()
            self._port = port
            self._api_port = free_port()
            self._restarts = 0
            self._backoff = RESTART_MIN_DELAY
            self._write_mediamtx_config()

            started = False
            try:
                self._spawn_mediamtx()
                self._wait_for_port(port, timeout=10)
                self._proc_ff = self._spawn_ffmpeg(cfg)
                time.sleep(1.2)
                if self._proc_ff.poll() is not None:
                    code = self._proc_ff.returncode
                    ff_lines = [line for line in self.log.tail(150) if line.startswith("[ffmpeg]")]
                    detail = (ff_lines[-1].split("] ", 1)[-1] if ff_lines else "").strip()
                    message = f"پخش آغاز نشد: {friendly_error(detail)}"
                    if detail:
                        message += f" ({detail[:160]})"
                    self.log.add("app", f"FFmpeg با کد {code} خارج شد.")
                    raise PipelineError(message)
                started = True
            finally:
                if not started:
                    self._cleanup_processes()
                    with self._lock:
                        self.cfg = None

            with self._lock:
                self.cfg = cfg
                self._running = True
                self._run_id += 1
                run_id = self._run_id
                self.started_at = time.time()
                self._ff_started = time.time()
                self._last_progress = time.time()
                self._last_bytes = 0
                self._watchdog = threading.Thread(
                    target=self._watch, args=(run_id,), name="watchdog", daemon=True
                )
                self._watchdog.start()
            self.log.add(
                "app",
                f"پخش آغاز شد — {len(cfg['outputs'])} خروجی روی پورت {port} "
                f"(انکودر {cfg['encoder']} / {cfg['encoderPreset']}، مقیاس {cfg['scaleQuality']})",
            )
            return self.status()

    def stop(self) -> dict:
        with self._op_lock:
            with self._lock:
                was_running = self._running
                self._running = False
                self._run_id += 1          # invalidate the current watchdog
                self._stop_evt.set()
                watchdog = self._watchdog
                self._watchdog = None
            self._cleanup_processes()
            with self._lock:
                self.cfg = None
                self.started_at = 0.0
            if was_running:
                self.log.add("app", "پخش متوقف شد.")
        # The watchdog exits on the run id, so it never needs a long join here.
        if watchdog and watchdog.is_alive() and watchdog is not threading.current_thread():
            watchdog.join(timeout=2)
        return self.status()

    def shutdown(self) -> None:
        try:
            self.stop()
        except Exception:  # pragma: no cover - best effort on exit
            pass
        finally:
            self.guard.close()

    def status(self) -> dict:
        with self._lock:
            running = self._running
            cfg = self.cfg
            started_at = self.started_at
            ff_alive = bool(self._proc_ff and self._proc_ff.poll() is None)
            mtx_alive = bool(self._proc_mtx and self._proc_mtx.poll() is None)
            port = self._port
            restarts = self._restarts
            last_progress = self._last_progress
        api = self._read_paths() if (running and mtx_alive) else {}
        host = local_ip()
        now = time.time()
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
                    "fps": out["fps"],
                    "lastProgressAge": int(max(0, now - last_progress)) if running else 0,
                    "region": {"x": out["x"], "y": out["y"], "w": out["w"], "h": out["h"]},
                }
        return {
            "running": running,
            "ffmpegAlive": ff_alive,
            "mediamtxAlive": mtx_alive,
            "uptime": int(now - started_at) if running and started_at else 0,
            "restarts": restarts,
            "port": port,
            "host": host,
            "outputs": outputs,
            "applied": cfg,
        }

    # -- process helpers -------------------------------------------------- #

    def _spawn(self, cmd: list[str], source: str, cwd: str | None = None) -> subprocess.Popen:
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            creationflags=_CREATE_NO_WINDOW,
        )
        self.guard.assign(proc)
        threading.Thread(target=self._pump, args=(proc, source), name=f"log-{source}", daemon=True).start()
        return proc

    def _spawn_mediamtx(self) -> None:
        self._proc_mtx = self._spawn(
            [self.bins.mediamtx, str(self._mediamtx_cfg)],
            "mediamtx",
            cwd=str(self._mediamtx_cfg.parent),
        )

    def _spawn_ffmpeg(self, cfg: dict) -> subprocess.Popen:
        cmd = self._ffmpeg_command(cfg)
        self.log.add("app", "دستور FFmpeg: " + " ".join(mask_url(part) for part in cmd))
        return self._spawn(cmd, "ffmpeg")

    def _pump(self, proc: subprocess.Popen, source: str) -> None:
        stream = proc.stderr
        if stream is None:
            return
        try:
            for raw in iter(stream.readline, b""):
                line = raw.decode("utf-8", "replace").strip()
                if line:
                    self.log.add(source, line)
        except Exception:  # pragma: no cover - stream closed while stopping
            pass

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
                proc.wait(timeout=2)
            except Exception:
                pass

    def _cleanup_processes(self) -> None:
        with self._lock:
            ff, mtx = self._proc_ff, self._proc_mtx
            self._proc_ff = self._proc_mtx = None
        self._kill(ff)
        self._kill(mtx)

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

        codec_args, pix_fmt, preset_flag, preset_map = ENCODERS[cfg["encoder"]]
        preset = preset_map.get(cfg["encoderPreset"], preset_map[DEFAULT_PRESET])
        fps_hint = cfg["source"].get("fps") or 25
        for index, out in enumerate(cfg["outputs"]):
            fps_eff = out["fps"] or fps_hint
            bitrate = out["bitrate"]
            cmd += ["-map", f"[v{index}]"]
            cmd += list(codec_args)
            cmd += [preset_flag, preset, "-pix_fmt", pix_fmt]
            cmd += ["-g", str(max(2, int(round(fps_eff))))]
            cmd += ["-b:v", f"{bitrate}k", "-maxrate", f"{bitrate}k", "-bufsize", f"{bitrate * 2}k"]
            if cfg["audio"]:
                cmd += ["-map", "0:a:0?", "-c:a", "aac", "-b:a", "96k", "-ar", "48000", "-ac", "2"]
            cmd += ["-f", "rtsp", "-rtsp_transport", "tcp",
                    f"rtsp://127.0.0.1:{self._port}/{out['name']}"]
        return cmd

    @staticmethod
    def _filter_graph(cfg: dict) -> str:
        outputs = cfg["outputs"]
        count = len(outputs)
        scale_flags = cfg.get("scaleQuality") or DEFAULT_SCALE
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
            steps.append(f"scale={out['width']}:{out['height']}:flags={scale_flags}")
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

    def _wait_for_port_free(self, port: int, timeout: float = 5.0) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if port_is_free("0.0.0.0", port):
                return
            time.sleep(0.2)

    def _read_paths(self) -> dict:
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{self._api_port}/v3/paths/list", timeout=1.0
            ) as response:
                data = json.loads(response.read().decode("utf-8", "replace"))
            return {item.get("name"): item for item in data.get("items") or []}
        except Exception:
            return {}

    # -- supervision ------------------------------------------------------ #

    def _owns(self, run_id: int) -> bool:
        """True while this watchdog still belongs to the active run."""
        with self._lock:
            return self._run_id == run_id and self._running

    def _watch(self, run_id: int) -> None:
        """Supervise both processes: restart FFmpeg, detect stalls, rebuild the server."""
        while not self._stop_evt.wait(_WATCH_INTERVAL):
            if not self._owns(run_id):
                return
            with self._lock:
                if not self._running:
                    return
                cfg = self.cfg
                ff = self._proc_ff
                mtx = self._proc_mtx
            if not cfg:
                return

            if mtx is not None and mtx.poll() is not None:
                if not self._recover_server(cfg, run_id):
                    if self._running:
                        self.stop()
                    return
                continue

            if ff is None or ff.poll() is not None:
                code = ff.returncode if ff is not None else "?"
                if not cfg.get("autoRestart", True):
                    self.log.add("app", f"FFmpeg متوقف شد (کد {code})؛ اتصال مجدد خودکار خاموش است.")
                    self.stop()
                    return
                delay = int(self._backoff)
                self.log.add("app", f"FFmpeg متوقف شد (کد {code})؛ {delay} ثانیه بعد تلاش دوباره…")
                if self._stop_evt.wait(delay):
                    return
                if not self._owns(run_id):
                    return
                with self._lock:
                    if not self._running:
                        return
                    if self._proc_ff is not None and self._proc_ff.poll() is None:
                        continue
                    try:
                        self._proc_ff = self._spawn_ffmpeg(cfg)
                        self._ff_started = time.time()
                        self._last_progress = time.time()
                        self._restarts += 1
                        self.log.add("app", "اتصال مجدد برقرار شد.")
                    except Exception as exc:  # pragma: no cover - rare
                        self.log.add("app", f"اتصال مجدد ناموفق بود: {exc}")
                self._backoff = min(self._backoff * 2, RESTART_MAX_DELAY)
                continue

            self._check_progress(run_id)

    def _check_progress(self, run_id: int) -> None:
        """Detect a frozen camera (open socket, no new frames) and reconnect."""
        if not self._owns(run_id):
            return
        with self._lock:
            started = self._ff_started
            last = self._last_progress
        if not started:
            return
        paths = self._read_paths()
        now = time.time()
        if not paths:
            # API temporarily unreachable: keep the stream, do not count as a stall.
            with self._lock:
                self._last_progress = now
            return
        total = 0
        for item in paths.values():
            try:
                total += int(item.get("bytesReceived") or 0)
            except (TypeError, ValueError):
                continue
        if total <= 0:
            with self._lock:
                self._last_progress = now
            return
        if not self._owns(run_id):
            return
        with self._lock:
            if total != self._last_bytes:
                self._last_bytes = total
                self._last_progress = now
                self._backoff = RESTART_MIN_DELAY
                return
            stalled_for = now - last
            ff = self._proc_ff
            healthy_for = now - started
        if stalled_for < STALL_TIMEOUT or healthy_for < STALL_TIMEOUT:
            return
        if ff is None or ff.poll() is not None:
            return
        self.log.add("app", "جریان تصویر از دوربین قطع شده است (بدون فریم جدید)؛ اتصال دوباره…")
        with self._lock:
            self._last_progress = now
        self._kill(ff)

    def _recover_server(self, cfg: dict, run_id: int) -> bool:
        """Rebuild MediaMTX (and FFmpeg) after an unexpected server exit.

        Runs under the operation lock so a concurrent stop() cannot leave a new
        server or FFmpeg process behind.
        """
        if not self._op_lock.acquire(timeout=5):
            return False
        try:
            if not self._owns(run_id):
                return False
            self.log.add("app", "سرور RTSP متوقف شد؛ راه‌اندازی دوباره…")
            with self._lock:
                ff = self._proc_ff
                self._proc_ff = None
            self._kill(ff)
            self._wait_for_port_free(self._port)
            self._spawn_mediamtx()
            self._wait_for_port(self._port, timeout=10)
            with self._lock:
                if not (self._run_id == run_id and self._running):  # stopped meanwhile
                    mtx, self._proc_mtx = self._proc_mtx, None
                    self._kill(mtx)
                    return False
                self._proc_ff = self._spawn_ffmpeg(cfg)
                self._ff_started = time.time()
                self._last_progress = time.time()
                self._last_bytes = 0
                self._restarts += 1
            self.log.add("app", "سرور RTSP و پخش دوباره راه‌اندازی شدند.")
            return True
        except Exception as exc:
            self.log.add("app", f"راه‌اندازی دوباره ناموفق بود: {exc}")
            return False
        finally:
            self._op_lock.release()
