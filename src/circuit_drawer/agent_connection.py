"""Produce client-native commands for the installed stdio drawing service."""

import json
import os
import shlex
import sys
from importlib.util import find_spec
from pathlib import Path


def server_command(workspace: Path) -> list[str]:
    folder = workspace.resolve(strict=True)
    if not folder.is_dir():
        raise ValueError("请选择存放图纸的文件夹。")
    executable = Path(sys.executable)
    if getattr(sys, "frozen", False):
        command = [str(executable.with_name("circuit-drawer.exe")), "mcp"]
    else:
        if find_spec("mcp") is None:
            raise ValueError('请先在启动器使用的 Python 环境中安装绘图接口：python -m pip install -e ".[mcp]"')
        if executable.name.lower() == "pythonw.exe":
            executable = executable.with_name("python.exe")
        command = [str(executable), "-m", "circuit_drawer.mcp_server"]
    return [*command, "--workspace", str(folder)]


def session_command(command, *, unattended=False, blind=False, paper_library=None):
    """A blind connection never exports a previously selected catalog location."""
    result = list(command)
    if unattended:
        result.append("--unattended")
    if blind:
        result.append("--blind")
    elif paper_library:
        result.extend(("--paper-library", str(paper_library)))
    return result


def terminal_command(arguments: list[str]) -> str:
    if os.name != "nt":
        return shlex.join(arguments)
    # PowerShell treats curly single quotes as delimiters too.
    def quote(value):
        return "'" + "".join("'" + c if c in "'‘’‚‛" else c for c in value) + "'"
    return "& " + " ".join(quote(value) for value in arguments)


def codex_command(command: list[str]) -> str:
    return terminal_command(["codex", "mcp", "add", "circuit_drawer", "--", *command])


def harness_command(command: list[str], patch_path: Path) -> str:
    plugin = {"id": "mcp-circuit-drawer", "name": "@deepseek-ai/dsh-mcp-client",
              "config": {"serverName": "circuit_drawer", "transport": "stdio",
                         "command": command[0], "args": command[1:]}}
    # JSON is also a YAML patch list. Preserve the user's other profile plugins.
    content = json.dumps([{"insert": [plugin]}], ensure_ascii=False, indent=2) + "\n"
    try:
        with patch_path.open("x", encoding="utf-8") as stream:
            stream.write(content)
    except FileExistsError:
        if patch_path.read_text(encoding="utf-8-sig") != content:
            raise ValueError("此文件已有其他配置，请选择新文件名。") from None
    return terminal_command(["dsh", "web", "--patch", str(patch_path.resolve())])
