"""Catalog of prebuilt third-party wheels (sageattention, flash-attn, ...): local folder plus the GitHub / Hugging Face
sources listed in wheel_sources.json, and the rules for which wheel fits a Python / torch / CUDA combination.
"""

from __future__ import annotations
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import unquote

import requests
from packaging.utils import canonicalize_name
from packaging.version import Version

HERE = Path(__file__).resolve().parent
SOURCES_PATH = HERE / "wheel_sources.json"


def tup(v: str) -> Tuple[int, ...]:
    return tuple(int(x) for x in v.split("."))

WHEEL_RE = re.compile(r"^(?P<name>[^-]+)-(?P<ver>[^-]+)(?:-\d[^-]*)?-(?P<py>[^-]+)-(?P<abi>[^-]+)-(?P<plat>[^-]+)\.whl$")


@dataclass
class Wheel:
    filename: str
    name: str
    version: str
    py: str
    abi: str
    plat: str
    cuda: Optional[Tuple[int, int]]
    torch: Optional[Tuple[int, ...]]
    torch_min: bool
    path: Optional[Path] = None
    url: Optional[str] = None

    def pep_version(self) -> Version:
        try:
            return Version(self.version.split("+")[0])
        except Exception:
            return Version("0")


def parse_wheel(filename: str, path: Optional[Path] = None, url: Optional[str] = None) -> Optional[Wheel]:
    fn = unquote(filename)
    if fn.endswith(".whl.whl"):
        fn = fn[:-4]
    m = WHEEL_RE.match(fn)
    if not m:
        return None
    ver = m["ver"]
    cu = re.search(r"cu(\d{2})(\d)", ver)
    tt = re.search(r"torch(\d+(?:\.\d+)*)", ver)
    torch = None
    if tt:
        s = tt[1] if "." in tt[1] else ".".join(tt[1]) if len(tt[1]) <= 3 else tt[1][0] + "." + tt[1][1:]
        torch = tup(s)
    return Wheel(fn, canonicalize_name(m["name"]), ver, m["py"], m["abi"], m["plat"],
                 (int(cu[1]), int(cu[2])) if cu else None, torch, "andhigher" in ver, path, url)


def scan_local(wheel_dir: Path) -> List[Wheel]:
    out = []
    for p in sorted(wheel_dir.glob("*.whl*")) if wheel_dir.is_dir() else []:
        w = parse_wheel(p.name, path=p)
        if w:
            out.append(w)
    return out


SCAN_CACHE: Dict[Tuple[str, str, str], Tuple[float, List[Wheel], List[str]]] = {}  # an hour of remote scans, so each audit / dialog does not hit GitHub and Hugging Face again


def scan_source(src: dict, max_age: int = 0) -> Tuple[List[Wheel], List[str]]:
    """Wheels of one GitHub / Hugging Face source and the .whl names whose filename could not be parsed.
    A scan younger than max_age seconds is reused; the result is always remembered."""
    key = (src["type"], src["repo"], src.get("path", ""))
    hit = SCAN_CACHE.get(key)
    if hit and time.time() - hit[0] < max_age:
        return hit[1], hit[2]
    wheels, unparsed = _scan_source(src)
    SCAN_CACHE[key] = (time.time(), wheels, unparsed)
    return wheels, unparsed


def _scan_source(src: dict) -> Tuple[List[Wheel], List[str]]:
    if src["type"] == "github":
        r = requests.get(f"https://api.github.com/repos/{src['repo']}/releases?per_page=100", timeout=30)
        r.raise_for_status()
        items = [(a["name"], a["browser_download_url"]) for rel in r.json() for a in rel.get("assets", [])]
    elif src["type"] == "hf":
        r = requests.get(f"https://huggingface.co/api/models/{src['repo']}/tree/main/{src.get('path', '')}?recursive=true", timeout=30)
        r.raise_for_status()
        items = [(Path(f["path"]).name, f"https://huggingface.co/{src['repo']}/resolve/main/{f['path']}") for f in r.json() if f["path"].endswith(".whl")]
    else:
        raise ValueError(f"unknown source type {src['type']}")
    wheels, unparsed = [], []
    for name, url in items:
        w = parse_wheel(name, url=url)
        if w:
            wheels.append(w)
        elif name.endswith(".whl"):
            unparsed.append(name)
    return wheels, unparsed


def scan_remote(sources: List[dict], status: Optional[List[dict]] = None) -> List[Wheel]:
    """status, when given, gets one entry per source: repo, ok, error / wheels / unparsed."""
    def scan(src: dict) -> tuple:
        try:
            return src, *scan_source(src, max_age=3600), ""
        except (requests.RequestException, KeyError, ValueError) as e:
            return src, [], [], str(e)

    out = []
    with ThreadPoolExecutor(max_workers=max(len(sources), 1)) as ex:
        for src, wheels, unparsed, error in ex.map(scan, sources):
            if error:
                print(f"  ! source {src.get('repo')} failed: {error}")
                if status is not None:
                    status.append({"repo": src.get("repo", ""), "ok": False, "error": error})
                continue
            out += wheels
            if status is not None:
                status.append({"repo": src["repo"], "ok": True, "wheels": len(wheels), "unparsed": len(unparsed)})
    return out


def listed_packages() -> List[str]:
    cfg = json.loads(SOURCES_PATH.read_text(encoding="utf-8")) if SOURCES_PATH.exists() else {}
    return [canonicalize_name(p) for p in cfg.get("packages", [])]


def load_catalog(remote: bool, status: Optional[List[dict]] = None) -> Tuple[List[Wheel], Path, List[str]]:
    cfg = json.loads(SOURCES_PATH.read_text(encoding="utf-8")) if SOURCES_PATH.exists() else {}
    wheel_dir = Path(cfg.get("wheel_dir") or HERE / "whl")
    wanted = [canonicalize_name(p) for p in cfg.get("packages", [])]
    catalog = scan_local(wheel_dir)
    if remote:
        have = {w.filename for w in catalog}
        catalog += [w for w in scan_remote(cfg.get("sources", []), status) if w.filename not in have]
    return [w for w in catalog if w.name in wanted], wheel_dir, wanted


def mismatch(w: Wheel, py: str, torch_mm: Tuple[int, int], cuda: Tuple[int, int]) -> str:
    """Why the wheel does not fit this Python / torch / CUDA, or "" when it does."""
    if w.plat not in ("win_amd64", "any"):
        return f"platform {w.plat}"
    pyv = py.replace(".", "")
    if w.py.startswith("cp"):
        if w.abi == "abi3":
            if int(pyv) < int(w.py[2:]):
                return f"needs Python {w.py}+"
        elif w.py != f"cp{pyv}":
            return f"built for Python {w.py}"
    if w.torch:
        want = ".".join(map(str, w.torch[:2]))
        if w.torch_min:
            if torch_mm < w.torch[:2]:
                return f"needs torch {want}+"
        elif w.torch[:2] != torch_mm:
            return f"built for torch {want}"
    if w.cuda and w.cuda != cuda and not (w.cuda[0] == cuda[0] and w.torch):
        return f"built for CUDA {w.cuda[0]}.{w.cuda[1]}"
    return ""


def match_quality(w: Wheel, py: str, torch_mm: Tuple[int, int], cuda: Tuple[int, int]) -> int:
    """0 = incompatible, 3 = exact tags, 2 = same CUDA major, 1 = untagged (unverified)."""
    if mismatch(w, py, torch_mm, cuda):
        return 0
    if w.cuda:
        return 3 if w.cuda == cuda else 2
    return 3 if w.torch else 1


def ranked_wheels(catalog: List[Wheel], name: str, py: str, torch_mm: Tuple[int, int], cuda: Tuple[int, int]) -> List[Wheel]:
    """Every wheel of one package that fits, best first: the order best_wheels picks from."""
    fits = [(match_quality(w, py, torch_mm, cuda), w) for w in catalog if w.name == name]
    return [w for q, w in sorted(((q, w) for q, w in fits if q), key=lambda x: (x[0], x[1].pep_version(), x[1].path is not None), reverse=True)]


def best_wheels(catalog: List[Wheel], wanted: List[str], py: str, torch_mm: Tuple[int, int], cuda: Tuple[int, int]) -> Dict[str, Tuple[Wheel, int]]:
    best: Dict[str, Tuple[Wheel, int]] = {}
    for w in catalog:
        q = match_quality(w, py, torch_mm, cuda)
        if not q:
            continue
        key = (q, w.pep_version(), w.path is not None)
        cur = best.get(w.name)
        if cur is None or key > (cur[1], cur[0].pep_version(), cur[0].path is not None):
            best[w.name] = (w, q)
    return best


def download_wheel(w: Wheel, wheel_dir: Path, log: Callable[[str], None] = print) -> Path:
    """Download into the wheel folder (written as .part first, so a broken download never looks like a wheel)."""
    wheel_dir.mkdir(parents=True, exist_ok=True)
    dest = wheel_dir / w.filename
    part = dest.with_name(dest.name + ".part")
    log(f"downloading {w.filename} from {w.url}")
    with requests.get(w.url, stream=True, timeout=60) as r:
        r.raise_for_status()
        total, done, shown = int(r.headers.get("content-length") or 0), 0, 0
        with open(part, "wb") as f:
            for chunk in r.iter_content(1 << 20):
                f.write(chunk)
                done += len(chunk)
                if total and done * 10 // total > shown:
                    shown = done * 10 // total
                    log(f"  {shown * 10}% of {total >> 20} MB")
    part.replace(dest)
    return dest
