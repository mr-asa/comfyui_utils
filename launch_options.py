"""Launch options of run_comfyui.bat: flags and environment variables, ticked for all venvs or for single ones.

Stored next to config.json in run_comfyui_flags_config.json: {"current": [names for all venvs], "venvs": {venv: [names]},
"presets": [{"name", "keys", "env": {NAME: value}, "comment"}]}. run_comfyui.ps1 reads and edits the same file."""

from __future__ import annotations
import json
import re
from pathlib import Path
from typing import Dict, List

import config_schema

FILE_NAME = "run_comfyui_flags_config.json"


def options_path(config_path: str) -> Path:
    return Path(config_path).with_name(FILE_NAME)


def read(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8-sig")) if path.is_file() else {}
    current = data.get("current") or []
    return {
        "current": [current] if isinstance(current, str) else current,
        "venvs": {v: [names] if isinstance(names, str) else names for v, names in (data.get("venvs") or {}).items()},
        "presets": [{"name": str(p.get("name", "")), "keys": str(p.get("keys", "")), "env": dict(p.get("env") or {}), "comment": str(p.get("comment", ""))}
                    for p in data.get("presets") or [] if isinstance(p, dict)],
    }


def write(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8-sig")  # Windows PowerShell needs the BOM


def parse_vars(text: str) -> Dict[str, str]:
    """"NAME=value; NAME2=value2" as a dict; a ";" inside a value (path lists) stays in it."""
    out = {}
    for item in re.split(r";\s*(?=[A-Za-z_]\w*=)", text):
        if not item.strip():
            continue
        found = re.fullmatch(r"\s*([A-Za-z_]\w*)=(.*)", item)
        if not found:
            raise ValueError(f"variables are written NAME=value: {item.strip()}")
        out[found[1]] = found[2].strip().rstrip(";")
    return out


def rows(path: Path) -> List[dict]:
    """One row per option as the GUI edits it: variables as text, "all" and "venvs" say where it is ticked."""
    data = read(path)
    return [{"name": p["name"], "keys": p["keys"], "env": "; ".join(f"{k}={v}" for k, v in p["env"].items()), "comment": p["comment"],
             "all": p["name"] in data["current"], "venvs": sorted(v for v, names in data["venvs"].items() if p["name"] in names)}
            for p in data["presets"]]


def save_rows(path: Path, options: List[dict], venvs: List[str]) -> None:
    names = [str(o["name"]).strip() for o in options]
    if len(set(names)) != len(names) or any(not n for n in names):
        raise ValueError("launch option names must be unique and not empty")
    ticked = {v: [n for n, o in zip(names, options) if v in o["venvs"] and not o["all"]] for v in venvs}
    data = {
        "current": [n for n, o in zip(names, options) if o["all"]],
        "venvs": {v: own for v, own in ticked.items() if own},
        "presets": [{"name": n, "keys": str(o["keys"]).strip(), "env": parse_vars(str(o["env"])), "comment": str(o["comment"]).strip()} for n, o in zip(names, options)],
    }
    if data != read(path):
        write(path, data)


def move_env_vars(config_path: str) -> None:
    """Variables that config.json used to hold become launch options, ticked where they applied."""
    cfg, _ = config_schema.load_v2(config_path)
    scopes = [("", cfg["defaults"]["env_vars"])] + [(name, entry["env_vars"]) for name, entry in cfg["environments"]["venvs"].items()]
    scopes = [(venv, env) for venv, env in scopes if env]
    if not scopes:
        return
    path = options_path(config_path)
    data = read(path)
    for venv, env in scopes:
        name = f"variables {venv}".strip()
        while any(p["name"] == name for p in data["presets"]):
            name += "_"
        data["presets"].append({"name": name, "keys": "", "env": dict(env), "comment": "moved from config.json"})
        (data["venvs"].setdefault(venv, []) if venv else data["current"]).append(name)
        env.clear()
    write(path, data)
    config_schema.save_v2(config_path, cfg)
