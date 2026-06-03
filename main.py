"""
Figma Zip Auto-Extract — silent system-tray watcher.

Watches the Downloads folder. When a .zip finishes downloading AND its
Windows Zone.Identifier shows it came from figma.com, it is extracted
instantly. Everything else (game zips, etc.) is ignored.

Control via the system-tray icon. Runs with no console window when
launched through pythonw.exe / start-hidden.vbs.
"""

import ctypes
from ctypes import wintypes
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import zipfile
from pathlib import Path, PureWindowsPath
from urllib.parse import urlparse

APP_VERSION = "1.0.0"
GITHUB_REPO = "erenes1667/figma-zip-autoextract"

from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler
import pystray
from PIL import Image, ImageDraw

FROZEN = getattr(sys, "frozen", False)
if FROZEN:
    APP_DIR = Path(sys.executable).resolve().parent
    EXE_PATH = Path(sys.executable).resolve()
else:
    APP_DIR = Path(__file__).resolve().parent
    EXE_PATH = None

# settings + log live in LOCALAPPDATA so the exe works from anywhere (even Program Files)
DATA_DIR = Path(os.environ.get("LOCALAPPDATA", str(APP_DIR))) / "FigmaZipAutoExtract"
DATA_DIR.mkdir(parents=True, exist_ok=True)
CONFIG_PATH = DATA_DIR / "config.json"
LOG_PATH = DATA_DIR / "activity.log"
STARTUP_DIR = Path(os.environ["APPDATA"]) / r"Microsoft\Windows\Start Menu\Programs\Startup"
STARTUP_VBS = STARTUP_DIR / "FigmaZipAutoExtract.vbs"

DEFAULT_CONFIG = {
    "watch_dir": str(Path.home() / "Downloads"),
    "figma_only": True,        # only extract zips downloaded from figma.com
    "keep_zip": True,          # keep the original .zip after extracting
    "notify": True,            # show a quiet tray balloon on each extract
    "enabled": True,           # master on/off for auto-extraction
}


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #
def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        try:
            cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
        except Exception:
            pass
    return cfg


def save_config(cfg: dict) -> None:
    try:
        CONFIG_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    except Exception as e:
        log(f"config save failed: {e}")


def log(msg: str) -> None:
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {msg}"
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# Figma-origin detection (Windows Zone.Identifier alternate data stream)
# --------------------------------------------------------------------------- #
def read_zone_identifier(path: Path) -> str:
    try:
        with open(str(path) + ":Zone.Identifier", "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except Exception:
        return ""


def is_from_figma(path: Path) -> bool:
    """True only if the download's HostUrl/ReferrerUrl host is figma.com or a
    subdomain. Parses the actual URL host so 'notfigma-evil.com' does NOT match."""
    zone = read_zone_identifier(path)
    for line in zone.splitlines():
        low = line.lower()
        if low.startswith(("hosturl=", "referrerurl=")):
            url = line.split("=", 1)[1].strip()
            host = (urlparse(url).hostname or "").lower()
            if host == "figma.com" or host.endswith(".figma.com"):
                return True
    return False


# --------------------------------------------------------------------------- #
# Extraction
# --------------------------------------------------------------------------- #
def wait_until_stable(path: Path, timeout: float = 60.0) -> bool:
    """Wait until the file stops growing and is a complete, openable zip."""
    last = -1
    stable_since = None
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            size = path.stat().st_size
        except OSError:
            return False
        if size == last and size > 0:
            if stable_since is None:
                stable_since = time.time()
            elif time.time() - stable_since >= 1.5:
                if zipfile.is_zipfile(path):
                    return True
        else:
            stable_since = None
            last = size
        time.sleep(0.5)
    return zipfile.is_zipfile(path)


def unique_dir(base: Path) -> Path:
    if not base.exists():
        return base
    i = 2
    while True:
        candidate = base.with_name(f"{base.name} ({i})")
        if not candidate.exists():
            return candidate
        i += 1


MAX_TOTAL_BYTES = 2 * 1024 ** 3   # refuse archives that expand beyond 2 GB
MAX_RATIO = 100                   # refuse implausible compression ratios (zip bombs)


def _validated_members(z: zipfile.ZipFile, target: Path) -> list[zipfile.ZipInfo]:
    """Reject any entry that would escape `target`: absolute paths, drive letters,
    backslash/.. traversal, alternate-data-stream colons, and symlinks. Raises
    ValueError on the first unsafe entry, before anything is written to disk."""
    target = target.resolve()
    members: list[zipfile.ZipInfo] = []
    for info in z.infolist():
        name = info.filename
        if not name or name.startswith("__MACOSX"):
            continue
        if ":" in name:
            raise ValueError(f"alternate-data-stream entry: {name!r}")
        pw = PureWindowsPath(name)            # splits on / AND \ -> catches backslash traversal
        if pw.is_absolute() or pw.drive or pw.anchor:
            raise ValueError(f"absolute/drive entry: {name!r}")
        if ".." in pw.parts:
            raise ValueError(f"path-traversal entry: {name!r}")
        if (info.external_attr >> 16) & 0o170000 == 0o120000:
            raise ValueError(f"symlink entry: {name!r}")
        dest = (target / Path(*pw.parts)).resolve()
        try:
            dest.relative_to(target)
        except ValueError:
            raise ValueError(f"escapes target dir: {name!r}")
        members.append(info)
    return members


def extract_zip(path: Path, cfg: dict) -> Path | None:
    try:
        with zipfile.ZipFile(path) as z:
            # decompression-bomb guard (declared sizes can lie, but cheap first line)
            total = sum(i.file_size for i in z.infolist())
            comp = sum(i.compress_size for i in z.infolist()) or 1
            if total > MAX_TOTAL_BYTES or total / comp > MAX_RATIO:
                log(f"refused suspicious zip {path.name}: total={total} ratio={total / comp:.0f}")
                return None

            names = [n for n in z.namelist() if n and not n.startswith("__MACOSX")]
            tops = {n.split("/")[0] for n in names}
            single_top = len(tops) == 1 and any(n.endswith("/") or "/" in n for n in names)

            if single_top:
                # zip already wraps everything in one folder -> extract in place
                target = path.parent
                final = path.parent / next(iter(tops))
            else:
                # loose files -> wrap in a folder named after the zip
                final = unique_dir(path.parent / path.stem)
                target = final
                final.mkdir(parents=True, exist_ok=True)

            # validate EVERY member before writing any of them
            members = _validated_members(z, target)
            for info in members:
                z.extract(info, target)
        log(f"extracted {path.name} -> {final}")
        return final
    except Exception as e:
        log(f"extract FAILED for {path.name}: {e}")
        return None


# --------------------------------------------------------------------------- #
# Core handler
# --------------------------------------------------------------------------- #
class Processor:
    def __init__(self, app):
        self.app = app
        self._seen: set[tuple] = set()
        self._lock = threading.Lock()

    def _key(self, path: Path) -> tuple:
        try:
            st = path.stat()
            return (str(path).lower(), st.st_size, int(st.st_mtime))
        except OSError:
            return (str(path).lower(), 0, 0)

    def handle(self, path: Path):
        cfg = self.app.cfg
        if not cfg.get("enabled", True):
            return
        if path.suffix.lower() != ".zip":
            return

        # cheap origin check first so giant non-figma zips are skipped instantly
        if cfg.get("figma_only", True):
            ok = False
            for _ in range(8):  # ADS can lag a moment after the rename
                if is_from_figma(path):
                    ok = True
                    break
                time.sleep(0.4)
            if not ok:
                return

        if not wait_until_stable(path):
            log(f"skip (not a complete zip): {path.name}")
            return

        key = self._key(path)
        with self._lock:
            if key in self._seen:
                return
            self._seen.add(key)

        out = extract_zip(path, cfg)
        if out is None:
            return
        if not cfg.get("keep_zip", True):
            try:
                os.remove(path)
            except OSError as e:
                log(f"could not delete {path.name}: {e}")
        if cfg.get("notify", True):
            self.app.notify("Figma zip extracted", out.name)

    def handle_async(self, path: Path):
        threading.Thread(target=self.handle, args=(path,), daemon=True).start()


class ZipEventHandler(FileSystemEventHandler):
    def __init__(self, processor: Processor):
        self.processor = processor

    def on_created(self, event):
        if not event.is_directory:
            self.processor.handle_async(Path(event.src_path))

    def on_moved(self, event):
        # browsers download as .crdownload/.part then rename to the final .zip
        if not event.is_directory:
            self.processor.handle_async(Path(event.dest_path))


# --------------------------------------------------------------------------- #
# Auto-update from GitHub releases
# --------------------------------------------------------------------------- #
def _version_tuple(v: str) -> tuple:
    return tuple(int(n) for n in re.findall(r"\d+", v))[:4]


def _gh_get(url: str, timeout: int = 15):
    req = urllib.request.Request(
        url, headers={"Accept": "application/vnd.github+json", "User-Agent": "FigmaZipAutoExtract"}
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def find_update():
    """Return (version, exe_url) if the latest GitHub release is newer, else None."""
    data = _gh_get(f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest")
    tag = str(data.get("tag_name", "")).lstrip("vV")
    if not tag or _version_tuple(tag) <= _version_tuple(APP_VERSION):
        return None
    for asset in data.get("assets", []):
        if asset.get("name", "").lower().endswith(".exe"):
            return tag, asset["browser_download_url"]
    return None


def _download(url: str, dest: Path):
    req = urllib.request.Request(url, headers={"User-Agent": "FigmaZipAutoExtract"})
    with urllib.request.urlopen(req, timeout=180) as r, open(dest, "wb") as f:
        shutil.copyfileobj(r, f)


def _apply_update_and_restart(new_exe: Path):
    """Hand off to a tiny batch that waits for us to exit, swaps the exe, relaunches."""
    pid = os.getpid()
    bat = DATA_DIR / "update.bat"
    bat.write_text(
        "@echo off\r\n"
        ":wait\r\n"
        f'tasklist /fi "PID eq {pid}" 2>nul | find "{pid}" >nul && ( ping -n 2 127.0.0.1 >nul & goto wait )\r\n'
        f'move /y "{new_exe}" "{EXE_PATH}" >nul\r\n'
        f'start "" "{EXE_PATH}"\r\n'
        'del "%~f0"\r\n',
        encoding="utf-8",
    )
    DETACHED_PROCESS = 0x00000008
    CREATE_NO_WINDOW = 0x08000000
    subprocess.Popen(["cmd", "/c", str(bat)], creationflags=DETACHED_PROCESS | CREATE_NO_WINDOW, close_fds=True)


def perform_update_check(notify_cb=None, manual: bool = False, on_updating=None):
    """Check GitHub for a newer release; if found, download and restart into it.
    Only runs in the packaged (frozen) build."""
    if not FROZEN:
        if manual and notify_cb:
            notify_cb("Updates", "Update check only runs in the packaged .exe")
        return
    try:
        upd = find_update()
    except Exception as e:
        log(f"update check failed: {e}")
        if manual and notify_cb:
            notify_cb("Update check failed", "Could not reach GitHub")
        return
    if not upd:
        if manual and notify_cb:
            notify_cb("Up to date", f"v{APP_VERSION} is the latest")
        return
    version, url = upd
    if notify_cb:
        notify_cb("Updating", f"Downloading v{version}...")
    try:
        new_exe = EXE_PATH.with_name(EXE_PATH.stem + "-new.exe")
        _download(url, new_exe)
        log(f"downloaded update v{version}; restarting")
        if on_updating:
            on_updating()
        _apply_update_and_restart(new_exe)
    except Exception as e:
        log(f"update download failed: {e}")
        if manual and notify_cb:
            notify_cb("Update failed", str(e))


# --------------------------------------------------------------------------- #
# Tray application
# --------------------------------------------------------------------------- #
class App:
    def __init__(self):
        self.cfg = load_config()
        self.processor = Processor(self)
        self.observer: Observer | None = None
        self.icon = pystray.Icon("figma_zip", self._make_image(), f"Figma Zip Auto-Extract v{APP_VERSION}")

    # ---- watcher ----
    def start_watcher(self):
        watch_dir = Path(self.cfg["watch_dir"])
        watch_dir.mkdir(parents=True, exist_ok=True)
        self.observer = Observer()
        self.observer.schedule(ZipEventHandler(self.processor), str(watch_dir), recursive=False)
        self.observer.start()
        log(f"watching {watch_dir} (figma_only={self.cfg['figma_only']}, enabled={self.cfg['enabled']})")

    # ---- tray icon ----
    def _make_image(self) -> Image.Image:
        on = self.cfg.get("enabled", True)
        img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        bg = (10, 132, 255, 255) if on else (120, 120, 120, 255)
        d.rounded_rectangle([4, 4, 60, 60], radius=14, fill=bg)
        d.text((23, 18), "F", fill="white")
        # little arrow to suggest "extract"
        d.polygon([(32, 34), (24, 44), (40, 44)], fill="white")
        d.rectangle([29, 44, 35, 52], fill="white")
        return img

    def _refresh_icon(self):
        self.icon.icon = self._make_image()
        self.icon.update_menu()

    def notify(self, title: str, message: str):
        try:
            self.icon.notify(message, title)
        except Exception:
            pass

    # ---- menu actions ----
    def _toggle(self, field):
        def handler(icon, item):
            self.cfg[field] = not self.cfg.get(field, True)
            save_config(self.cfg)
            self._refresh_icon()
        return handler

    def _checked(self, field):
        return lambda item: bool(self.cfg.get(field, True))

    def _open_downloads(self, icon, item):
        os.startfile(self.cfg["watch_dir"])

    def _open_log(self, icon, item):
        if not LOG_PATH.exists():
            LOG_PATH.write_text("", encoding="utf-8")
        os.startfile(str(LOG_PATH))

    def _extract_latest(self, icon, item):
        """Manual fallback: process the newest figma zip in the watch dir."""
        watch = Path(self.cfg["watch_dir"])
        zips = sorted(watch.glob("*.zip"), key=lambda p: p.stat().st_mtime, reverse=True)
        for z in zips:
            if not self.cfg.get("figma_only", True) or is_from_figma(z):
                self.processor._seen.discard(self.processor._key(z))
                self.processor.handle_async(z)
                self.notify("Extracting", z.name)
                return
        self.notify("Nothing to extract", "No Figma zip found in Downloads")

    def _startup_enabled(self, item=None) -> bool:
        return STARTUP_VBS.exists()

    def _toggle_startup(self, icon, item):
        if STARTUP_VBS.exists():
            try:
                STARTUP_VBS.unlink()
            except OSError:
                pass
        else:
            if FROZEN:
                cmd = f'"""{EXE_PATH}"""'
            else:
                pyw = sys.executable.replace("python.exe", "pythonw.exe")
                cmd = f'"""{pyw}"" ""{APP_DIR / "main.py"}"""'
            vbs = (
                'Set s = CreateObject("WScript.Shell")\r\n'
                f's.CurrentDirectory = "{APP_DIR}"\r\n'
                f's.Run {cmd}, 0, False\r\n'
            )
            STARTUP_DIR.mkdir(parents=True, exist_ok=True)
            STARTUP_VBS.write_text(vbs, encoding="utf-8")
        self.icon.update_menu()

    def _check_update(self, icon, item):
        threading.Thread(
            target=perform_update_check, args=(self.notify, True, self._quit_for_update), daemon=True
        ).start()

    def _quit_for_update(self):
        if self.observer:
            self.observer.stop()
        self.icon.stop()

    def _quit(self, icon, item):
        if self.observer:
            self.observer.stop()
        self.icon.stop()

    def build_menu(self):
        M = pystray.MenuItem
        return pystray.Menu(
            M(f"Figma Zip Auto-Extract v{APP_VERSION}", lambda i: None, enabled=False),
            pystray.Menu.SEPARATOR,
            M(lambda i: f"Auto-extract: {'ON' if self.cfg.get('enabled', True) else 'OFF'}",
              self._toggle("enabled"), checked=self._checked("enabled")),
            pystray.Menu.SEPARATOR,
            M("Figma downloads only", self._toggle("figma_only"), checked=self._checked("figma_only")),
            M("Keep original .zip", self._toggle("keep_zip"), checked=self._checked("keep_zip")),
            M("Show notifications", self._toggle("notify"), checked=self._checked("notify")),
            pystray.Menu.SEPARATOR,
            M("Extract newest Figma zip now", self._extract_latest),
            M("Open Downloads", self._open_downloads),
            M("Open activity log", self._open_log),
            pystray.Menu.SEPARATOR,
            M("Start at login", self._toggle_startup, checked=lambda i: self._startup_enabled()),
            M("Check for updates now", self._check_update),
            M("Quit", self._quit),
        )

    def run(self):
        self.start_watcher()
        self.icon.menu = self.build_menu()
        # check for a newer release in the background (packaged build only)
        threading.Thread(
            target=perform_update_check, args=(self.notify, False, self._quit_for_update), daemon=True
        ).start()
        self.icon.run()


def acquire_single_instance(name: str = "FigmaZipAutoExtract_singleton_v1") -> bool:
    """Create a named mutex. Returns False if another instance already holds it.

    The handle is intentionally leaked for the process lifetime; Windows frees
    the mutex automatically when this process exits, so the next launch works.
    """
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.CreateMutexW(None, False, name)
    ERROR_ALREADY_EXISTS = 183
    if not handle or kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
        return False
    acquire_single_instance._handle = handle  # keep a reference alive
    return True


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", ctypes.c_wchar * 260),
    ]


def _iter_processes():
    """Yield (pid, parent_pid, exe_name) for every running process."""
    kernel32 = ctypes.windll.kernel32
    TH32CS_SNAPPROCESS = 0x00000002
    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap == -1:
        return
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        ok = kernel32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            yield entry.th32ProcessID, entry.th32ParentProcessID, entry.szExeFile
            ok = kernel32.Process32NextW(snap, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snap)


def kill_duplicate_instances(image_name: str) -> int:
    """Terminate every other process with this exe name, sparing our own
    process and its bootloader parent. Used once on startup to clean up copies
    the user may have spawned before the single-instance lock existed."""
    kernel32 = ctypes.windll.kernel32
    PROCESS_TERMINATE = 0x0001
    self_pid = os.getpid()
    procs = list(_iter_processes())
    parent_pid = next((ppid for pid, ppid, _ in procs if pid == self_pid), None)
    own = {self_pid, parent_pid}
    killed = 0
    for pid, _ppid, name in procs:
        if name and name.lower() == image_name.lower() and pid not in own:
            handle = kernel32.OpenProcess(PROCESS_TERMINATE, False, pid)
            if handle:
                if kernel32.TerminateProcess(handle, 0):
                    killed += 1
                kernel32.CloseHandle(handle)
    if killed:
        log(f"killed {killed} duplicate instance(s) on startup")
    return killed


if __name__ == "__main__":
    if not acquire_single_instance():
        log("second instance blocked (already running)")
        sys.exit(0)
    if FROZEN:
        # we won the lock; clear out any copies spawned before this build
        kill_duplicate_instances(Path(sys.executable).name)
    App().run()
