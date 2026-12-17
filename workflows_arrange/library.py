"""A workflows folder: scan, duplicates, node packs, suggested places, moves, imports, deletions and their undo. Nothing here prints or prompts."""

from __future__ import annotations
import base64
import difflib
import hashlib
import io
import json
import os
import re
import shutil
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Callable, Dict, List, Optional

from PIL import Image

from .parse import IMAGE_SUFFIXES, MODEL_FILE_RE, RULES, file_graph, TASKS, UNKNOWN, family_of_file, load_nodes, name_words, pack_key, parse_file, read_workflow, signature

JOURNAL_PREFIX = "workflow_moves_"
SUFFIXES = (".json",) + IMAGE_SUFFIXES
LEARNED = "same model as "  # family_source of a family taken over from a workflow where it was set by hand
DOWNLOADS = ""  # realpath of the folder the workflow sources are synced into (the caller sets it): not part of the library


def is_protected(rel: str) -> bool:
    """Folders that are never reorganized: "_x" ones."""
    return any(p.startswith("_") for p in rel.split("/")[:-1])


def is_download(path: str) -> bool:
    return bool(DOWNLOADS) and os.path.join(os.path.realpath(path), "").lower().startswith(os.path.join(DOWNLOADS, "").lower())


def is_locked(root: str, rel: str) -> bool:
    """Protected where it is listed, a link that leads into a protected or downloaded folder, or a "_x.json" file (kept for the system)."""
    base = os.path.join(os.path.realpath(root), "")
    real = os.path.realpath(os.path.join(root, rel))
    inner = real[len(base):].replace(os.sep, "/") if real.lower().startswith(base.lower()) else ""
    return is_protected(rel) or is_protected(inner) or is_download(os.path.join(root, rel)) or rel.rpartition("/")[2].startswith("_")


def list_files(root: str) -> List[str]:
    """Workflow candidates as "/" separated paths relative to root, links included."""
    out: List[str] = []
    for folder, dirs, files in os.walk(root):
        up, real = folder, os.path.realpath(folder)
        while len(up) > len(root):
            up = os.path.dirname(up)
            if os.path.realpath(up) == real:  # a link back to one of its own parents
                dirs[:] = files[:] = []
                break
        dirs[:] = [d for d in dirs if not d.startswith(".") and os.path.realpath(os.path.join(folder, d)).lower() != DOWNLOADS.lower()]
        rel = os.path.relpath(folder, root)
        out += [f if rel == "." else f"{rel}/{f}".replace(os.sep, "/") for f in files if f.lower().endswith(SUFFIXES) and not f.startswith(".")]
    return sorted(out, key=str.lower)


def suggest_dir(row: dict) -> str:
    """"<family>[/<generation>]/<folder>" (or the multi-model folder), "techniques/<task>"; "" when the family or task is unclear."""
    if row["error"] or not row["families"] or row["task"] == UNKNOWN:
        return ""
    single = len(row["used_families"]) == 1 and len(row["families"]) < RULES["multi_families"]
    top = row["used_families"][0] if single else RULES["multi_model_dir"]
    if top == RULES["technique_dir"]:
        return f"{top}/{row['task']}"
    if single and row["generation"]:
        top = f"{top}/{row['generation']}"
    folders = RULES["folders"]
    return f"{top}/{folders.get(row['domain']) or folders.get(row['task']) or RULES['default_folder']}"


def _parse(path: str, pick: Optional[dict], cache: Optional[dict]) -> dict:
    """parse_file; with a `cache` a file is read again only when its date, size or pick changed."""
    if cache is None:
        return parse_file(path, pick)
    try:
        stat = os.stat(path)
    except OSError:
        return parse_file(path, pick)
    stamp = (stat.st_mtime_ns, stat.st_size, tuple(sorted((pick or {}).items())))
    hit = cache.get(path)
    if not hit or hit[0] != stamp:
        hit = cache[path] = (stamp, parse_file(path, pick))
    return {**hit[1], "pack_repos": dict(hit[1]["pack_repos"])}  # callers write into their rows


def read_row(root: str, rel: str, pick: Optional[dict] = None, own: bool = True, cache: Optional[dict] = None) -> dict:
    """`own` = a file of the library, where protected folders count; files of an import folder are all free."""
    row = _parse(os.path.join(root, rel), pick, cache)
    row["path"] = rel
    row["dir"] = rel.rpartition("/")[0]
    row["locked"] = own and is_locked(root, rel)
    if own and not row["error"]:  # what is kept in these folders was put there by hand
        parts = rel.lower().split("/")[:-1]
        top = parts[0] if parts else ""
        if top == RULES["technique_dir"] or (top == RULES["multi_model_dir"] and not row["families"]):
            row.update(families=[top], used_families=[top], family_source="folder")
        if top == RULES["technique_dir"] and len(parts) > 1 and parts[1] in TASKS:
            row["task"] = parts[1]
    row["suggested"] = "" if row["locked"] else suggest_dir(row)
    return row


def find_duplicates(rows: List[dict]) -> List[dict]:
    """Groups of identical graphs ("exact"), then of near-identical ones that load the same models ("similar")."""
    by_hash: Dict[str, List[dict]] = {}
    for r in rows:
        if r["hash"] and not r.get("alias"):
            by_hash.setdefault(r["hash"], []).append(r)
    groups = [{"kind": "exact", "paths": [r["path"] for r in g]} for g in by_hash.values() if len(g) > 1]
    by_models: Dict[tuple, List[dict]] = {}
    for g in by_hash.values():
        r = min(g, key=lambda r: r["locked"])  # the search can leave protected files out: a free copy stands for the graph
        by_models.setdefault(tuple(m["file"].lower() for m in r["models"] if m["kind"] == "diffusion"), []).append(r)
    limit = RULES["duplicate_similarity"]
    for bucket in by_models.values():
        bucket.sort(key=lambda r: r["num_nodes"])
        used: set = set()
        for i, a in enumerate(bucket):
            if a["path"] in used:
                continue
            group = [a["path"]]
            for b in bucket[i + 1:]:
                if a["num_nodes"] < limit * b["num_nodes"]:
                    break
                keys = a["node_types"].keys() | b["node_types"].keys()
                common = sum(min(a["node_types"].get(k, 0), b["node_types"].get(k, 0)) for k in keys)
                total = sum(max(a["node_types"].get(k, 0), b["node_types"].get(k, 0)) for k in keys)
                if b["path"] not in used and total and common / total >= limit:
                    group.append(b["path"])
            if len(group) > 1:
                used.update(group)
                groups.append({"kind": "similar", "paths": group})
    return groups


def original_names(root: str, journal_dir: Path) -> Dict[str, str]:
    """{path as it is now: the file name it had before this tool first moved it}, replayed from the move journals."""
    names: Dict[str, str] = {}
    for journal in sorted(journal_dir.glob(JOURNAL_PREFIX + "*.json")):
        data = json.loads(journal.read_text(encoding="utf-8"))
        if os.path.normcase(data["root"]) != os.path.normcase(root):
            continue
        for m in data["moves"]:
            names[m["to"]] = names.pop(m["from"], m["from"].rpartition("/")[2])
    return names


def _name_parts(stem: str) -> tuple:
    """(task, middle, complexity tag) of "t2i_words_L2"; a name pattern goes around the middle, the other two stay first and last."""
    return re.fullmatch(rf"((?:(?:{'|'.join(TASKS)})_)?)(.+?)((?:_L[1-5](?:_\d+)*)?)", stem).groups()


def _wrap(stem: str, pattern: str) -> str:
    task, middle, level = _name_parts(stem)
    return task + pattern.replace("{NAME}", middle) + level


def _unwrap(stem: str, pattern: str) -> str:
    """The name without what a name pattern ("AXXX_{NAME}") adds, so that it is never added twice."""
    before, _, after = pattern.partition("{NAME}")
    task, middle, level = _name_parts(stem)
    found = re.fullmatch(f"{re.escape(before)}(.+?){re.escape(after)}", middle, re.I) if pattern else None
    return task + found[1] + level if found else stem


def _author_words(row: dict) -> List[str]:
    """The words of the name the author gave; [] for names that say nothing and for <task>_<one word>_L<n>, as this tool used to name by the model."""
    stem = _unwrap(Path(row.get("original") or row["name"]).stem, row["name_pattern"])
    if re.fullmatch(rf"(?:{'|'.join(TASKS)})_[^-]*_L[1-5](_\d+)?", stem):
        return []
    stem = re.sub(r"(_\d+)+_?$|\(\d+\)$", "", stem)  # counters of copies and of saved pictures
    return [w for w in name_words(stem, row["families"], row["task"]) if not w.isdigit()][:6]


def _rare_words(row: dict, used: Counter, files: int) -> List[str]:
    """For a workflow with no features: its custom nodes that hardly another one of the target folder has."""
    rare = sorted((t for t in row["node_types"] if t not in row["core"] and t != "subgraph" and (files < 3 or used[t] < 3)), key=lambda t: (used[t], t.lower()))
    words = ("-".join(name_words(re.sub(r"(?<=[a-z0-9])(?=[A-Z][a-z])", " ", t), row["families"], row["task"])[:3]) for t in rare)
    return list(dict.fromkeys(w for w in words if w))[:2]


def plan_targets(dest: str, rows: List[dict], importing: bool = False) -> None:
    """Where each movable file would go inside `dest`, keeping its name ("target") or renamed ("target_renamed"); "" = nowhere.
    Existing files are never overwritten and two files never get the same target: the name gets a two digit number."""
    folders: Dict[str, List[dict]] = {}
    for row in rows:
        folders.setdefault(row["suggested"], []).append(row)
    shared = {folder: set.intersection(*(set(r["features"]) for r in found)) for folder, found in folders.items() if len(found) > 1}  # what all of a folder has says nothing
    for folder, found in folders.items():
        used = Counter(t for r in found for t in r["node_types"])
        for row in found:
            row["rare"] = _rare_words(row, used, len(found)) if folder and not row["features"] else []
    for key, rename in (("target", False), ("target_renamed", True)):
        taken: set = set()
        for row in rows:
            row[key] = ""
            if row["status"] not in ("move", "new", "ok") or (row["status"] == "ok" and not rename and not row["name_pattern"]):
                continue
            version = f"_v{row['version']}" if row["version"] else ""
            if rename:
                words = _author_words(row) or [f for f in row["features"] if f not in shared.get(row["suggested"], ())][:3] or row["rare"]
                if row["family_source"] == "api nodes":  # one folder for all cloud services: the name starts with the one that is called
                    services = dict(RULES["api_nodes"])
                    words = [row["features"][0].replace("_", "-"), *(w for w in _author_words(row)  # other model and service names would contradict it
                             if w not in services and not family_of_file(w) and not any(re.search(p, w, re.I) for p in services.values()))]
                stem = f"{row['task']}_{'-'.join(list(dict.fromkeys('-'.join(words).split('-')))[:6]) or 'basic'}{version}_L{row['complexity']}"
            else:
                stem = _unwrap(Path(row["name"]).stem, row["name_pattern"])
            if row["name_pattern"]:
                stem = _wrap(stem, row["name_pattern"])
            own = None if importing or row["image"] else row["path"].lower()  # a file moved inside dest may keep its own place
            target, n = f"{row['suggested']}/{stem}.json", 1
            while target.lower() != own and (target.lower() in taken or os.path.exists(os.path.join(dest, target))):
                n += 1
                target = f"{row['suggested']}/{stem}_{n:02d}.json"
            if target.lower() != own:  # a difference in letter case only is the same place on Windows
                taken.add(target.lower())
                row[key] = target


def base_model(row: dict) -> str:
    """The only base model a workflow runs, without folder and precision ("ace_music_v1_flash"); "" when it runs none or several."""
    keys = {"_".join(w for w in re.split(r"[-_. ]+", m["file"].rsplit("/", 1)[-1].rsplit(".", 1)[0].lower()) if not re.fullmatch(RULES["precision_words"], w))
            for m in row["models"] if m["kind"] == "diffusion" and m["active"]}
    return keys.pop() if len(keys) == 1 else ""


def learn_families(rows: List[dict], teachers: List[dict]) -> None:
    """A row without a family gets the one set by hand for its base model, in `rows` or in `teachers`; none when the hand picks disagree."""
    taught: Dict[str, Dict[str, str]] = {}
    for row in [*teachers, *rows]:
        if row["family_source"] == "set by hand" and row["families"][0] not in (RULES["technique_dir"], RULES["multi_model_dir"]) and base_model(row):
            taught.setdefault(base_model(row), {}).setdefault(row["families"][0], row["name"])
    for row in rows:
        if row["families"] and not row["family_source"].startswith(LEARNED):
            continue
        found = taught.get(base_model(row), {})
        family, name = next(iter(found.items())) if len(found) == 1 else ("", "")
        families = [family] if family else []
        row.update(families=families, used_families=families, family_source=LEARNED + name if family else "")
        row["suggested"] = "" if row["locked"] else suggest_dir(row)


def settle(root: str, rows: List[dict], dest: str = "", known: Optional[Dict[str, str]] = None, teachers: List[dict] = []) -> None:
    """Status and new place of every row. With `dest` the rows are an import folder, `known` the graphs `dest` already has and `teachers` its rows.
    "twin" names the file that holds the same graph: {"path", "dest": it lies in `dest`, not among the rows}."""
    learn_families(rows, teachers)
    seen: set = set()  # a file listed twice through links counts once; the copy in one's own folders is the main one
    known, here = known or {}, {}
    for row in sorted(rows, key=lambda r: (r["locked"], r["image"])):  # JSON before images that carry the same graph
        real = os.path.normcase(os.path.realpath(os.path.join(root, row["path"])))
        graph = row["hash"]
        have = bool(graph) and (graph in known or graph in here)
        row["alias"] = real in seen or (row["image"] and have)
        seen.add(real)
        row["twin"] = {"path": known.get(graph) or here[graph], "dest": graph in known} if have else None
        if graph:
            here.setdefault(graph, row["path"])
        if row["locked"]:
            row["status"] = "protected"  # readable or not: nothing is done with it
        elif row["error"]:
            row["status"] = "error"
        elif (dest or row["image"]) and have:
            row["status"] = "have"
        elif not row["suggested"]:
            row["status"] = "review"
        elif dest or row["image"]:
            row["status"] = "new"
        else:
            row["status"] = "ok" if row["dir"].lower() == row["suggested"].lower() else "move"
    plan_targets(dest or root, rows, bool(dest))


def scan(root: str, progress: Optional[Callable[[int, int, str], None]] = None, dest: str = "", known: Optional[Dict[str, str]] = None,
         picks: Optional[Dict[str, dict]] = None, cache: Optional[dict] = None, originals: Optional[Dict[str, str]] = None, teachers: List[dict] = []) -> dict:
    files = list_files(root)
    rows = []
    for i, rel in enumerate(files, 1):
        row = read_row(root, rel, (picks or {}).get(rel), not dest, cache)
        row["original"] = (originals or {}).get(rel, "")
        if not (row["image"] and row["error"]):  # most images carry no workflow
            rows.append(row)
        if progress:
            progress(i, len(files), rel)
    settle(root, rows, dest, known, teachers)
    return {"root": root, "rows": rows, "duplicates": find_duplicates([r for r in rows if not r["image"]])}


def graphs(rows: List[dict]) -> Dict[str, str]:
    """{graph: a JSON file that holds it}"""
    return {r["hash"]: r["path"] for r in rows if r["hash"] and not r["image"]}


def _edit_arrange(path: str, change: Callable[[dict], None]) -> None:
    """Change `extra.arrange` in the workflow itself, which ComfyUI preserves."""
    data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict) or not isinstance(data.get("nodes"), list):
        raise ValueError("only workflows saved from the ComfyUI interface can store this")
    extra = data.get("extra") or {}
    arrange = extra.get("arrange") or {}
    change(arrange)
    if arrange:
        extra["arrange"] = arrange
    else:
        extra.pop("arrange", None)
    data["extra"] = extra
    stat = os.stat(path)
    Path(path).write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    os.utime(path, (stat.st_atime, stat.st_mtime))  # the date still tells which copy is newer


def _save_pick(path: str, pick: dict) -> None:
    """Keep a hand picked family / task / name in the workflow; the preview image stays."""
    def change(arrange: dict) -> None:
        preview = arrange.get("preview")
        arrange.clear()
        arrange.update(pick, **({"preview": preview} if preview else {}))
    _edit_arrange(path, change)


def set_preview(root: str, rows: List[dict], rel: str, preview: str, output: str, cache: Optional[dict] = None) -> str:
    """Keep the image shown as the preview of a library workflow: a path in `output` or a full path (one inside `output` is kept relative).
    Something that is not an image file is dropped: the newest image of its graph is shown. Returns what was kept."""
    file = os.path.abspath(os.path.join(output, preview)) if preview else ""
    if not file.lower().endswith(IMAGE_SUFFIXES) or not os.path.isfile(file):
        preview = ""
    elif os.path.commonpath([file, os.path.abspath(output)]) == os.path.abspath(output):
        preview = os.path.relpath(file, output).replace(os.sep, "/")
    else:
        preview = file
    row = next(r for r in rows if r["path"] == rel)
    if row["locked"] or row["error"]:
        raise ValueError("protected or not readable")
    _edit_arrange(resolve_inside(root, rel), lambda arrange: arrange.update(preview=preview) if preview else arrange.pop("preview", None))
    if cache is not None:
        cache.pop(os.path.join(root, rel), None)
    row["preview"] = preview
    return preview


def set_picks(root: str, rows: List[dict], rels: List[str], family: str, task: str, picks: Dict[str, dict],
              dest: str = "", known: Optional[Dict[str, str]] = None, cache: Optional[dict] = None, name: str = "", teachers: List[dict] = []) -> List[str]:
    """Set family and task by hand ("" = automatic) and the name pattern ("AXXX_{NAME}"; "" keeps the one a file has, "{NAME}" removes it)
    and update `rows`. Library JSON files store it; for images and import folders it is held in `picks` and written into the file that an import creates. Returns errors."""
    if family and not re.fullmatch(r"[a-z0-9][a-z0-9_.-]*", family):
        raise ValueError("family: lower case letters, digits, _ . - only")
    if task and task not in TASKS:
        raise ValueError(f"unknown task: {task}")
    if name and (name.count("{NAME}") != 1 or re.search(r'[\\/:*?"<>|\r\n]', name.replace("{NAME}", ""))):
        raise ValueError('name: one {NAME}, and none of \\ / : * ? " < > |')
    at = {r["path"]: i for i, r in enumerate(rows)}
    errors = []
    for rel in rels:
        row = rows[at[rel]]
        try:
            if row["locked"] or row["error"]:
                raise ValueError("protected or not readable")
            pattern = "" if name == "{NAME}" else name or row["name_pattern"]
            pick = {k: v for k, v in (("family", family), ("task", task), ("name", pattern)) if v}
            if dest or row["image"]:
                picks[rel] = pick
            else:
                _save_pick(resolve_inside(root, rel), pick)
                if cache is not None:
                    cache.pop(os.path.join(root, rel), None)  # the date stays and the size may too
            rows[at[rel]] = {**read_row(root, rel, picks.get(rel), not dest), "original": row["original"]}
        except (OSError, ValueError) as e:
            errors.append(f"{rel}: {e}")
    settle(root, rows, dest, known, teachers)
    return errors


def pack_index(custom_dirs: List[str], storage_dir: str = "") -> Dict[str, dict]:
    """Node packs on disk by folder, pyproject and repository name: {key: {"state": "installed" | "stored", "repo": "owner/name", "folder": path}}."""
    index: Dict[str, dict] = {}
    for base, state in [(d, "installed") for d in custom_dirs] + [(storage_dir, "stored")]:
        if not base or not os.path.isdir(base):
            continue
        for entry in os.scandir(base):
            if not entry.is_dir() or entry.name.startswith((".", "__")) or entry.name.endswith(".disabled"):
                continue
            names, repo = [entry.name], ""
            config, project = Path(entry.path, ".git", "config"), Path(entry.path, "pyproject.toml")
            if config.is_file():
                url = re.search(r"github\.com[:/]([\w.-]+/[\w.-]+?)(?:\.git)?/?\s*$", config.read_text(encoding="utf-8", errors="replace"), re.M)
                if url:
                    repo = url[1]
                    names.append(repo.rpartition("/")[2])
            if project.is_file():
                name = re.search(r"^\[project\][^\[]*?^name\s*=\s*[\"']([^\"']+)", project.read_text(encoding="utf-8", errors="replace"), re.M | re.S)
                if name:
                    names.append(name[1])
            for n in names:
                index.setdefault(pack_key(n), {"state": state, "repo": repo, "folder": entry.path})
    return index


def node_map(custom_dirs: List[str]) -> Dict[str, List[str]]:
    """{node type: ["owner/repo", ...]} from the list ComfyUI-Manager ships; core node types are left out."""
    for base in custom_dirs:
        for path in Path(base).glob("*/extension-node-map.json"):
            out: Dict[str, List[str]] = {}
            core: set = set()
            for url, entry in json.loads(path.read_text(encoding="utf-8")).items():
                repo = re.search(r"github\.com/([\w.-]+/[\w.-]+?)(?:\.git)?/?$", url)
                if repo and repo[1].lower() in ("comfyanonymous/comfyui", "comfy-org/comfyui"):
                    core.update(entry[0])
                elif repo:
                    for node in entry[0]:
                        out.setdefault(node, []).append(repo[1])
            return {k: v for k, v in out.items() if k not in core}
    return {}


def add_known_packs(rows: List[dict], nodes: Dict[str, List[str]], index: Dict[str, dict]) -> None:
    """Old workflows do not name the pack of a node: take it from `nodes` when one candidate, or one installed candidate, is left."""
    core = {t for r in rows for t in r["core"]}  # newer workflows tell which types are built in
    for r in rows:
        for node in r["untagged"]:
            repos = [] if node in core else nodes.get(node, [])
            repos = [x for x in repos if pack_key(x.rpartition("/")[2]) in index] or repos
            if len(repos) == 1:
                pack = pack_key(repos[0].rpartition("/")[2])
                r["pack_repos"].setdefault(pack, repos[0])
                if pack not in r["packs"]:
                    r["packs"] = sorted(r["packs"] + [pack])


def describe_packs(rows: List[dict], index: Dict[str, dict]) -> Dict[str, dict]:
    """{pack id: {"registry", "repo", "state"}} for the packs the workflows name; "repo" may be "", state "missing" = not found on disk."""
    repos: Dict[str, str] = {}
    for r in rows:
        repos.update(r["pack_repos"])
    out = {}
    for pack in sorted({p for r in rows for p in r["packs"]}):
        repo = repos.get(pack, "")
        local = index.get(pack) or index.get(pack_key(repo.rpartition("/")[2])) or {"state": "missing", "repo": ""}
        repo = repo or local["repo"]
        out[pack] = {"state": local["state"], "registry": f"https://registry.comfy.org/nodes/{pack}", "repo": f"https://github.com/{repo}" if repo else ""}
    return out


def unused_packs(rows: List[dict], nodes: Dict[str, List[str]], index: Dict[str, dict]) -> Dict[str, dict]:
    """Node packs on disk that no workflow uses, as describe_packs shows them, by folder name, plus their "folder".
    A node without a pack name counts for every pack `nodes` lists for it: better to keep a pack than to call it unused."""
    used = {pack_key(p) for r in rows for p in r["packs"]}
    used |= {pack_key(repo.rpartition("/")[2]) for r in rows for repo in [*r["pack_repos"].values(), *(x for n in r["untagged"] for x in nodes.get(n, []))]}
    folders: Dict[str, tuple] = {}
    for key, local in index.items():
        folders.setdefault(local["folder"], (local, set()))[1].add(key)
    out = {}
    for folder, (local, keys) in folders.items():
        if not keys & used:
            name = os.path.basename(folder)
            out[name] = {"state": local["state"], "folder": folder, "registry": f"https://registry.comfy.org/nodes/{pack_key(name)}",
                         "repo": f"https://github.com/{local['repo']}" if local["repo"] else ""}
    return out


def _text(value) -> str:
    """Texts as written, so their line breaks survive; everything else as JSON."""
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def graph(root: str, rel: str) -> dict:
    """The saved workflow itself, for the page to draw."""
    return {"workflow": read_workflow(resolve_inside(root, rel, SUFFIXES))}


def _thumbnail(path: str) -> dict:
    with Image.open(path) as image:
        image.thumbnail((1024, 1024))
        small = io.BytesIO()
        image.convert("RGB").save(small, "JPEG", quality=85)
    return {"url": "data:image/jpeg;base64," + base64.b64encode(small.getvalue()).decode("ascii")}


def picture(root: str, rel: str) -> dict:
    """An image that carries a workflow, scaled down for the page."""
    return _thumbnail(resolve_inside(root, rel, IMAGE_SUFFIXES))


OUTPUT_GRAPHS: Dict[str, tuple] = {}  # output image -> (mtime, hash, parts)
OUTPUT_LOCK = threading.Lock()  # the cards of a page ask at once: the output folder is read once


def _folder_of(text: str) -> str:
    """The folder a save path or file prefix names ("" = none): a trailing slash or a drive path without a file name is a folder itself;
    from the first part that changes between runs (%date%, 2026-01-05) on, only the parts before it count."""
    text = text.strip().replace("\\", "/")
    if not text or len(text) > 260 or text.startswith(".") or re.search(r'[<>"|?*\n]', text) or MODEL_FILE_RE.search(text):
        return ""
    absolute = bool(re.match(r"[A-Za-z]:/|//", text))
    if not text.endswith("/") and not (absolute and "." not in text.rpartition("/")[2]):
        text = text.rpartition("/")[0]
    parts = []
    for part in text.split("/"):
        if re.search(r"%|\{|\d{4}-\d\d-\d\d|^\d{8}", part):
            break
        parts.append(part)
    folder = "/".join(parts).rstrip("/")
    return "" if re.fullmatch(r"[A-Za-z]:", folder) else folder


def save_folders(data) -> List[str]:
    """Folders the switched on save nodes of a workflow write into, relative to the output folder or full: from their own values and
    from the texts that feed them (a pasted or joined path; a Show Text node keeps what was joined last)."""
    if not isinstance(data, dict):
        return []
    if isinstance(data.get("nodes"), list):
        graph = {n["id"]: (n["type"], n["active"], n["values"], [(name, source) for name, source, _ in n["plugs"]]) for n in load_nodes(data) or []}
    else:  # API format: the inputs carry their names
        graph = {str(i): (str(n["class_type"]), True, list(n.get("inputs", {}).values()), [(name, str(v[0])) for name, v in n.get("inputs", {}).items() if isinstance(v, list) and len(v) == 2])
                 for i, n in data.items() if isinstance(n, dict) and "class_type" in n}

    def texts(node: str, seen: set, depth: int = 0):
        _, _, values, plugs = graph[node]
        yield from (v for v in values if isinstance(v, str))
        for name, source in plugs if depth < 6 else []:
            if source in graph and source not in seen and (depth or re.search(r"prefix|path|folder|dir|name", name, re.I)):  # not the images that feed a save node
                seen.add(source)
                yield from texts(source, seen, depth + 1)

    found = (_folder_of(t) for i, (kind, on, _, _) in graph.items() if on and re.search(RULES["image_output_nodes"], kind) for t in texts(i, {i}))
    return list(dict.fromkeys(f for f in found if f))


def output_picture(root: str, rel: str, output: str, cache: Optional[dict] = None) -> dict:
    """The preview of a workflow file: the image `extra.arrange.preview` names (in `output`, or a full path), else the newest image
    that carries the same graph, looked for in the folders its save nodes write to, then in `output`. {} when there is none."""
    path = Path(resolve_inside(root, rel, SUFFIXES))
    data = read_workflow(str(path))
    if path.suffix.lower() == ".json":
        named = str(((data.get("extra") or {}).get("arrange") or {}).get("preview") or "") if isinstance(data, dict) else ""
        if named:
            file = Path(output, named)  # a full path stays as it is
            if file.suffix.lower() in IMAGE_SUFFIXES and file.is_file():
                return _thumbnail(str(file))
    row = read_row(root, rel, cache=cache)
    if not row["hash"]:
        return {}
    wanted = Counter(row["parts"])
    folders = [os.path.join(output, f) for f in save_folders(data)]
    with OUTPUT_LOCK:
        for folder in dict.fromkeys([*(f for f in folders if os.path.isdir(f)), output]):
            images = [os.path.join(base, f) for base, _, files in os.walk(folder) for f in files if f.lower().endswith(IMAGE_SUFFIXES)]
            images.sort(key=os.path.getmtime, reverse=True)
            for file in images[:RULES["output_scan_limit"]]:
                stamp = os.path.getmtime(file)
                if OUTPUT_GRAPHS.get(file, (0,))[0] != stamp:
                    try:
                        OUTPUT_GRAPHS[file] = (stamp, *file_graph(file))
                    except (OSError, ValueError):
                        OUTPUT_GRAPHS[file] = (stamp, "", [])
                _, found, parts = OUTPUT_GRAPHS[file]
                if found == row["hash"] or (parts and sum((wanted & Counter(parts)).values()) >= RULES["preview_similarity"] * max(len(parts), len(row["parts"]))):
                    return _thumbnail(file)
    return {}


def diff(root: str, first: str, second: str) -> dict:
    """What differs between the nodes of two workflows: {"only_first", "only_second", "changed"}. Layout is ignored."""
    sides = []
    for rel in (first, second):
        nodes = load_nodes(json.loads(Path(resolve_inside(root, rel)).read_text(encoding="utf-8-sig")))
        if nodes is None:
            raise ValueError(f"not a workflow: {rel}")
        sides.append(nodes)
    a, b = sides
    left: List[dict] = []
    rest = list(b)
    for n in a:  # identical nodes first, then the leftovers are paired by id, then by type
        same = next((m for m in rest if signature(m) == signature(n)), None)
        if same:
            rest.remove(same)
        else:
            left.append(n)
    changed, only = [], []
    for n in left:
        pair = next((m for m in rest if m["type"] == n["type"] and m["id"] == n["id"]), None) or next((m for m in rest if m["type"] == n["type"]), None)
        if not pair:
            only.append(n)
            continue
        rest.remove(pair)
        lines = [] if n["active"] == pair["active"] else [["state", "on" if n["active"] else "off", "on" if pair["active"] else "off"]]
        for i in range(max(len(n["values"]), len(pair["values"]))):
            x, y = (_text(s["values"][i]) if i < len(s["values"]) else "" for s in (n, pair))
            if x != y:
                lines.append([f"value {i + 1}", x, y])
        if n["wires"] != pair["wires"]:
            lines.append(["links", ", ".join(w for w in n["wires"] if w not in pair["wires"]), ", ".join(w for w in pair["wires"] if w not in n["wires"])])
        changed.append({"type": n["type"], "lines": lines})
    describe = lambda nodes: [{"type": n["type"], "values": json.dumps(n["values"], ensure_ascii=False)[:300]} for n in nodes]
    return {"only_first": describe(only), "only_second": describe(rest), "changed": changed}


def _layout(value, pad: str = "") -> str:
    """JSON indented for reading line by line, lists of numbers on one line. The shape never depends on length: equal parts of two files look equal."""
    if not isinstance(value, (dict, list)) or not value or isinstance(value, list) and all(type(v) in (int, float) for v in value):
        return json.dumps(value, ensure_ascii=False)
    inner = pad + "  "
    if isinstance(value, dict):
        items, ends = [f"{json.dumps(k, ensure_ascii=False)}: {_layout(v, inner)}" for k, v in value.items()], "{}"
    else:
        items, ends = [_layout(v, inner) for v in value], "[]"
    return ends[0] + "\n" + ",\n".join(inner + i for i in items) + "\n" + pad + ends[1]


def text_diff(root: str, first: str, second: str) -> dict:
    """Both files in full, line against line: {"rows": [[first's line or None, second's or None, differs]], "same": "bytes" | "json" | ""}.
    Both are indented the same way, in the order the files have."""
    raw = [Path(resolve_inside(root, rel)).read_bytes() for rel in (first, second)]
    a, b = (_layout(json.loads(r.decode("utf-8-sig"))).split("\n") for r in raw)
    rows = []
    keys = ([line.rstrip(",") for line in side] for side in (a, b))  # a comma alone is no difference: something follows on one side
    for tag, i, j, k, m in difflib.SequenceMatcher(None, *keys, autojunk=False).get_opcodes():
        for n in range(max(j - i, m - k)):
            rows.append([a[i + n] if i + n < j else None, b[k + n] if k + n < m else None, tag != "equal"])
    return {"rows": rows, "same": "bytes" if raw[0] == raw[1] else "json" if a == b else ""}


def resolve_inside(root: str, rel: str, suffixes: tuple = (".json",)) -> str:
    path = os.path.abspath(os.path.join(root, rel))
    base = os.path.abspath(root)
    if os.path.commonpath([path, base]) != base or not path.lower().endswith(suffixes):
        raise ValueError(f"not a workflow inside {root}: {rel}")
    return path


def _move(root: str, source: str, target: str) -> None:
    src, dst = os.path.join(root, source), os.path.join(root, target)  # a deleted file's place in the trash is absolute
    if os.path.exists(dst) and not os.path.samefile(src, dst):
        raise FileExistsError(f"target exists: {target}")
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.move(src, dst)


def _prune(top: str, path: str) -> None:
    """Remove the folder a file has left, and its parents, as far as they are empty. `top` and links stay."""
    top, folder = os.path.normcase(os.path.abspath(top)), os.path.dirname(os.path.abspath(path))
    while os.path.normcase(folder).startswith(os.path.join(top, "")):
        parent = os.path.dirname(folder)
        if os.path.normcase(os.path.realpath(folder)) != os.path.normcase(os.path.join(os.path.realpath(parent), os.path.basename(folder))):
            return  # a link or junction: removing it would cut off what it leads to
        try:
            os.rmdir(folder)  # only succeeds when empty
        except OSError:
            return
        folder = parent


def _stamp() -> str:
    return f"{time.strftime('%Y%m%d_%H%M%S')}_{time.time_ns() % 1000000:06d}"


def _sha(path: str) -> str:
    return hashlib.sha1(Path(path).read_bytes()).hexdigest()


def _write_journal(journal: Path, data: dict) -> None:
    if data["moves"] or data.get("created"):
        journal.parent.mkdir(parents=True, exist_ok=True)
        journal.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    elif journal.exists():
        journal.unlink()


def _new_journal(journal_dir: Path, data: dict) -> None:
    _write_journal(journal_dir / f"{JOURNAL_PREFIX}{_stamp()}.json", data)


def apply(root: str, dest: str, rows: List[dict], moves: List[dict], journal_dir: Path, remove: bool = False,
          picks: Optional[Dict[str, dict]] = None) -> dict:
    """Bring the files of `rows` (of folder `root`) to their places in the library `dest`. A JSON file of the library is moved;
    anything from elsewhere, and every image, becomes a new JSON file, and with `remove` the imported JSON goes to the trash.
    A failed file is reported and does not stop the rest."""
    by_path = {r["path"]: r for r in rows}
    trash = journal_dir.resolve() / "workflow_trash" / _stamp()
    done, errors, journal, created = [], [], [], []
    for m in moves:
        try:
            source, target = resolve_inside(root, m["from"], SUFFIXES), resolve_inside(dest, m["to"])
            row = by_path.get(m["from"])
            if row is None:
                raise ValueError("not in the last scan")
            if row["locked"] or is_protected(m["to"]) or is_download(target):
                raise ValueError("protected")
            if root == dest and not row["image"]:
                _move(dest, m["from"], m["to"])
                _prune(dest, source)
                journal.append(m)
                done.append(m)
                continue
            if os.path.exists(target):
                raise FileExistsError(f"target exists: {m['to']}")
            os.makedirs(os.path.dirname(target), exist_ok=True)
            pick = (picks or {}).get(m["from"])
            if row["image"] or pick:
                data = read_workflow(source)
                if data is None:
                    raise ValueError("no workflow in this image any more")
                if pick and isinstance(data.get("nodes"), list):
                    data["extra"] = {**(data.get("extra") or {}), "arrange": pick}
                Path(target).write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
            else:
                shutil.copy2(source, target)
            created.append({"path": target, "sha": _sha(target)})
            done.append(m)
            if remove and root != dest and not row["image"]:  # images are the user's pictures, they stay
                removed = {"from": source, "to": str(trash / m["from"])}
                _move(root, removed["from"], removed["to"])
                _prune(root, source)
                journal.append(removed)
        except (OSError, ValueError) as e:
            errors.append(f"{m['from']}: {e}")
    _new_journal(journal_dir, {"root": dest, "moves": journal, "created": created})
    return {"moved": done, "errors": errors}


def delete(root: str, rels: List[str], journal_dir: Path, own: bool = True) -> dict:
    """Deleted workflows go to a trash folder next to the journals, so undo_last brings them back."""
    trash = journal_dir.resolve() / "workflow_trash" / _stamp()
    done, errors = [], []
    for rel in rels:
        try:
            resolve_inside(root, rel, SUFFIXES)
            if own and is_locked(root, rel):
                raise ValueError("protected")
            move = {"from": rel, "to": str(trash / rel)}
            _move(root, move["from"], move["to"])
            _prune(root, os.path.join(root, rel))
            done.append(move)
        except (OSError, ValueError) as e:
            errors.append(f"{rel}: {e}")
    _new_journal(journal_dir, {"root": root, "moves": done})
    return {"moved": done, "errors": errors}


def list_trash(journal_dir: Path) -> List[dict]:
    """Deleted workflows that can still be restored, newest first: [{id, path, root, deleted, size}]."""
    trash = journal_dir.resolve() / "workflow_trash"
    out = []
    for journal in sorted(journal_dir.glob(JOURNAL_PREFIX + "*.json"), reverse=True):
        data = json.loads(journal.read_text(encoding="utf-8"))
        for m in data["moves"]:
            path = Path(m["to"])
            if path.is_absolute() and path.is_relative_to(trash) and path.is_file():
                out.append({"id": m["to"], "path": m["from"], "root": data["root"], "deleted": int(journal.stat().st_mtime), "size": path.stat().st_size})
    return out


def empty_trash(journal_dir: Path, ids: List[str], restore: bool) -> dict:
    """Take files out of the trash: back to where they were, or removed for good. An existing file is never overwritten."""
    known = {t["id"] for t in list_trash(journal_dir)}
    done, errors = [], []
    for journal in journal_dir.glob(JOURNAL_PREFIX + "*.json"):
        data = json.loads(journal.read_text(encoding="utf-8"))
        left = []
        for m in data["moves"]:
            if m["to"] not in ids or m["to"] not in known:
                left.append(m)
                continue
            try:
                if restore:
                    _move(data["root"], m["to"], m["from"])
                else:
                    os.remove(m["to"])
                _prune(str(journal_dir.resolve() / "workflow_trash"), m["to"])
                done.append({"from": m["to"], "to": m["from"] if restore else "(removed)"})
            except OSError as e:
                errors.append(f"{m['from']}: {e}")
                left.append(m)
        if len(left) != len(data["moves"]):
            _write_journal(journal, {**data, "moves": left})
    return {"moved": done, "errors": errors}


def undo_last(journal_dir: Path) -> dict:
    journals = sorted(journal_dir.glob(JOURNAL_PREFIX + "*.json"))
    if not journals:
        raise ValueError("nothing to undo")
    data = json.loads(journals[-1].read_text(encoding="utf-8"))
    restored, left = [], []
    errors: List[str] = []
    for m in reversed(data["moves"]):
        try:
            _move(data["root"], m["to"], m["from"])
            _prune(str(journal_dir.resolve() / "workflow_trash") if os.path.isabs(m["to"]) else data["root"], os.path.join(data["root"], m["to"]))
            restored.append(m)
        except (OSError, ValueError) as e:
            errors.append(f"{m['to']}: {e}")
            left.append(m)
    for c in data.get("created", []):  # files an import wrote; one edited since is somebody's work now
        if not os.path.isfile(c["path"]):
            continue
        if _sha(c["path"]) != c["sha"]:
            errors.append(f"{c['path']}: changed since the import, kept")
            continue
        os.remove(c["path"])
        _prune(data["root"], c["path"])
        restored.append({"from": c["path"], "to": "(copy removed)"})
    _write_journal(journals[-1], {"root": data["root"], "moves": left[::-1]})
    return {"moved": restored, "errors": errors}
