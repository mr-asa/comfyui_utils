"""Model files on disk: which of the files a workflow names are here, without a running ComfyUI."""

from __future__ import annotations
import os
import re
from pathlib import Path
from typing import Dict, Iterable, List

import yaml

from .parse import MODEL_FILE_RE

QUANT_TOKENS = {"fp4", "fp8", "fp16", "fp32", "bf16", "f16", "f32", "nf4", "nvfp4", "mxfp4", "int4", "int8", "fn", "fnuz",
                "scaled", "convrot", "gptq", "awq", "svdq", "svdquant", "nunchaku", "gguf"}
SHOWN = 5  # paths listed for one wanted name


def model_dirs(comfy_root: str) -> List[str]:
    """The models folder of ComfyUI and every folder its extra_model_paths.yaml adds."""
    out = [os.path.join(comfy_root, "models")]
    extra = Path(comfy_root, "extra_model_paths.yaml")
    sections = yaml.safe_load(extra.read_text(encoding="utf-8")) if extra.is_file() else None
    for section in (sections or {}).values():
        if not isinstance(section, dict):
            continue
        base = os.path.join(comfy_root, os.path.expandvars(os.path.expanduser(str(section.get("base_path") or ""))))
        for kind, value in section.items():
            if kind not in ("base_path", "is_default", "custom_nodes"):
                out += [os.path.normpath(os.path.join(base, line.strip())) for line in str(value).split("\n") if line.strip()]
    return out


def base_name(name: str) -> str:
    return name.replace("\\", "/").rsplit("/", 1)[-1].lower()


def _same_format(name: str) -> str:
    return re.sub(r"\.sft$", ".safetensors", base_name(name))  # .sft is the short extension for safetensors


def quant_key(name: str) -> str:
    """The file name without folder, extension and quantization / precision words; variants like "turbo" stay."""
    kept, after_q = [], False
    for t in filter(None, re.split(r"[-_. ]+", MODEL_FILE_RE.sub("", base_name(name)))):
        if re.fullmatch(r"i?q\d+", t):
            after_q = True
            continue
        if after_q and re.fullmatch(r"k|m|s|l|xs|xxs|\d", t):  # the K_M / _0 part of Q4_K_M, Q8_0
            continue
        after_q = False
        if t not in QUANT_TOKENS and not re.fullmatch(r"e\dm\d(fnuz|fn)?|w\d+a\d+", t):
            kept.append(t)
    return "_".join(kept)


def index_models(dirs: List[str]) -> dict:
    """{"name": {file name: [paths]}, "quant": {quant_key: [paths]}, "word": {word: {quant_key}}} of the model files in `dirs`."""
    index: dict = {"name": {}, "quant": {}, "word": {}}
    seen: set = set()  # folders listed twice, directly or through links, and link loops
    for top in dirs:
        for folder, subdirs, files in os.walk(top, followlinks=True):
            real = os.path.normcase(os.path.realpath(folder))
            if real in seen:
                subdirs[:] = []
                continue
            seen.add(real)
            for f in files:
                if not MODEL_FILE_RE.search(f):
                    continue
                path, key = os.path.join(folder, f), quant_key(f)
                index["name"].setdefault(_same_format(f), []).append(path)
                index["quant"].setdefault(key, []).append(path)
                for word in key.split("_"):
                    index["word"].setdefault(word, set()).add(key)
    return index


def _find(name: str, index: dict) -> dict:
    paths = index["name"].get(_same_format(name))
    if paths:
        return {"state": "have", "hint": "on disk", "files": paths}
    key = quant_key(name)
    if len(key) >= 3 and key in index["quant"]:
        return {"state": "similar", "hint": "another format or quantization of it is on disk", "files": index["quant"][key]}
    want = set(key.split("_")) - {""}
    scored = []
    for other in set().union(*(index["word"].get(w, set()) for w in want)):
        have = set(other.split("_")) - {""}
        shared = want & have
        score = len(shared) / max(len(want), len(have), 1)
        if score >= 0.7 and sum(not w.isdigit() for w in shared) >= 2:
            scored.append((-score, other))
    if scored:
        return {"state": "similar", "hint": "possibly related files are on disk", "files": [p for _, k in sorted(scored)[:3] for p in index["quant"][k]]}
    return {}


def locate(names: Iterable[str], index: dict) -> Dict[str, dict]:
    """{file name in lower case: {"state": "have" | "similar", "hint", "files"}}; names with nothing like them are left out."""
    out = {}
    for name in {base_name(n) for n in names}:
        found = _find(name, index)
        if found:
            out[name] = {**found, "files": found["files"][:SHOWN]}
    return out
