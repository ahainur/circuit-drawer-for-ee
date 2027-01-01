"""Combine trusted stdio definitions for an ordinary drawing project, without starting servers."""

import argparse
from copy import deepcopy
import json
from pathlib import Path

_WINDOWS_VARS = (
    "PATH SYSTEMROOT WINDIR SYSTEMDRIVE USERPROFILE HOMEDRIVE HOMEPATH COMSPEC PATHEXT "
    "USERNAME PROGRAMDATA PROGRAMFILES PROGRAMFILES(X86) PROGRAMW6432 PROCESSOR_ARCHITECTURE "
    "COMPUTERNAME COMMONPROGRAMFILES COMMONPROGRAMFILES(X86) COMMONPROGRAMW6432 "
    "NUMBER_OF_PROCESSORS OS PUBLIC"
).split()


def _servers(profile, allowed):
    servers = deepcopy(profile["mcpServers"])
    if not isinstance(servers, dict) or not servers or not set(servers) <= allowed:
        raise ValueError("Unexpected or missing server in this profile")
    for name, entry in servers.items():
        if not isinstance(entry, dict) or set(entry) - {"command", "args", "env", "type"}:
            raise ValueError(f"{name}: expected a plain stdio definition")
        command = entry.get("command")
        args = entry.setdefault("args", [])
        env = entry.get("env", {})
        if (entry.get("type", "stdio") != "stdio" or not isinstance(command, str)
                or not command.strip() or not isinstance(args, list)
                or not all(isinstance(a, str) for a in args) or not isinstance(env, dict)
                or not all(isinstance(v, str) for v in env.values())):
            raise ValueError(f"{name}: invalid stdio command, arguments or environment")
    return servers


def _without_options(args, flags):
    """Remove all previous bindings before adding the chosen folder and launch mode."""
    result = []
    i = 0
    while i < len(args):
        arg = args[i]
        i += 1
        key, sep, _ = arg.partition("=")
        if key == "--":
            raise ValueError("Unexpected end of options")
        if key not in flags and ("-" + key) not in flags:
            result.append(arg)
        elif not sep and key.lstrip("-") == "initialize-matlab-on-startup":
            if i < len(args) and args[i].lower() in {"true", "false", "1", "0"}:
                i += 1
        elif not sep:
            if i >= len(args) or args[i].startswith("-"):
                raise ValueError(f"{key} is missing a value")
            i += 1
    return result


def _ordinary_folder(workspace):
    folder = Path(workspace).resolve(strict=True)
    if not folder.is_dir() or "blind-runs" in (s.casefold() for s in folder.parts):
        raise ValueError("Choose an ordinary project directory")
    return folder


def compose(base, providers, workspace):
    folder = _ordinary_folder(workspace)
    servers = _servers(base, {"circuit_drawer"})
    ee = servers["circuit_drawer"]
    if any(a.startswith("--") and "--blind".startswith(a.partition("=")[0])
           for a in ee["args"]):
        raise ValueError("Never attach external providers to a blind profile")
    if any(a.startswith("--w") and a.partition("=")[0] != "--workspace" for a in ee["args"]):
        raise ValueError("Use the complete --workspace option")
    ee["args"] = _without_options(ee["args"], {"--workspace"}) + ["--workspace", str(folder)]
    servers.update(_servers(providers, {"matlab", "visio"}))
    if "matlab" in servers:
        matlab = servers["matlab"]
        flags = {"--initial-working-folder": str(folder), "--matlab-session-mode": "new",
                 "--initialize-matlab-on-startup": "false"}
        matlab["args"] = _without_options(matlab["args"], flags) + [
            f"{k}={v}" for k, v in flags.items()
        ]
    if "visio" in servers:
        env = servers["visio"].setdefault("env", {})
        for k in list(env):
            if k.upper() in {"VISIO_MCP_ROOT", "VISIO_APP_VISIBLE"}:
                del env[k]
        env.update(VISIO_MCP_ROOT=str(folder), VISIO_APP_VISIBLE="0")
    return {"mcpServers": servers}


def codex_config(profile, workspace):
    """TOML for a fresh project configuration. No user profile or credentials are read."""
    folder = _ordinary_folder(workspace)
    lines = []
    for name, server in profile["mcpServers"].items():
        lines.append(f"[mcp_servers.{name}]")
        fields = dict(command=server["command"], args=server["args"],
                      cwd=str(folder),
                      startup_timeout_sec=90, tool_timeout_sec=300)
        if name != "circuit_drawer":
            fields["env_vars"] = _WINDOWS_VARS
        for key, value in fields.items():
            lines.append(f"{key} = {json.dumps(value, ensure_ascii=False)}")
        if server.get("env"):
            lines.append(f"[mcp_servers.{name}.env]")
            lines.extend(f"{json.dumps(k)} = {json.dumps(v, ensure_ascii=False)}"
                         for k, v in server["env"].items())
        lines.append("")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ("base", "providers", "workspace", "output"):
        parser.add_argument("--" + option, type=Path, required=True)
    parser.add_argument("--codex", action="store_true", help="Write project TOML instead of JSON")
    args = parser.parse_args()
    try:
        # The client's config directory can differ from the drawing directory.
        _ordinary_folder(args.output.parent)
        profile = compose(*(json.loads(p.read_text(encoding="utf-8-sig"))
                            for p in (args.base, args.providers)), args.workspace)
        text = (codex_config(profile, args.workspace) if args.codex
                else json.dumps(profile, indent=2, ensure_ascii=False) + "\n")
        with args.output.open("x", encoding="utf-8") as stream:
            stream.write(text)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
