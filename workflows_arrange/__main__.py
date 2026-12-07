"""Console view of a workflows folder.

  python -m workflows_arrange [folder or file] [--moves] [--rename] [--apply] [--undo]

Without --apply nothing is changed.
"""

from __future__ import annotations
import argparse
import json
import os
import sys
from collections import Counter
from pathlib import Path

from comfyui_root import default_library_dir, default_workflows_dir, resolve_comfyui_root

from . import library
from .parse import parse_file

HERE = Path(__file__).resolve().parent.parent


def main() -> None:
    ap = argparse.ArgumentParser(prog="workflows_arrange")
    ap.add_argument("path", nargs="?", help="folder (default: the workflows folder from Settings) or one workflow file")
    ap.add_argument("--moves", action="store_true", help="list the suggested moves")
    ap.add_argument("--rename", action="store_true", help="also rename to <task>_<author's words or features>_L<n>.json")
    ap.add_argument("--apply", action="store_true", help="perform the suggested moves")
    ap.add_argument("--undo", action="store_true", help="take back the last --apply (or GUI move)")
    args = ap.parse_args()
    sys.stdout.reconfigure(errors="replace")
    journal = HERE / "install_logs"
    if args.undo:
        result = library.undo_last(journal)
        print("\n".join([f"{m['to']} -> {m['from']}" for m in result["moved"]] + result["errors"]))
        return
    if args.path and Path(args.path).is_file():
        row = parse_file(args.path)
        row.pop("node_types")
        row.pop("parts")
        print(json.dumps(row, indent=2, ensure_ascii=False))
        return
    comfy = resolve_comfyui_root(str(HERE / "config.json"))
    library.DOWNLOADS = os.path.realpath(default_workflows_dir(comfy))
    root = args.path or str(default_library_dir(comfy))
    result = library.scan(root, originals=library.original_names(root, journal))
    rows = result["rows"]
    print(f"{root}: {len(rows)} workflows, {len(result['duplicates'])} duplicate groups")
    for title, counts in (("Status", Counter(r["status"] for r in rows)),
                          ("Family", Counter(f for r in rows for f in r["families"])),
                          ("Task", Counter(r["task"] for r in rows if r["task"]))):
        print(f"{title}: " + ", ".join(f"{k} {v}" for k, v in counts.most_common()))
    if args.moves or args.apply:
        target = "target_renamed" if args.rename else "target"
        moves = [{"from": r["path"], "to": r[target]} for r in rows if r[target]]
        print("\n".join(f"{m['from']} -> {m['to']}" for m in moves))
        if args.apply:
            done = library.apply(root, root, rows, moves, journal)
            print(f"moved {len(done['moved'])} file(s)")
            print("\n".join(done["errors"]))


if __name__ == "__main__":
    main()
