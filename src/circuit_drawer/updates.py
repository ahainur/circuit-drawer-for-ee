"""Check for a newer release, then download and start the Windows installer on request.

The only automatic network access is one small manifest read (``update.json``),
at most once per chosen interval. Downloads start only when the user asks, and
the installer runs only after its size and SHA-256 match the manifest, whichever
address the file came from. Nothing about the user, their drawings or API keys
is sent; the request carries the program version in its User-Agent.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from . import __version__

REPOSITORY = "https://github.com/ahainur/circuit-drawer-for-ee"
RELEASES_PAGE = REPOSITORY + "/releases/latest"
# GitHub redirects ".../releases/latest/download/<asset>" to the newest
# non-prerelease asset. jsDelivr serves the copy committed to the public
# repository and is usually reachable when github.com is slow.
MANIFEST_URLS = (REPOSITORY + "/releases/latest/download/update.json",
                 "https://cdn.jsdelivr.net/gh/ahainur/circuit-drawer-for-ee@main/update.json")
INTERVALS = {"launch": 0, "day": 24 * 3600, "week": 7 * 24 * 3600}
DEFAULT_INTERVAL = "day"
MANIFEST_LIMIT = 64 * 1024          # a manifest is a few hundred bytes
INSTALLER_LIMIT = 2 * 1024 ** 3     # the offline installer is a few hundred MB
MANIFEST_TIMEOUT = 8                # seconds per address; offline checks stay short
DOWNLOAD_TIMEOUT = 30               # seconds without data before trying the next address
CHUNK = 256 * 1024
MAX_NOTES = 6
MAX_URLS = 8
VERSION = re.compile(r"^\d+\.\d+\.\d+$")
INSTALLER_NAME = re.compile(r"^CircuitDrawer-Setup-\d+\.\d+\.\d+\.exe$")
SHA256 = re.compile(r"^[0-9a-f]{64}$")
USER_AGENT = f"CircuitDrawer/{__version__} (update check)"


class UpdateError(ValueError):
    """A sentence for the user; never contains a URL's query or local secrets."""


def version_tuple(text: str) -> tuple[int, ...]:
    if not isinstance(text, str) or not VERSION.match(text):
        raise UpdateError("版本号格式不正确")
    return tuple(int(part) for part in text.split("."))


def install_kind() -> str:
    """installer: the frozen Windows package; source: a checkout; pip: a normal install."""
    if getattr(sys, "frozen", False):
        return "installer"
    root = Path(__file__).resolve().parents[2]
    return "source" if (root / "pyproject.toml").is_file() else "pip"


def state_path() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / ".config")))
    return base / "CircuitDrawer" / "update-state.json"


def _windows() -> bool:
    return os.name == "nt"


def _local(host: str | None) -> bool:
    return host in ("127.0.0.1", "localhost")


def check_url(value, what="地址") -> str:
    """https only (plain http just for a local test server); no credentials, query or fragment."""
    try:
        url = urlsplit(value) if isinstance(value, str) and len(value) <= 2048 else None
        ok = bool(url and url.hostname and not (url.username or url.password or url.query or url.fragment)
                  and (url.scheme == "https" or (url.scheme == "http" and _local(url.hostname))))
        url and url.port
    except ValueError:
        ok = False
    if not ok:
        raise UpdateError(f"{what}应为完整的 https 地址，不含账号、密码、查询参数或片段")
    return value


def parse_manifest(raw: bytes) -> dict:
    """Keep only known fields with checked types; anything else is refused."""
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise UpdateError("版本文件不是有效的 JSON") from exc
    if not isinstance(data, dict) or data.get("schema") != 1:
        raise UpdateError("版本文件格式不受支持")
    version = data.get("version")
    version_tuple(version)
    date = data.get("date", "")
    if not isinstance(date, str) or not re.match(r"^\d{4}-\d{2}-\d{2}$", date):
        raise UpdateError("版本文件的发布日期格式不正确")
    notes = data.get("notes", [])
    if (not isinstance(notes, list) or len(notes) > MAX_NOTES
            or not all(isinstance(n, str) and 0 < len(n) <= 200 for n in notes)):
        raise UpdateError("版本文件的更新内容格式不正确")
    release = check_url(data.get("release_url", RELEASES_PAGE), "发布页")
    result = {"version": version, "date": date, "notes": notes, "release_url": release}
    installer = data.get("installer")
    if installer is not None:
        if not isinstance(installer, dict):
            raise UpdateError("版本文件的安装包信息格式不正确")
        name, size, digest, urls = (installer.get(k) for k in ("name", "size", "sha256", "urls"))
        if not (isinstance(name, str) and INSTALLER_NAME.match(name)
                and type(size) is int and 0 < size <= INSTALLER_LIMIT
                and isinstance(digest, str) and SHA256.match(digest)
                and isinstance(urls, list) and 0 < len(urls) <= MAX_URLS):
            raise UpdateError("版本文件的安装包信息不完整")
        result["installer"] = {"name": name, "size": size, "sha256": digest,
                               "urls": [check_url(u, "安装包地址") for u in urls]}
    pip = data.get("pip")
    if pip is not None:
        if not (isinstance(pip, str) and len(pip) <= 300
                and re.match(r"^(git\+)?https://[A-Za-z0-9./_@+:-]+$", pip)):
            raise UpdateError("版本文件的 pip 安装地址格式不正确")
        result["pip"] = pip
    return result


def _open(url: str, timeout: float):
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
    return urllib.request.urlopen(request, timeout=timeout)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Updater:
    """One per process: the launcher and every editor page share it."""

    def __init__(self, path: Path | None = None, *, kind: str | None = None, current: str = __version__):
        self.path = path or state_path()
        self.kind = kind or install_kind()
        self.current = current
        self.lock = threading.RLock()
        self.checking = False
        self.checked_this_run = False
        self.download = {"state": "idle"}
        self.cancel = threading.Event()
        self.on_install = None      # the launcher replaces this with an orderly exit
        self.values = self._load()

    # --- stored settings and results -------------------------------------------------
    def _load(self) -> dict:
        try:
            values = json.loads(self.path.read_text(encoding="utf-8"))
            return values if isinstance(values, dict) else {}
        except (OSError, ValueError):
            return {}

    def _write(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.values, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.path)

    def settings(self) -> dict:
        auto = self.values.get("auto")
        if not isinstance(auto, bool):
            # A source checkout is a developer's copy (and the test suite): stay quiet.
            auto = self.kind != "source" and os.environ.get("CIRCUIT_DRAWER_UPDATE", "1") != "0"
        interval = self.values.get("interval")
        mirror = self.values.get("mirror")
        return {"auto": auto, "interval": interval if interval in INTERVALS else DEFAULT_INTERVAL,
                "mirror": mirror if isinstance(mirror, str) else ""}

    def manifest_urls(self) -> list[str]:
        override = os.environ.get("CIRCUIT_DRAWER_UPDATE_URL", "")
        urls = [u.strip() for u in override.split(",") if u.strip()] or list(MANIFEST_URLS)
        mirror = self.settings()["mirror"]
        if mirror and not override:
            urls.append(mirror.rstrip("/") + "/" + MANIFEST_URLS[0])
        return urls

    def latest(self) -> dict | None:
        try:
            stored = self.values.get("latest")
            return parse_manifest(json.dumps({**stored, "schema": 1}).encode()) if isinstance(stored, dict) else None
        except UpdateError:
            return None

    def newer(self) -> bool:
        latest = self.latest()
        try:
            return bool(latest) and version_tuple(latest["version"]) > version_tuple(self.current)
        except UpdateError:
            return False

    def due(self) -> bool:
        settings = self.settings()
        if not settings["auto"] or self.checking:
            return False
        if settings["interval"] == "launch":
            return not self.checked_this_run
        try:
            last = datetime.fromisoformat(self.values["last_check"]).timestamp()
        except (KeyError, TypeError, ValueError):
            return True
        return time.time() - last >= INTERVALS[settings["interval"]]

    # --- checking --------------------------------------------------------------------
    def fetch(self) -> dict:
        problems = []
        for url in self.manifest_urls():
            try:
                with _open(url, MANIFEST_TIMEOUT) as response:
                    raw = response.read(MANIFEST_LIMIT + 1)
                if len(raw) > MANIFEST_LIMIT:
                    raise UpdateError("版本文件过大")
                return parse_manifest(raw)
            except (OSError, urllib.error.URLError, UpdateError) as exc:
                problems.append(exc)
        if any(isinstance(p, UpdateError) for p in problems):
            raise next(p for p in problems if isinstance(p, UpdateError))
        raise UpdateError("暂时连不上更新服务器，请检查网络或稍后再试")

    def check(self) -> dict:
        with self.lock:
            if self.checking:
                return self.status()
            self.checking = True
        try:
            manifest = self.fetch()
            with self.lock:
                self.values.update(latest=manifest, last_check=_now())
                self.values.pop("last_error", None)
        except UpdateError as exc:
            with self.lock:
                self.values["last_error"] = str(exc)
        finally:
            with self.lock:
                self.checking = False
                self.checked_this_run = True
                try:
                    self._write()
                except OSError:
                    pass
        return self.status()

    def check_in_background(self):
        with self.lock:
            if not self.due():
                return False
        threading.Thread(target=self.check, name="update-check", daemon=True).start()
        return True

    # --- what the pages show -----------------------------------------------------------
    def command(self, latest: dict | None) -> str:
        if self.kind == "source":
            root = Path(__file__).resolve().parents[2]
            return f'git -C "{root}" pull'
        if self.kind == "pip" and latest:
            spec = latest.get("pip") or f"git+{REPOSITORY}@v{latest['version']}"
            return f'"{sys.executable}" -m pip install -U "{spec}"'
        return ""

    def status(self) -> dict:
        with self.lock:
            latest, newer = self.latest(), self.newer()
            download = dict(self.download)
            download.pop("path", None)
            return {
                "current": self.current, "kind": self.kind,
                "can_install": self.kind == "installer" and _windows(),
                "latest": {k: latest[k] for k in ("version", "date", "notes", "release_url")} if latest else None,
                "installer_size": latest.get("installer", {}).get("size") if latest else None,
                "newer": newer,
                "skipped": bool(newer and self.values.get("skipped") == latest["version"]),
                "checking": self.checking,
                "last_check": self.values.get("last_check"),
                "error": self.values.get("last_error"),
                "settings": self.settings(),
                "command": self.command(latest) if newer else "",
                "release_page": latest["release_url"] if latest else RELEASES_PAGE,
                "folder": str(self.path.parent),
                "download": download,
            }

    # --- settings changes --------------------------------------------------------------
    def update_settings(self, req: dict) -> dict:
        if not isinstance(req, dict) or set(req) != {"auto", "interval", "mirror"}:
            raise UpdateError("更新设置字段不完整，请重新打开检查更新")
        if type(req["auto"]) is not bool or req["interval"] not in INTERVALS or not isinstance(req["mirror"], str):
            raise UpdateError("更新设置格式不正确")
        mirror = req["mirror"].strip()
        if mirror:
            check_url(mirror, "镜像地址")
        with self.lock:
            self.values.update(auto=req["auto"], interval=req["interval"], mirror=mirror)
            self._write()
        return self.status()

    def skip(self, version) -> dict:
        version_tuple(version)
        with self.lock:
            self.values["skipped"] = version
            self._write()
        return self.status()

    # --- download and install ----------------------------------------------------------
    def folder(self) -> Path:
        return self.path.parent / "updates"

    def download_urls(self, installer: dict) -> list[str]:
        urls = list(installer["urls"])
        mirror = self.settings()["mirror"]
        if mirror:
            urls += [mirror.rstrip("/") + "/" + u for u in installer["urls"] if u.startswith("https://github.com/")]
        return urls

    def start_download(self) -> dict:
        with self.lock:
            if self.kind != "installer":
                raise UpdateError("只有 Windows 安装包版可以在程序内下载安装；请按提示的命令更新")
            latest = self.latest()
            if not self.newer() or "installer" not in latest:
                raise UpdateError("没有可下载的新版本，请先检查更新")
            if self.download["state"] == "downloading":
                return self.status()
            self.cancel.clear()
            self.download = {"state": "downloading", "version": latest["version"], "received": 0,
                             "total": latest["installer"]["size"], "source": ""}
        threading.Thread(target=self._download, args=(latest["version"], latest["installer"]),
                         name="update-download", daemon=True).start()
        return self.status()

    def _download(self, version: str, installer: dict):
        folder = self.folder()
        target = folder / installer["name"]
        try:
            folder.mkdir(parents=True, exist_ok=True)
            for old in folder.glob("CircuitDrawer-Setup-*.exe*"):
                if old.name != installer["name"]:
                    old.unlink(missing_ok=True)
            if target.is_file() and _digest(target) == installer["sha256"]:
                return self._finish(version, target, "已下载")
            problems = []
            for url in self.download_urls(installer):
                host = urlsplit(url).hostname or ""
                with self.lock:
                    self.download.update(source=host, received=0)
                try:
                    self._fetch_file(url, target, installer)
                    return self._finish(version, target, host)
                except _Cancelled:
                    with self.lock:
                        self.download = {"state": "idle"}
                    return
                except (OSError, urllib.error.URLError, UpdateError) as exc:
                    problems.append(f"{host}：{exc}")
            raise UpdateError("所有下载地址都失败了，可以打开下载页手动下载。" + "；".join(problems[-2:]))
        except (OSError, UpdateError) as exc:
            with self.lock:
                self.download = {"state": "failed", "version": version, "error": str(exc)}

    def _fetch_file(self, url: str, target: Path, installer: dict):
        part = target.with_name(target.name + ".part")
        hasher, received = hashlib.sha256(), 0
        try:
            with _open(url, DOWNLOAD_TIMEOUT) as response, part.open("wb") as stream:
                while True:
                    if self.cancel.is_set():
                        raise _Cancelled
                    block = response.read(CHUNK)
                    if not block:
                        break
                    received += len(block)
                    if received > installer["size"]:
                        raise UpdateError("文件比发布时公布的大，已丢弃")
                    hasher.update(block)
                    stream.write(block)
                    with self.lock:
                        self.download["received"] = received
            if received != installer["size"] or hasher.hexdigest() != installer["sha256"]:
                raise UpdateError("文件指纹与发布时公布的不一致，已丢弃")
            part.replace(target)
        finally:
            part.unlink(missing_ok=True)

    def _finish(self, version: str, target: Path, source: str):
        with self.lock:
            self.download = {"state": "ready", "version": version, "source": source, "path": str(target)}

    def cancel_download(self) -> dict:
        self.cancel.set()
        with self.lock:
            if self.download["state"] != "downloading":
                self.download = {"state": "idle"}
        return self.status()

    def install(self) -> dict:
        with self.lock:
            latest = self.latest()
            if self.kind != "installer" or not _windows():
                raise UpdateError("只有 Windows 安装包版可以在程序内安装")
            if self.download.get("state") != "ready" or not latest or latest["version"] != self.download.get("version"):
                raise UpdateError("请先下载新版本")
            setup = Path(self.download["path"])
            # Check again right before running: the file sat on disk since the download.
            if _digest(setup) != latest["installer"]["sha256"]:
                self.download = {"state": "idle"}
                raise UpdateError("安装包已被改动，请重新下载")
            flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
            # /RELAUNCH=1 makes the installer reopen Circuit Drawer after a silent upgrade.
            subprocess.Popen([str(setup), "/SILENT", "/SP-", "/NORESTART", "/RELAUNCH=1"],
                             creationflags=flags, close_fds=True, cwd=str(setup.parent))
            self.download["state"] = "installing"
        # The installer waits on the application mutex, so this process must end.
        (self.on_install or _exit_soon)()
        return self.status()

    def open_folder(self) -> dict:
        folder = self.path.parent
        folder.mkdir(parents=True, exist_ok=True)
        if _windows():
            os.startfile(folder)  # noqa: S606 - the user's own settings folder
        return {"folder": str(folder)}

    # --- one entry point for the pages -------------------------------------------------
    def action(self, req: dict) -> dict:
        if not isinstance(req, dict):
            raise UpdateError("更新请求格式不正确")
        name = req.get("action")
        if name == "check":
            return self.check()
        if name == "settings":
            return self.update_settings(req.get("settings"))
        if name == "skip":
            return self.skip(req.get("version"))
        if name == "download":
            return self.start_download()
        if name == "cancel":
            return self.cancel_download()
        if name == "install":
            return self.install()
        if name == "open-folder":
            return self.open_folder()
        raise UpdateError("未知的更新操作")


class _Cancelled(Exception):
    pass


def _digest(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(CHUNK), b""):
            hasher.update(block)
    return hasher.hexdigest()


def _exit_soon(delay: float = 0.8):
    """Leave time for the HTTP answer to reach the page, then release the mutex."""
    timer = threading.Timer(delay, os._exit, (0,))
    timer.daemon = True
    timer.start()


_UPDATER: Updater | None = None
_UPDATER_LOCK = threading.Lock()


def updater() -> Updater:
    global _UPDATER
    with _UPDATER_LOCK:
        if _UPDATER is None:
            _UPDATER = Updater()
        return _UPDATER


class UpdateRoutes:
    """Shared by the circuit and control editor handlers (local page + settings token)."""

    def _get_update(self):
        self._settings_guard()
        tool = updater()
        tool.check_in_background()
        return {**tool.status(), "token": self.web_settings.token}

    def _update_post(self, req):
        self._settings_guard(write=True)
        return {**updater().action(req), "token": self.web_settings.token}

    def _update_route(self, req):
        try:
            self._json(self._update_post(req))
        except (ValueError, OSError) as exc:
            self._json({"error": str(exc)}, 400)
