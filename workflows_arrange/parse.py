"""One workflow (JSON, or an image carrying one) -> models, families, domain, task, complexity. All keyword lists live in rules.json."""

from __future__ import annotations
import hashlib
import json
import re
from pathlib import Path
from typing import Dict, List, Optional

from PIL import Image

RULES = json.loads((Path(__file__).with_name("rules.json")).read_text(encoding="utf-8"))
MODEL_FILE_RE = re.compile(r"\.(safetensors|gguf|ckpt|pth?|sft|bin|onnx)$", re.I)
UNKNOWN = "unknown"
SKIPPED_MODES = (2, 4)  # muted, bypassed
IMAGE_SUFFIXES = (".png", ".webp", ".jpg", ".jpeg")
SEED_NAMES = ("seed", "noise_seed")
SEED_CONTROLS = ("fixed", "increment", "decrement", "randomize")  # what ComfyUI saves right after a seed
TECHNIQUES = [topic for topic, _ in RULES["technique_nodes"]]
TASKS = [task for task, _ in RULES["task_names"]] + ["audio", "3d"] + TECHNIQUES


def _search(pattern: str, text: str) -> bool:
    return bool(re.search(pattern, text, re.I))


def pack_key(name: str) -> str:
    """One spelling for a node pack id, folder or repository name."""
    return re.sub(r"[_.\s]+", "-", name.lower())


def without_seeds(kind: str, values) -> list:
    """Widget values minus the seeds, so that two runs of a graph compare alike. `values` = a list, or {input name: value}."""
    if isinstance(values, dict):
        return [v for k, v in values.items() if k not in SEED_NAMES]
    if _search(RULES["seed_only_nodes"], kind):
        return [v for v in values if not (isinstance(v, int) or v in SEED_CONTROLS)]
    seeded = _search(RULES["seed_nodes"], kind)
    drop = set()
    for i in range(1, len(values)):  # other nodes keep a control behind plain numbers too: only a huge one is surely a seed there
        if isinstance(values[i], str) and values[i] in SEED_CONTROLS and type(values[i - 1]) in (int, float) and (seeded or values[i - 1] >= 10 ** 9):
            drop.update((i - 1, i))
    return [v for i, v in enumerate(values) if i not in drop]


def load_nodes(data) -> Optional[List[dict]]:
    """Flat node list [{id, type, values, stable (values without seeds), active, wires, plugs, links, pack, repo}] of a UI or API format workflow, subgraphs expanded. None = not a workflow.
    A subgraph also leaves a "subgraph" entry holding the values and links set on it. "links" = [(id of the feeding node, data type or "")].
    "plugs" = [(input name, id of the node really feeding it, its output slot)], seen through reroutes and Set/Get pairs, as are "wires"."""
    if not isinstance(data, dict) or ("connections" in data and "links" not in data):  # an n8n automation also has "nodes"
        return None
    if not isinstance(data.get("nodes"), list):
        nodes = [{"id": str(i), "type": str(n["class_type"]), "values": list((n.get("inputs") or {}).values()), "stable": without_seeds(str(n["class_type"]), n.get("inputs") or {}), "active": True, "wires": [], "plugs": [],
                  "links": [(str(v[0]), "") for v in (n.get("inputs") or {}).values() if isinstance(v, list) and len(v) == 2 and str(v[0]) in data], "pack": "", "repo": "", "tagged": False, "core": False}
                 for i, n in data.items() if isinstance(n, dict) and "class_type" in n]
        return nodes or None
    subgraphs = {s.get("id"): s for s in (data.get("definitions") or {}).get("subgraphs") or []}
    out: List[dict] = []

    def walk(nodes: list, links: list, saved: list, active: bool, seen: tuple, prefix: str) -> list:
        """Appends the nodes to `out`; returns what feeds the outputs of this (sub)graph."""
        types = {n.get("id"): "subgraph" if n.get("type") in subgraphs else n.get("type") for n in nodes if isinstance(n, dict)}
        origins, feeds, slots, outputs = {}, {}, {}, []
        for link in links or []:
            if isinstance(link, dict):
                key, origin, slot, target, kind = (link.get(k) for k in ("id", "origin_id", "origin_slot", "target_id", "type"))
            elif isinstance(link, list) and len(link) > 5:
                key, origin, slot, target, _, kind = link[:6]
            else:
                continue
            origins[key] = types.get(origin, "subgraph input")
            source = (f"{prefix}{origin}" if origin in types else prefix[:-1], str(kind or ""))  # from outside: through the subgraph node
            feeds[key], slots[key] = source, slot
            if prefix and target not in types:
                outputs.append(source)
        level = {}  # node id -> (its entry in `out`, the node as saved)
        for n in nodes:
            if not isinstance(n, dict) or "type" not in n:
                continue
            on = active and n.get("mode") not in SKIPPED_MODES
            kind = str(n["type"])
            inner = []
            if kind in subgraphs:
                if kind not in seen:
                    sub = subgraphs[kind]
                    inner = walk(sub.get("nodes") or [], sub.get("links"), (sub.get("extra") or {}).get("ue_links"), on, seen + (kind,), f"{prefix}{n.get('id')}:")
                kind = "subgraph"
            values = n.get("widgets_values") or []
            props = n.get("properties") or {}
            cnr, repo = str(props.get("cnr_id") or ""), str(props.get("aux_id") or "")
            repo = repo if re.fullmatch(r"[\w.-]+/[\w.-]+", repo) and cnr != "comfy-core" else ""
            pack = "" if cnr == "comfy-core" else pack_key(cnr or repo.rpartition("/")[2])
            plugs = [(str(i.get("name")), feeds[i["link"]][0], slots[i["link"]], origins[i["link"]]) for i in n.get("inputs") or [] if isinstance(i, dict) and i.get("link") in origins]
            fed = [feeds[i["link"]] for i in n.get("inputs") or [] if isinstance(i, dict) and i.get("link") in feeds]
            out.append({"id": f"{prefix}{n.get('id')}", "type": kind, "values": list(values.values()) if isinstance(values, dict) else list(values), "stable": without_seeds(kind, values),
                        "active": on, "plugs": plugs, "links": fed + inner, "pack": pack, "repo": repo, "tagged": bool(cnr or repo) or kind == "subgraph", "core": cnr == "comfy-core"})

            level[str(n.get("id"))] = (out[-1], n)
        wireless(level, saved, prefix)
        return outputs

    def wireless(level: dict, saved: list, prefix: str) -> None:
        """The connections "Anything Everywhere" nodes make: as the workflow saved them, else to every open input of the type."""
        if saved:
            for link in saved:
                target = level.get(str(link.get("downstream")))
                if target:
                    target[0]["links"].append((f"{prefix}{link.get('upstream')}", str(link.get("type") or "")))
            return
        offered = [source for entry, _ in level.values() if entry["active"] and "Everywhere" in entry["type"] for source in entry["links"]]
        for entry, n in level.values():
            if offered and "Everywhere" not in entry["type"]:
                open_kinds = {i.get("type") for i in n.get("inputs") or [] if isinstance(i, dict) and i.get("link") is None and "widget" not in i}
                entry["links"] += [source for source in offered if source[1] in open_kinds]

    walk(data["nodes"], data.get("links"), (data.get("extra") or {}).get("ue_links"), True, (), "")
    named = {str(n["values"][0]): n["id"] for n in out if n["type"] == "SetNode" and n["values"]}
    for n in out:
        if n["type"] == "GetNode" and n["values"] and str(n["values"][0]) in named:  # a wire without a line
            n["links"] = n["links"] + [(named[str(n["values"][0])], "")]
    by_id = {n["id"]: n for n in out}

    def behind(source: str, slot, label: str):
        """The output a plug really takes: reroutes and Set/Get pairs only carry it on. None = nothing feeds them."""
        seen = set()
        while source in by_id and _search(RULES["pass_nodes"], by_id[source]["type"]):
            if source in seen:
                return None
            seen.add(source)
            n = by_id[source]
            if n["type"] == "GetNode":
                n = by_id.get(named.get(str(n["values"][0]) if n["values"] else ""), n)
            if not n["plugs"]:
                return None
            _, source, slot, label = n["plugs"][0]
        return source, slot, label

    resolved = {n["id"]: [(name, *found) for name, *plug in n["plugs"] if (found := behind(*plug))] for n in out}
    for n in out:
        n["wires"] = sorted(f"{name} <- {label}" for name, _, _, label in resolved[n["id"]])
        n["plugs"] = [(name, source, slot) for name, source, slot, _ in resolved[n["id"]]]
    return out or None  # an empty list, or a "nodes" list of something else, e.g. of node packs


def model_kind(node_type: str) -> str:
    return next((kind for kind, pattern in RULES["model_kinds"] if _search(pattern, node_type)), "other")


def _strings(value, on: bool = True):
    """(string, switched on) for every string of a widget value; some loaders nest the file name in a dict or a list of rows."""
    if isinstance(value, str):
        yield value, on
    elif isinstance(value, (dict, list)):
        if isinstance(value, dict):
            on = on and value.get("on", True) is not False
        for v in value.values() if isinstance(value, dict) else value:
            yield from _strings(v, on)


def find_models(nodes: List[dict]) -> List[dict]:
    """Every model file a node points at: [{file, kind, active}]. Switched-off rows of stacked LoRA loaders count as inactive."""
    found: Dict[tuple, dict] = {}
    for n in nodes:
        for v, on in _strings(n["values"], n["active"]):
            if len(v) > 260 or "\n" in v or not MODEL_FILE_RE.search(v):
                continue
            name = v.replace("\\", "/")
            # some files go through generic loaders (SAM through a checkpoint loader), so their name overrides the node type
            kind = next((k for k, pattern in RULES["file_kinds"] if _search(pattern, name)), None) or model_kind(n["type"])
            m = found.setdefault((name.lower(), kind), {"file": name, "kind": kind, "active": False})
            m["active"] = m["active"] or bool(on)
    return sorted(found.values(), key=lambda m: (m["kind"], m["file"].lower()))


def family_of_file(name: str) -> str:
    """The file name decides; folders ("SD1.5/...") are only asked when the name says nothing."""
    for text in (name.rsplit("/", 1)[-1], name):
        for f in RULES["families"]:
            if "files" in f and _search(f["files"], text):
                return f["name"]
    return ""


def detect_families(nodes: List[dict], models: List[dict], filename: str) -> tuple:
    """(every family, the families in use, how they were found). More than one family means a multi-model workflow."""
    def unique(items) -> list:
        return sorted({x for x in items if x})

    primary = [m for m in models if m["kind"] == "diffusion"]
    found = unique(family_of_file(m["file"]) for m in primary)
    if found:  # switched off loaders are alternatives the workflow offers, so their families are listed too
        used = unique(family_of_file(m["file"]) for m in primary if m["active"]) or found
        return used + [f for f in found if f not in used], used, "model file"
    clip = unique(RULES["clip_types"].get(v) for n in nodes if n["active"] and model_kind(n["type"]) == "text_encoder"
                  for v in n["values"] if isinstance(v, str))
    if len(clip) == 1:
        return clip, clip, "clip type"
    # the base model has a neutral name: LoRA / ControlNet / VAE files still tell the family, then node types, then the file name
    votes: Dict[str, int] = {}
    hints = [m for m in models if m["kind"] not in ("text_encoder", "diffusion", "upscaler", "detector")]
    for m in [m for m in hints if m["active"]] or hints:
        family = family_of_file(m["file"])
        if family:
            votes[family] = votes.get(family, 0) + 1
    if votes:
        best = [max(votes, key=votes.get)]
        return best, best, "lora / controlnet / vae"
    by_nodes = unique(f["name"] for f in RULES["families"] if "nodes" in f and any(n["active"] and _search(f["nodes"], n["type"]) for n in nodes))
    if len(by_nodes) == 1:
        return by_nodes, by_nodes, "node types"
    by_name = family_of_file(filename)
    return ([by_name], [by_name], "file name") if by_name else ([], [], "")


def detect_generation(models: List[dict], families: List[str]) -> str:
    """The generation of the only family in use ("2.1" of qwen), told by its base model files; "" when none or several are."""
    if len(families) != 1 or families[0] not in RULES["generations"]:
        return ""
    own = [m for m in models if m["kind"] == "diffusion" and family_of_file(m["file"]) == families[0]]
    found = {next((name for name, pattern in RULES["generations"][families[0]] if _search(pattern, m["file"].rsplit("/", 1)[-1])), "")
             for m in [m for m in own if m["active"]] or own} - {""}
    return found.pop() if len(found) == 1 else ""


def detect_domain(types: List[str], families: List[str]) -> str:
    if any(_search(RULES["image_output_nodes"], t) for t in types):  # saves pictures: a loaded video alone does not make it a video workflow
        types = [t for t in types if not _search(RULES["video_input_nodes"], t)]
    for domain, pattern in RULES["domains"]:
        if any(_search(pattern, t) for t in types):
            return domain
    return "video" if any(f in RULES["video_families"] for f in families) else "image"


def split_words(name: str) -> str:
    """"MyFlux_T2I-v2" -> "my flux t2i v2"."""
    return " ".join(re.split(r"[\W_]+", re.sub(r"(?<=[a-z])(?=[A-Z][a-z])", " ", name))).strip().lower()


def image_sampled(nodes: List[dict]) -> bool:
    """A loaded image or video reaches a sampler: as latent, reference, control and so on, not merely as a size or a caption."""
    by_id = {n["id"]: n for n in nodes}
    todo = [(n["id"], "") for n in nodes if n["active"] and _search(RULES["sampler_nodes"], n["type"])]
    seen: set = set()
    while todo:
        key, wanted = todo.pop()
        node = by_id.get(key)
        if node is None or (key, wanted) in seen:
            continue
        seen.add((key, wanted))
        if node["active"] and (_search(RULES["image_input_nodes"], node["type"]) or _search(RULES["video_input_nodes"], node["type"])):
            return True
        for source, kind in node["links"]:
            if kind in ("INT", "FLOAT", "STRING", "BOOLEAN"):
                continue
            if node["active"] or not wanted or kind in ("", wanted):  # a bypassed node only passes the same kind of data on
                todo.append((source, kind or wanted))
    return False


def detect_task(types: List[str], models: List[dict], domain: str, filename: str, sampled_image: bool) -> str:
    """The file name states the intent; otherwise the graph decides. Prompt texts are deliberately ignored."""
    def has(pattern: str) -> bool:
        return any(_search(pattern, t) for t in types)

    renamed = re.match(r"([a-z0-9]+)_.*_L[1-5](_\d+)?\.json$", filename)  # our own <task>_<words>_L<n> names the task first
    if renamed and renamed[1] in TASKS:
        return renamed[1]
    words = (split_words(filename), filename.lower().replace("_", " ").replace("-", " "))
    for task, pattern in RULES["task_names"]:
        if any(re.search(rf"(?<![a-z0-9])(?:{pattern})(?![a-z0-9])", w) for w in words):
            return task
    if domain in ("audio", "3d"):
        return domain
    if domain == "video":
        if has(RULES["video_input_nodes"]):
            return "v2v"
        return "i2v" if has(RULES["image_input_nodes"]) else "t2v"
    for task, pattern in RULES["task_nodes"]:
        if has(pattern):
            return task
    if any(m["active"] and m["kind"] == "diffusion" and _search("edit|kontext", m["file"]) for m in models):
        return "edit"
    from_image = has(RULES["image_input_nodes"]) and not has(RULES["empty_latent_nodes"])
    if has(RULES["upscale_nodes"]) and (from_image or not has(RULES["sampler_nodes"])):
        return "upscale"
    if has(RULES["segment_nodes"]) and not has(RULES["sampler_nodes"]) and not has(RULES["empty_latent_nodes"]):
        return "segment"
    if has(RULES["sampler_nodes"]) and (from_image or sampled_image):
        return "i2i"
    if has(RULES["empty_latent_nodes"]) or has(RULES["sampler_nodes"]):
        return "t2i"
    return UNKNOWN


def detect_technique(nodes: List[dict], filename: str) -> str:
    """What a graph that generates nothing is an example of; switched off nodes count, such examples toggle their parts."""
    texts = [n["type"] for n in nodes] + [split_words(filename)]
    return next((topic for topic, pattern in RULES["technique_nodes"] if any(_search(pattern, t) for t in texts)), UNKNOWN)


def complexity(nodes: List[dict]) -> int:
    """1..5: size buckets, one step up for switches / pipes."""
    level = 1 + sum(len(nodes) > limit for limit in RULES["complexity_nodes"])
    return min(5, level + any(_search(RULES["switch_nodes"], n["type"]) for n in nodes))


def file_version(filename: str) -> str:
    """The "v1.0.1" an author put into the file name."""
    found = re.findall(r"(?<![a-z0-9])v(\d+(?:\.\d+)*)(?![a-z0-9])", Path(filename).stem, re.I)
    return found[-1] if found else ""


def name_words(name: str, families: List[str], task: str = "") -> List[str]:
    """The words of a name that tell something: no family, task, version, quantization or other noise."""
    for family in RULES["families"]:
        if family["name"] in families and "files" in family:
            name = re.sub(family["files"], " ", name, flags=re.I)
    skip = {task, "image", "workflow", "workflows", *families}
    said = dict(RULES["task_names"]).get(task, "(?!)")  # "outpainting" repeats the task "outpaint"
    tokens = re.findall(r"[^\W_]+(?:\.\d+)*", MODEL_FILE_RE.sub("", name).lower())
    return list(dict.fromkeys(t for t in tokens if len(t) > 1 and not _search(RULES["variant_junk"], t) and not _search(RULES["name_junk"], t) and not re.fullmatch(said, t)
                              and not any(t == s or re.fullmatch(rf"{re.escape(s)}[\d.]+", t) for s in skip)))


def features(data: dict, nodes: List[dict], models: List[dict], families: List[str], task: str) -> List[str]:
    """What sets a workflow apart, the most telling first: the heading of its notes, LoRAs, named subgraphs, kinds of nodes, words of the main model."""
    def words(name: str) -> str:
        return "-".join(name_words(name, families, task)[:3])

    found = (re.search(r"^#{1,3} +(.+)", str(n["values"][0]), re.M) for n in nodes if n["values"] and _search(RULES["note_nodes"], n["type"]))
    heading = next((m[1] for m in found if m and not _search(RULES["heading_junk"], m[1])), "")
    out = [words(re.sub(r"\]\([^)]*\)|https?://\S+", " ", heading))]
    out += [words(m["file"].rsplit("/", 1)[-1]) for m in models if m["kind"] == "lora" and m["active"]]
    out += [words(str(s.get("name") or "")) for s in (data.get("definitions") or {}).get("subgraphs") or []]
    out += [name for name, pattern in RULES["feature_nodes"] if any(n["active"] and _search(pattern, n["type"]) for n in nodes)]
    primary = next((m["file"] for m in models if m["kind"] == "diffusion" and m["active"]), "")
    out.append(words(primary.rsplit("/", 1)[-1]))
    return list(dict.fromkeys(f for f in out if f and f != task))


def signature(node: dict) -> str:
    """What a node does: positions, ids and colors do not matter."""
    return json.dumps([node["type"], node["values"], node["active"], node["wires"]], sort_keys=True)


def _digest(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def compared_nodes(entries: List[dict]) -> List[dict]:
    """The nodes that tell two workflows apart: notes and reroutes only count in a file that has nothing else."""
    nodes = [n for n in entries if n["type"] != "subgraph"]
    aside = f'{RULES["note_nodes"]}|{RULES["pass_nodes"]}'
    return [n for n in entries if not _search(aside, n["type"])] if any(not _search(aside, n["type"]) for n in nodes) else nodes


def file_graph(path: str) -> tuple:
    """The `hash` and `parts` of parse_file, without the rest of the analysis."""
    entries = load_nodes(read_workflow(path))
    if not entries:
        return "", []
    compared = compared_nodes(entries)
    return graph_hash(compared), graph_parts(compared)


def graph_hash(nodes: List[dict]) -> str:
    """Equal for graphs of the same nodes wired the same way, whatever their seeds; every round tells a node about its feeders one step further."""
    labels = {n["id"]: _digest(signature({**n, "values": n["stable"]})) for n in nodes}
    for _ in range(3):
        labels = {n["id"]: _digest(labels[n["id"]] + "".join(sorted(f"|{name}:{slot}:{labels.get(source, '')}" for name, source, slot in n["plugs"]))) for n in nodes}
    return _digest("\n".join(sorted(labels[n["id"]] for n in nodes))) if nodes else ""


def graph_parts(nodes: List[dict]) -> List[str]:
    """A short digest for every node and every widget value of it: the share two files have in common tells how alike they are."""
    return [_digest(json.dumps(item, sort_keys=True))[:8] for n in nodes
            for item in [(n["type"], n["active"]), *((n["type"], i, v) for i, v in enumerate(n["stable"]))]]


def _json(text: str):
    return json.loads(text, parse_constant=lambda _: None)  # NaN and Infinity: Python takes them, the browser does not


def read_workflow(path: str):
    """The workflow of a JSON file, or the one ComfyUI stored in an image (None if it has none)."""
    if not path.lower().endswith(IMAGE_SUFFIXES):
        return _json(Path(path).read_text(encoding="utf-8-sig"))
    try:
        with Image.open(path) as image:
            texts = {k: image.info.get(k) for k in ("workflow", "prompt")}
            for value in image.getexif().values() if image.format != "PNG" else ():  # animated WebP: "Workflow:{...}" in EXIF; a PNG would be decoded for it
                key, _, text = str(value).partition(":")
                if key.lower() in texts:
                    texts[key.lower()] = text
    except (OSError, Image.DecompressionBombError):
        return None
    for text in texts.values():
        if isinstance(text, str) and text.lstrip().startswith("{"):
            try:  # a PNG text chunk is read as Latin-1, some tools write UTF-8 into it
                text = text.encode("latin-1").decode("utf-8")
            except UnicodeError:
                pass
            try:
                return _json(text.rstrip("\0 "))
            except ValueError:
                continue
    return None


def parse_file(path: str, pick: Optional[dict] = None) -> dict:
    """Everything known about one workflow file; "error" is set for unreadable and non-workflow files.
    `pick` = {"family", "task"} chosen by hand; without it the ones saved in the workflow are used."""
    filename = Path(path).name
    row = {"name": filename, "error": "", "format": "", "families": [], "used_families": [], "family_source": "", "generation": "", "domain": "", "task": "", "complexity": 0,
           "features": [], "images": 0, "version": file_version(filename), "num_nodes": 0, "models": [], "node_types": {}, "packs": [], "pack_repos": {}, "untagged": [], "core": [], "hash": "", "parts": [],
           "mtime": 0, "size": 0, "image": filename.lower().endswith(IMAGE_SUFFIXES), "picked": False, "name_pattern": "", "preview": ""}
    try:
        stat = Path(path).stat()
        row.update(mtime=int(stat.st_mtime), size=stat.st_size)
        data = read_workflow(path)
    except (OSError, ValueError) as e:
        row["error"] = f"{type(e).__name__}: {e}"
        return row
    entries = load_nodes(data)
    if entries is None:
        row["error"] = "not a workflow"
        return row
    nodes = [n for n in entries if n["type"] != "subgraph"]
    models = find_models(nodes)
    name = Path(filename).stem + ".json"  # the detectors read names, not file types
    families, used, source = detect_families(nodes, models, name)
    api = "" if any(m["kind"] == "diffusion" for m in models) else next((service for service, pattern in RULES["api_nodes"] if any(_search(pattern, n["type"]) for n in nodes)), "")
    if api:  # the model runs in a cloud service: one family for all of them, the service goes into the name
        families, used, source = [RULES["api_family"]], [RULES["api_family"]], "api nodes"
    if pick is None:
        pick = ((data.get("extra") or {}).get("arrange") if isinstance(data.get("nodes"), list) else None) or {}
    if pick.get("family"):
        families, used, source = [pick["family"]], [pick["family"]], "set by hand"
    fed = {source for n in entries for source, _ in n["links"]}
    wired = [n for n in nodes if n["links"] or n["id"] in fed] or nodes  # a node left lying around says nothing
    sampled = image_sampled(entries)
    for chosen in ([n for n in wired if n["active"]] or wired, wired):  # what runs; if that tells no task, the switched off branches too
        types = [n["type"] for n in chosen]
        domain = detect_domain(types, used)
        task = detect_task(types, models, domain, name, sampled)
        if task != UNKNOWN:
            break
    no_base = not any(m["kind"] == "diffusion" for m in models)
    if task == UNKNOWN and no_base:
        task = detect_technique(nodes, name)
    if pick.get("task"):
        task = pick["task"]
        domain = "video" if task in ("t2v", "i2v", "v2v") else task if task in ("audio", "3d") else "image" if task in ("t2i", "i2i") else domain
    if no_base and not families:
        families, used, source = [RULES["technique_dir"]], [RULES["technique_dir"]], "technique"
        if task in ("t2v", "i2v", "v2v"):  # no model: the video is only handled, not made
            task = "video"
    row["picked"] = bool(pick.get("family") or pick.get("task"))
    row["name_pattern"] = str(pick.get("name") or "")
    row["preview"] = str(((data.get("extra") or {}).get("arrange") or {}).get("preview") or "") if isinstance(data.get("nodes"), list) else ""
    aside = f'{RULES["note_nodes"]}|{RULES["pass_nodes"]}'
    working = [n for n in nodes if not _search(aside, n["type"])]  # two copies often differ in their notes and reroutes only
    counts: Dict[str, int] = {}
    for n in working:
        counts[n["type"]] = counts.get(n["type"], 0) + 1
    compared = compared_nodes(entries)  # a file of notes only is told apart by them
    row.update(format="ui" if isinstance(data.get("nodes"), list) else "api", families=families, used_families=used, family_source=source, generation=detect_generation(models, used), domain=domain, task=task,
               complexity=complexity(nodes), features=([api] if api else []) + features(data, nodes, models, families, task),
               images=sum(n["active"] and _search(RULES["image_input_nodes"], n["type"]) for n in nodes), num_nodes=len(nodes), models=models,
               node_types=counts, packs=sorted({n["pack"] for n in nodes if n["pack"]}), pack_repos={n["pack"]: n["repo"] for n in nodes if n["pack"] and n["repo"]},
               untagged=sorted({n["type"] for n in nodes if not n["tagged"] and not _search(RULES["note_nodes"], n["type"])}),
               core=sorted({n["type"] for n in nodes if n["core"]}),
               hash=graph_hash(compared), parts=graph_parts(compared))
    return row
