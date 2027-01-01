"""Find external tools in explicit settings, the Windows bundle, or PATH."""

from __future__ import annotations

from collections.abc import Iterator
import hashlib
import os
from pathlib import Path
import shutil
import stat
import string
import subprocess
import sys
import tempfile

# Bundled MiKTeX tools run offline using the pinned DLLs and portable configuration.
POPPLER_OFFLINE_FLAGS = ("--miktex-disable-installer", "--miktex-disable-maintenance", "--miktex-disable-diagnose")

_TOOLS = {
    "pdflatex": ("tex/bin/windows", ("pdflatex",)),
    "xelatex": ("tex/bin/windows", ("xelatex",)),
    "pdftocairo": ("poppler/bin", ("pdftocairo",)),
    "pdffonts": ("poppler/bin", ("pdffonts",)),
    "pdfinfo": ("poppler/bin", ("pdfinfo",)),
    "ngspice": ("ngspice/bin", ("ngspice_con", "ngspice")),
}
# TeX's path library (kpathsea) and MiKTeX read { } , ; $ ! ~ in a folder name as
# search-path syntax: a runtime unpacked to ".../{app}/runtime" is looked up as
# ".../app/runtime" and pdflatex cannot find its own files. The bundled engines
# also need ASCII. Paths made only of these characters reach them unchanged.
_PLAIN_CHARACTERS = frozenset(string.ascii_letters + string.digits + " ._-()/\\:")
# Tools that look up their own files next to the executable.
_PATH_SENSITIVE = ("tex/", "poppler/")
_verified_windows_folders: dict[Path, os.stat_result] = {}


def plain_path(path: str | Path) -> bool:
    return all(character in _PLAIN_CHARACTERS for character in str(path))


def _digest(path: str | Path) -> str:
    return hashlib.sha256(os.path.normcase(os.path.abspath(path)).encode("utf-8", "surrogatepass")).hexdigest()[:12]


def _user_data() -> Path:
    return Path(os.environ.get("LOCALAPPDATA", str(Path.home() / ".config")))


def _private_fallback(folder: Path) -> Path:
    """Reserve a per-user folder before trusting DLL links or TeX files under a shared location."""
    if os.name == "nt":
        previous = _verified_windows_folders.get(folder)
        if previous is not None:
            try:
                if os.path.samestat(previous, folder.lstat()):
                    return folder
            except FileNotFoundError:
                pass
        # This also runs before _ctypes can load from a semicolon-containing frozen installation.
        powershell = Path(os.environ.get("SystemRoot", "C:/Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        script = """
$ErrorActionPreference = 'Stop'
$sid = [Security.Principal.WindowsIdentity]::GetCurrent().User
$acl = [Security.AccessControl.DirectorySecurity]::new()
$acl.SetSecurityDescriptorSddlForm('O:' + $sid.Value + 'D:P(A;OICI;FA;;;' + $sid.Value + ')')
$dir = [IO.Directory]::CreateDirectory($env:CIRCUIT_DRAWER_PRIVATE_DIR, $acl)
if ($dir.Attributes -band [IO.FileAttributes]::ReparsePoint) { exit 1 }
$actual = $dir.GetAccessControl()
$access = [Security.AccessControl.AccessControlSections]::Access
if ($actual.GetOwner([Security.Principal.SecurityIdentifier]) -ne $sid -or
    $actual.GetSecurityDescriptorSddlForm($access) -ne $acl.GetSecurityDescriptorSddlForm($access)) { exit 1 }
"""
        subprocess.run([str(powershell), "-NoProfile", "-NonInteractive", "-Command", script],
                       env=dict(os.environ, CIRCUIT_DRAWER_PRIVATE_DIR=str(folder)), timeout=10, check=True,
                       capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
        _verified_windows_folders[folder] = folder.lstat()
    else:
        folder.mkdir(mode=0o700, exist_ok=True)
        info = folder.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise PermissionError(folder)
    return folder


def _plain_bases() -> Iterator[Path]:
    user = _user_data()
    own = user / "CircuitDrawer"
    if own.is_absolute() and plain_path(own):
        yield own
    parents = [Path(tempfile.gettempdir())]
    if os.name == "nt":
        parents.extend(Path(os.environ[key]) for key in ("ProgramData", "PUBLIC") if os.environ.get(key))
    for parent in parents:
        if parent.is_absolute() and plain_path(parent):
            try:
                yield _private_fallback(parent / ("CircuitDrawer-" + _digest(user)))
            except (OSError, subprocess.SubprocessError):
                continue


def _same_folder(first: Path, second: Path) -> bool:
    try:
        return os.path.normcase(os.path.realpath(first)) == os.path.normcase(os.path.realpath(second))
    except OSError:
        return False


def _make_link(target: Path, link: Path) -> None:
    if os.name == "nt":
        try:
            from _winapi import CreateJunction
        except ImportError:
            pass
        else:
            CreateJunction(str(target), str(link))
            return
    os.symlink(target, link, target_is_directory=True)


def tool_root(root: Path) -> Path:
    """The runtime folder as the TeX and PDF tools should see it: itself when its
    path is plain, otherwise a link (Windows junction) to it from a plain folder."""
    if plain_path(root):
        return root
    name = "runtime-" + _digest(root)
    for base in _plain_bases():
        link = base / "links" / name
        try:
            if os.path.lexists(link):
                if _same_folder(link, root):
                    return link
                if link.is_symlink():
                    link.unlink()
                elif os.name == "nt" and link.lstat().st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT:
                    link.rmdir()  # Remove only the stale junction.
                else:
                    continue
            link.parent.mkdir(parents=True, exist_ok=True)
            _make_link(root, link)
        except OSError:
            # Another Circuit Drawer may have made the same link a moment ago.
            pass
        if os.path.lexists(link) and _same_folder(link, root):
            return link
    return root


def _cache(*parts: str) -> Path:
    own = _user_data() / "CircuitDrawer"
    for base in _plain_bases():
        target = base.joinpath("runtime-cache", *parts)
        try:
            target.mkdir(parents=True, exist_ok=True)
            return target
        except OSError:
            continue
    target = own.joinpath("runtime-cache", *parts)
    target.mkdir(parents=True, exist_ok=True)
    return target


def path_problem(root: Path | None = None) -> str | None:
    """A message for the user when the runtime sits in a folder its TeX tools misread."""
    root = root or runtime_root()
    if root is None or plain_path(root) or tool_root(root) != root:
        return None
    return (f"Circuit Drawer 所在文件夹 {root} 含有中文或 {{ }} , ; $ 等符号，随包 LaTeX 无法使用，"
            "也未能在纯英文目录下建立替代链接。请把程序装到只含英文字母、数字和空格的目录"
            "（例如默认的 Programs\\Circuit Drawer）。")


def runtime_root() -> Path | None:
    override = os.environ.get("CIRCUIT_DRAWER_RUNTIME")
    if override:
        return Path(override).resolve()
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent / "runtime"
    return None


def find_tool(name: str, explicit: str | Path | None = None) -> str | None:
    """An invalid explicit setting stays invalid so a typo cannot switch engines."""
    if explicit:
        found = shutil.which(str(explicit))
        return str(Path(found).absolute()) if found else None
    directory, names = _TOOLS[name]
    root = runtime_root()
    if root is not None and directory.startswith(_PATH_SENSITIVE):
        root = tool_root(root)
    candidates = [str(root / directory / f"{item}.exe") for item in names] if root else []
    for candidate in [*candidates, *names]:
        found = shutil.which(candidate)
        if found:
            # TeX Live selects the format from the executable's symlink name.
            return str(Path(found).absolute())
    return None


def latex_environment(executable: str) -> dict[str, str] | None:
    """Keep bundled TeX caches writable and independent of host TeX settings."""
    root = runtime_root()
    if root is None or Path(executable).resolve() != (root / "tex/bin/windows/pdflatex.exe").resolve():
        return None
    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith(("TEX", "MIKTEX", "MKTEX", "KPSE"))}
    for variable, directory in (("TEXMFVAR", "var"), ("TEXMFCONFIG", "config"), ("TEXMFHOME", "home")):
        env[variable] = _cache("tex", directory).as_posix()
    if not plain_path(root):
        # pdfTeX derives its tree from its own folder, which it would misread;
        # name the tree through the plain link instead.
        tex = tool_root(root) / "tex"
        env.update(TEXMFCNF=os.pathsep.join([tex.as_posix(), (tex / "texmf-dist/web2c").as_posix()]),
                   TEXMFROOT=tex.as_posix(), TEXMFLOCAL=(tex.parent / "texmf-local").as_posix())
    # Formats, font metrics and bitmaps are supplied by the offline bundle.
    env.update(MKTEXFMT="0", MKTEXTFM="0", MKTEXPK="0")
    return env


def poppler_environment(executable: str) -> dict[str, str] | None:
    """Isolate the bundled MiKTeX converter from host configuration and caches."""
    root = runtime_root()
    if root is None or Path(executable).resolve().parent != (root / "poppler/bin").resolve():
        return None
    root = tool_root(root)
    cache = _cache("poppler")
    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith(("TEX", "MIKTEX", "MKTEX", "KPSE"))}
    startup = str(root / "poppler/miktex/config/miktexstartup.ini")
    env.update(MIKTEX_COMMONSTARTUPFILE=startup, MIKTEX_USERSTARTUPFILE=startup,
               MIKTEX_COMMONINSTALL=str(root / "poppler"), MIKTEX_USERINSTALL=str(root / "poppler"),
               MIKTEX_COMMONCONFIG=str(cache), MIKTEX_USERCONFIG=str(cache),
               MIKTEX_COMMONDATA=str(cache), MIKTEX_USERDATA=str(cache))
    return env


def ngspice_environment(executable: str) -> dict[str, str] | None:
    """Keep ngspice's narrow-character temporary filename relative to its run directory."""
    root = runtime_root()
    if root is None or Path(executable).resolve().parent != (root / "ngspice/bin").resolve():
        return None
    env = dict(os.environ)
    # ngspice 47 falls back to HOME/USERPROFILE when the Windows CRT tmpfile fails.
    env.pop("HOME", None)
    env["USERPROFILE"] = "."
    return env
