#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ComfyUI Repo Updater
====================

Updates the main ComfyUI repo first, then all plugins in the custom_nodes
directory (disabled folders are skipped by default).

Log format per repository:

--- <Repository Name> ---
<web URL to repository>
branch: <branch name or DETACHED>
<update log>
  - if changes: two blocks
      * Commit messages (old..new HEAD)
      * Changed files: +<added> -<deleted> <path>
  - if no changes: "No changes."

Examples:
    python update_comfy_repos.py --root "F:/ComfyUI/ComfyUI"
    python update_comfy_repos.py --root "/opt/ComfyUI/ComfyUI" --plugins-dir custom_nodes

Options and overrides:
  - POLICIES: configurable behavior for local changes and pull method.
  - REMOTE_OVERRIDES: set origin URL for repos where it's missing.
  - BRANCH_OVERRIDES: set branch when HEAD is detached or a custom branch is needed.

Requires only Git installed in PATH.
"""

from __future__ import annotations
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import os
import re
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from config_schema import load_legacy_compat, save_legacy_compat

try:
    from requirements_checker.config_manager import ConfigManager  # type: ignore
except Exception:
    ConfigManager = None  # type: ignore

from comfyui_root import default_custom_nodes, resolve_comfyui_root
from envtools import dedupe_dirs, norm_real_path


def _configure_console_encoding() -> None:
    # Avoid UnicodeEncodeError on Windows consoles with non-UTF encodings (e.g. cp1251).
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass


_configure_console_encoding()


# ANSI colors
class C:
    RESET = "\033[0m"
    BOLD = "\033[1m"
    GREEN = "\033[32m"
    RED = "\033[31m"
    YELLOW = "\033[33m"
    CYAN = "\033[36m"
    MAGENTA = "\033[35m"
    GRAY = "\033[90m"

_PRINTED_HEADERS: set[str] = set()


@dataclass
class UpdateResult:
    name: str
    path: str
    web_url: str
    branch: str
    changed: bool
    commit_messages: List[str]
    numstat: List[Tuple[int, int, str]]
    notes: List[str]
    skipped: Optional[str] = None
    error: Optional[str] = None
    last_update_at: Optional[str] = None
    delta_from_local: Optional[str] = None

IGNORED_DIRS = {"__pycache__", ".idea", ".vscode", "venv", "env", ".disabled"}

# ===================== User Configuration =====================

# Default policy. Supported values:
#   on_local_changes: "stash" | "commit" | "reset" | "skip" | "abort"
#   pull_method:      "merge" | "rebase"
#   pull_from:        "origin" | "upstream"
#   set_remote_if_missing: True/False -- add origin from REMOTE_OVERRIDES if missing
#   auto_stash_pop:   True/False -- automatically run stash pop after a successful pull
POLICIES: Dict[str, Dict[str, object]] = {
    "default": {
        "on_local_changes": "stash",
        "pull_method": "rebase",
        "pull_from": "origin",
        "set_remote_if_missing": True,
        "auto_stash_pop": True,
    },
    # Examples of targeted overrides by folder/path name (regex):
    # r"ComfyUI$": {"pull_method": "rebase"},
    # r"MyForkedNode$": {"on_local_changes": "skip", "pull_from": "origin"},
}

# Local-change ignore patterns. Matching paths are auto-discarded before pull.
# Use regex patterns that match paths shown by `git status --porcelain`.
LOCAL_CHANGES_IGNORE_PATTERNS: List[str] = [
    r"^__pycache__/.*\.pyc$",
    r"\.pyc$",
]

# Local-change auto-merge patterns. If ALL local changes in a repo match these patterns,
# the script will auto-select "merge with local changes" (stash + pull + pop).
# Loaded from update_comfy_repos_config.json.
LOCAL_CHANGES_AUTO_MERGE: Dict[str, List[str]] = {}
UPDATE_CONFIG_PATH = ""
UPDATE_CONFIG: Dict[str, object] = {}

# If a repository is missing origin.url, set it here.
# Key -- repository folder name or absolute path; value -- URL.
REMOTE_OVERRIDES: Dict[str, str] = {
    # "FooNode": "https://github.com/user/FooNode.git",
    # r".*BarNode$": "git@github.com:user/BarNode.git",
}

# Branch overrides. Useful for detached HEAD or non-standard branches.
BRANCH_OVERRIDES: Dict[str, str] = {
    # "ComfyUI": "master",
}

# If True, repositories without .git will be flagged with a helpful hint.
# Safer to keep False. If set to True, the script may try auto-initialization
# (git init + remote add), but by default this is disabled as risky.
AUTO_INIT_MISSING_GIT = False

# ========================================================================

def _load_plugins_dirs(cfg: Dict[str, object], comfy_root: Path, override_dir: Optional[str]) -> List[str]:
    if override_dir:
        return dedupe_dirs([os.path.join(str(comfy_root), override_dir)])

    paths: List[str] = []
    raw_list = cfg.get("custom_nodes_paths")
    if isinstance(raw_list, list):
        for p in raw_list:
            if isinstance(p, str) and p.strip():
                paths.append(p.strip())
    raw_single = cfg.get("custom_nodes_path")
    if isinstance(raw_single, str) and raw_single.strip():
        paths.append(raw_single.strip())
    repo_path = cfg.get("custom_nodes_repo_path")
    if isinstance(repo_path, str) and repo_path.strip():
        paths.append(repo_path.strip())
    if not paths:
        paths.append(str(default_custom_nodes(comfy_root)))
    return dedupe_dirs(paths)


def load_or_init_config(path: str) -> Dict[str, object]:
    """Ensure config exists and return current settings."""
    if ConfigManager is None:
        if not os.path.exists(path):
            save_legacy_compat(path, {})
            print(f"Config file created at {path}. Please fill in custom_nodes_path.")
        cfg, _ = load_legacy_compat(path, auto_migrate=True)
        return cfg

    cm = ConfigManager(path)
    try:
        cfg = cm.read_config()
    except Exception:
        cfg = {}
        cm.write_config(cfg)
    return cfg


def load_update_config(path: str) -> Dict[str, object]:
    if not os.path.exists(path):
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write('{\n  "local_changes_auto_merge": {}\n}\n')
        except Exception:
            return {}
    try:
        import json
        with open(path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def apply_update_config(cfg: Dict[str, object]) -> None:
    global LOCAL_CHANGES_AUTO_MERGE
    raw = cfg.get("local_changes_auto_merge")
    merged: Dict[str, List[str]] = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            if not isinstance(k, str) or not k.strip():
                continue
            if isinstance(v, list):
                patterns = [p for p in v if isinstance(p, str) and p.strip()]
                if patterns:
                    merged[k] = patterns
    LOCAL_CHANGES_AUTO_MERGE = merged
    _compile_auto_merge_patterns()


def write_update_config(path: str, cfg: Dict[str, object]) -> None:
    try:
        import json
        with open(path, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=4, ensure_ascii=False)
    except Exception:
        pass


def main() -> int:
    here = os.path.abspath(os.path.dirname(__file__))
    config_path = os.path.join(here, "config.json")
    update_config_path = os.path.join(here, "update_comfy_repos_config.json")
    cfg = load_or_init_config(config_path)
    update_cfg = load_update_config(update_config_path)
    apply_update_config(update_cfg)
    global UPDATE_CONFIG_PATH, UPDATE_CONFIG
    UPDATE_CONFIG_PATH = update_config_path
    UPDATE_CONFIG = update_cfg
    parser = argparse.ArgumentParser(description="Update ComfyUI and its plugins.")
    parser.add_argument("--root", default=None, help="Path to the ComfyUI repository root")
    parser.add_argument("--plugins-dir", default=None, help="Plugins directory relative to root")
    parser.add_argument("--include-disabled", action="store_true", help="Do not ignore folders marked as disabled")
    parser.add_argument("--only", nargs="*", default=None, help="Update only repositories matching these substrings/regex")
    parser.add_argument("--skip", nargs="*", default=None, help="Skip repositories matching these substrings/regex")
    parser.add_argument("--dry-run", action="store_true", help="Show what would be done without making git changes")
    parser.add_argument(
        "--jobs",
        type=int,
        default=None,
        help="Parallel workers for plugin repositories (default: auto or update_comfy_repos_config.json: parallel_jobs)",
    )
    args = parser.parse_args()

    comfy_root = resolve_comfyui_root(config_path, cli_root=args.root, start_path=Path(here))
    plugins_dirs = _load_plugins_dirs(cfg, comfy_root, args.plugins_dir)

    repos = collect_repos(comfy_root, plugins_dirs, args.include_disabled)

    repos = apply_filters(repos, only=args.only, skip=args.skip)

    any_errors = False
    if args.jobs is not None:
        jobs = max(1, args.jobs)
    else:
        cfg_jobs = update_cfg.get("parallel_jobs")
        if isinstance(cfg_jobs, int) and cfg_jobs > 0:
            jobs = cfg_jobs
        else:
            jobs = max(2, min(8, os.cpu_count() or 4))

    # Keep root repo first and sequential. Plugins may run in parallel if they won't prompt.
    root_repo = str(comfy_root)
    ordered_repos: List[str] = []
    if root_repo in repos:
        ordered_repos.append(root_repo)
    ordered_repos.extend([p for p in repos if p != root_repo])

    serial_repos: List[str] = []
    parallel_repos: List[str] = []

    for idx, repo_path in enumerate(ordered_repos):
        if idx == 0 and repo_path == root_repo:
            serial_repos.append(repo_path)
            continue
        if args.dry_run:
            parallel_repos.append(repo_path)
            continue
        if not os.path.isdir(os.path.join(repo_path, ".git")):
            parallel_repos.append(repo_path)
            continue
        dirty, status_out, _ignored_paths = repo_dirty(repo_path)
        if dirty:
            serial_repos.append(repo_path)
        else:
            parallel_repos.append(repo_path)

    results: Dict[str, UpdateResult] = {}

    for repo_path in serial_repos:
        res = update_repo(repo_path, dry_run=args.dry_run)
        print_report(res)
        if res.error:
            any_errors = True
        results[repo_path] = res

    if parallel_repos:
        workers = min(jobs, len(parallel_repos))
        if workers <= 1:
            for repo_path in parallel_repos:
                res = update_repo(repo_path, dry_run=args.dry_run)
                print_report(res)
                if res.error:
                    any_errors = True
                results[repo_path] = res
        else:
            with ThreadPoolExecutor(max_workers=workers) as ex:
                fut_to_repo = {ex.submit(update_repo, repo_path, args.dry_run): repo_path for repo_path in parallel_repos}
                for fut in as_completed(fut_to_repo):
                    repo_path = fut_to_repo[fut]
                    try:
                        results[repo_path] = fut.result()
                    except Exception as e:
                        name = os.path.basename(repo_path.rstrip(os.sep))
                        branch = get_current_branch(repo_path) or "DETACHED"
                        web_url = to_web_url(get_remote_url(repo_path) or "")
                        results[repo_path] = UpdateResult(
                            name=name,
                            path=repo_path,
                            web_url=web_url,
                            branch=branch,
                            changed=False,
                            commit_messages=[],
                            numstat=[],
                            notes=["Unexpected exception while updating repository."],
                            error=str(e),
                        )
                    res = results[repo_path]
                    print_report(res)
                    if res.error:
                        any_errors = True

    return 1 if any_errors else 0


def collect_repos(comfy_root: Path, plugins_dirs: List[str], include_disabled: bool) -> List[str]:
    """The ComfyUI root first, then every top-level folder of the plugin directories (junctions deduplicated)."""
    repos: List[str] = []
    if os.path.isdir(os.path.join(str(comfy_root), ".git")):
        repos.append(str(comfy_root))
    else:
        print("Warning: root path is not a git repository:", comfy_root)
    seen_repos: set[str] = set()
    for plugins_dir in plugins_dirs:
        if not os.path.isdir(plugins_dir):
            continue
        for name in sorted(os.listdir(plugins_dir)):
            if name in IGNORED_DIRS:
                continue
            path = os.path.join(plugins_dir, name)
            if not os.path.isdir(path):
                continue
            if not include_disabled and (name.lower().startswith("disabled") or name.lower().endswith(".disabled")):
                continue
            real = norm_real_path(path)
            if real in seen_repos:
                continue
            seen_repos.add(real)
            repos.append(path)
    return repos


def apply_filters(paths: List[str], only: Optional[List[str]], skip: Optional[List[str]]) -> List[str]:
    def match_any(patterns: List[str], text: str) -> bool:
        for p in patterns:
            # Support simple substrings or regex if wrapped as r/.../
            if p.startswith("r/") and p.endswith("/"):
                if re.search(p[2:-1], text):
                    return True
            elif p in text:
                return True
        return False

    out: List[str] = []
    for p in paths:
        if only and not match_any(only, p):
            continue
        if skip and match_any(skip, p):
            continue
        out.append(p)
    return out


# ------------------------- Repo update -------------------------

def update_repo(path: str, dry_run: bool = False, on_local: Optional[str] = None, on_conflict: Optional[str] = None, branch: Optional[str] = None) -> UpdateResult:
    """on_local answers the local-changes prompt ("1" replace from remote, "2" stash and re-apply, "3" skip, "4" re-clone),
    on_conflict the conflict prompt ("reset" or "skip"); None asks on the console.
    branch -- update this branch instead of the current one (BRANCH_OVERRIDES applies when it's not given)."""
    name = os.path.basename(path.rstrip(os.sep))

    web_url = to_web_url(get_remote_url(path) or "")
    requested_branch = branch  # the target branch asked by the caller; `branch` is rebound to the current one below
    branch = get_current_branch(path) or "DETACHED"

    if not os.path.isdir(os.path.join(path, ".git")):
        notes = remedy_not_git_repo(name, path)
        return UpdateResult(name, path, web_url, branch, False, [], [], notes, error="Not a git repository")

    # Save original HEAD
    old_head = get_head_commit(path)
    old_dt = get_commit_datetime(path, old_head) if old_head else None
    notes: List[str] = []

    # Fetch
    ok, out, err, note = fetch_all(path)
    if not ok:
        return UpdateResult(name, path, web_url, branch, False, [], [], ["git fetch failed"], error=(err or out).strip())
    if note:
        notes.append(note)

    # Target branch: explicit request (e.g. the GUI branch select) or BRANCH_OVERRIDES; default -- the current branch
    target = (requested_branch or "").strip() or branch_override(name, path)
    if target and target != branch:
        if dry_run:
            notes.append(f"[dry-run] Would switch branch {branch} → {target}, then update it")
            branch = target
        else:
            ok, msg = checkout_branch(path, target)
            if not ok:
                return UpdateResult(name, path, web_url, branch, False, [], [], [msg], error=msg)
            notes.append(f"Switched branch: {branch} → {target}")
            branch = target

    fork_ref = fork_upstream_ref(path, branch)
    if fork_ref:
        conflicts = predict_conflicts(path, fork_ref)
        if conflicts:
            return UpdateResult(
                name, path, web_url, branch, False, [], [],
                [f"{fork_ref} conflicts with your patches in:"] + ["  " + f for f in conflicts],
                skipped="Conflicts with upstream",
            )

    # Local changes: ask what to do before pulling (so we don't spam an error log)
    dirty, status_out, ignored_paths = repo_dirty(path)
    stashed = False

    conflicted = find_conflicted_paths(status_out) if dirty else []
    if conflicted and not dry_run:
        if name not in _PRINTED_HEADERS:
            print_repo_header(name, path, web_url, branch)
        notes.append("Unresolved merge conflict (left over from a previous run):")
        notes.extend(["  " + ln for ln in remedy_unmerged_conflict(path, conflicted)])
        if on_local == "1":
            resolution = "reset"
        else:
            resolution = ("reset" if on_conflict == "reset" else None) if on_conflict else prompt_conflict_resolution(name, path, web_url, branch, conflicted)
        if resolution is None:
            skip_notes = notes + ["Skipped due to unresolved merge conflict."]
            abort_note = abort_in_progress_operation(path)
            if abort_note:
                skip_notes.append(abort_note)
            return UpdateResult(
                name, path, web_url, branch, False, [], [],
                skip_notes, skipped="Unresolved merge conflict", error=None,
            )
        ok, msg = hard_reset_to_remote(path, branch)
        if not ok:
            return UpdateResult(name, path, web_url, branch, False, [], [], notes, error=f"Hard reset failed: {msg}")
        notes.append(msg)
        new_head = get_head_commit(path)
        changed = bool(new_head and new_head != old_head)
        commit_msgs = get_commit_messages(path, old_head, new_head) if changed else []
        numstat = get_numstat(path, old_head, new_head) if changed else []
        new_dt = get_commit_datetime(path, new_head) if new_head else old_dt
        return UpdateResult(
            name, path, web_url, branch, changed, commit_msgs, numstat, notes,
            error=None, last_update_at=_fmt_dt(new_dt), delta_from_local=_human_gap(old_dt, new_dt),
        )

    if dirty and not dry_run:
        if name not in _PRINTED_HEADERS:
            print_repo_header(name, path, web_url, branch)
        local_lines = summarize_porcelain(status_out, limit=30)
        if local_lines:
            notes.append("Local changes (git status --porcelain):")
            notes.extend(["  " + ln for ln in local_lines])
        if on_local:
            action = on_local
        elif _should_auto_merge(path, name, status_out):
            action = "2"
            notes.append("Auto-merge local changes (matched configured patterns).")
        else:
            action = prompt_local_changes_action(name, path, web_url, branch, status_out)
        if action == "3":
            return UpdateResult(
                name,
                path,
                web_url,
                branch,
                False,
                [],
                [],
                notes + ["Skipped due to local changes (user choice)."],
                skipped="Local changes present",
                error=None,
            )
        if action == "4":
            remote_url = get_remote_url(path) or ""
            ok, info = reclone_repo(path, remote_url, branch)
            if not ok:
                return UpdateResult(
                    name,
                    path,
                    web_url,
                    branch,
                    False,
                    [],
                    [],
                    notes + ["Re-clone failed."],
                    error=info,
                )

            # After re-clone, compute changes vs old_head when possible
            new_head = get_head_commit(path)
            changed = (new_head and new_head != old_head)
            commit_msgs = get_commit_messages(path, old_head, new_head) if changed else []
            numstat = get_numstat(path, old_head, new_head) if changed else []
            notes.append(info)
            new_dt = get_commit_datetime(path, new_head) if new_head else old_dt
            return UpdateResult(
                name,
                path,
                web_url,
                branch,
                changed,
                commit_msgs,
                numstat,
                notes,
                error=None,
                last_update_at=_fmt_dt(new_dt),
                delta_from_local=_human_gap(old_dt, new_dt),
            )
        if action == "1":
            ok, msg = hard_reset_to_remote(path, branch)
            if not ok:
                return UpdateResult(name, path, web_url, branch, False, [], [], notes, error=f"Hard reset failed: {msg}")
            notes.append(msg)
            new_head = get_head_commit(path)
            changed = bool(new_head and new_head != old_head)
            commit_msgs = get_commit_messages(path, old_head, new_head) if changed else []
            numstat = get_numstat(path, old_head, new_head) if changed else []
            new_dt = get_commit_datetime(path, new_head) if new_head else old_dt
            return UpdateResult(
                name, path, web_url, branch, changed, commit_msgs, numstat, notes,
                error=None, last_update_at=_fmt_dt(new_dt), delta_from_local=_human_gap(old_dt, new_dt),
            )
        if action == "2":
            stash_msg = f"comfyui-updater {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
            ok, out, err = run_git(["stash", "push", "-u", "-m", stash_msg], cwd=path)
            if not ok:
                return UpdateResult(
                    name, path, web_url, branch, False, [], [], notes, error=f"git stash failed: {(err or out).strip()}"
                )
            if "no local changes" in (out + err).lower():
                notes.append("No stash created (no local changes to save).")
            else:
                stashed = True
                notes.append(f"Stashed local changes: {stash_msg}")
    elif ignored_paths and not dry_run:
        ok, err_msg = clean_ignored_changes(path, ignored_paths)
        if ok:
            notes.append("Ignored local changes discarded (cache files).")
        elif err_msg:
            notes.append("Failed to discard ignored local changes: " + err_msg)

    # Pull
    pull_args = ["rebase", fork_ref] if fork_ref else ["pull", "--rebase"]
    if dry_run:
        notes.append("[dry-run] Would run: git " + " ".join(shlex.quote(a) for a in pull_args))
        changed = False
        commit_msgs: List[str] = []
        numstat: List[Tuple[int, int, str]] = []
    else:
        if fork_ref and run_git(["rev-list", "--count", f"HEAD..{fork_ref}"], cwd=path)[1].strip() != "0":
            backup = f"pre-upstream-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
            run_git(["branch", backup], cwd=path)
            notes.append(f"Backup branch of your patches: {backup}")
        ok, out, err = run_git(pull_args, cwd=path)
        if not ok:
            if fork_ref:
                abort_in_progress_operation(path)
            _, status_out2, _ = repo_dirty(path)
            conflicted2 = find_conflicted_paths(status_out2)
            if conflicted2 and (rebase_in_progress(path) or merge_in_progress(path)):
                if name not in _PRINTED_HEADERS:
                    print_repo_header(name, path, web_url, branch)
                notes.append("Pull hit a merge conflict:")
                notes.extend(["  " + ln for ln in remedy_unmerged_conflict(path, conflicted2)])
                resolution = ("reset" if on_conflict == "reset" else None) if on_conflict else prompt_conflict_resolution(name, path, web_url, branch, conflicted2)
                if resolution is None:
                    skip_notes = notes + ["Skipped due to unresolved merge conflict."]
                    abort_note = abort_in_progress_operation(path)
                    if abort_note:
                        skip_notes.append(abort_note)
                    return UpdateResult(
                        name, path, web_url, branch, False, [], [],
                        skip_notes, skipped="Unresolved merge conflict", error=None,
                    )
                ok2, msg2 = hard_reset_to_remote(path, branch)
                if not ok2:
                    return UpdateResult(name, path, web_url, branch, False, [], [], notes, error=f"Hard reset failed: {msg2}")
                notes.append(msg2)
                new_head = get_head_commit(path)
                changed = bool(new_head and new_head != old_head)
                commit_msgs = get_commit_messages(path, old_head, new_head) if changed else []
                numstat = get_numstat(path, old_head, new_head) if changed else []
                new_dt = get_commit_datetime(path, new_head) if new_head else old_dt
                return UpdateResult(
                    name, path, web_url, branch, changed, commit_msgs, numstat, notes,
                    error=None, last_update_at=_fmt_dt(new_dt), delta_from_local=_human_gap(old_dt, new_dt),
                )
            else:
                tips = remedy_pull_failure(out, err)
                combined = (out or "") + "\n" + (err or "")
                conflict_paths = extract_conflict_paths(combined)
                if conflict_paths:
                    tips = tips + ["Conflicting paths:"] + [f"  {p}" for p in conflict_paths]
                return UpdateResult(
                    name,
                    path,
                    web_url,
                    branch,
                    False,
                    [],
                    [],
                    tips,
                    error=f"git {pull_args[0]} failed: {(err or out).strip()}",
                )

        if stashed:
            ok, out, err = run_git(["stash", "pop"], cwd=path)
            if not ok:
                notes.append("Stash pop reported conflicts; resolve manually (stash likely kept).")
                details = (err or out).strip()
                if details:
                    notes.append("stash pop output: " + details)
                conflict_paths = extract_conflict_paths((out or "") + "\n" + (err or ""))
                if conflict_paths:
                    notes.append("stash pop conflicting paths:")
                    notes.extend(["  " + p for p in conflict_paths])
            else:
                notes.append("Restored local changes (stash pop).")

        # New HEAD
        new_head = get_head_commit(path)
        changed = (new_head and new_head != old_head)
        if changed:
            commit_msgs = get_commit_messages(path, old_head, new_head)
            numstat = get_numstat(path, old_head, new_head)
        else:
            commit_msgs = []
            numstat = []

    new_head = get_head_commit(path)
    new_dt = get_commit_datetime(path, new_head) if new_head else old_dt
    return UpdateResult(
        name,
        path,
        web_url,
        branch or "",
        changed,
        commit_msgs,
        numstat,
        notes,
        error=None,
        last_update_at=_fmt_dt(new_dt),
        delta_from_local=_human_gap(old_dt, new_dt),
    )


def repo_status(path: str, fetch: bool = True) -> Dict[str, object]:
    """One JSON-friendly row for a repository: branch, ahead/behind of the upstream, local changes, last commit."""
    name = os.path.basename(path.rstrip(os.sep))
    info: Dict[str, object] = {
        "name": name, "path": path, "web_url": "", "branch": "", "state": "ok", "behind": 0, "ahead": 0,
        "dirty": 0, "dirty_lines": [], "last_date": "", "last_subject": "", "error": "",
        "disabled": name.lower().startswith("disabled") or name.lower().endswith(".disabled"),
    }
    if not os.path.isdir(os.path.join(path, ".git")):
        info["state"] = "not-git"
        return info
    info["web_url"] = to_web_url(get_remote_url(path) or "")
    info["commit_base"] = info["web_url"]  # commits are linked as <commit_base>/commit/<hash>
    info["branch"] = get_current_branch(path) or "DETACHED"
    info["branches"] = list_remote_branches(path)  # local refs only, no network
    if fetch:
        ok, out, err, info["error"] = fetch_all(path, env=NO_PROMPT_ENV, timeout=90)
        if not ok:
            info["error"] = (err or out).strip()[-300:]
            info["state"] = "fetch-failed"
            info["fix_refs"] = sorted(set(re.findall(r"cannot lock ref '(refs/remotes/[^']+)'", err + out)))
    dirty, status_out, _ignored = repo_dirty(path)
    if dirty:
        info["dirty"] = len([l for l in status_out.splitlines() if l.strip()])
        info["dirty_lines"] = summarize_porcelain(status_out, limit=30)
    ok, out, _ = run_git(["log", "-1", "--format=%cI%x09%s"], cwd=path)
    if ok and "\t" in out:
        info["last_date"], info["last_subject"] = out.strip().split("\t", 1)
    fork_ref = fork_upstream_ref(path, info["branch"])
    info["fork"] = bool(fork_ref)
    info["upstream"] = fork_ref
    ok, out, _ = run_git(["rev-list", "--left-right", "--count", f"HEAD...{fork_ref or '@{u}'}"], cwd=path)
    if ok and len(out.split()) == 2:
        info["ahead"], info["behind"] = (int(x) for x in out.split())
        if info["state"] == "ok" and fork_ref:
            # your patches are always ahead of upstream; only new upstream commits matter
            info["conflicts"] = predict_conflicts(path, fork_ref) if info["behind"] else []
            info["state"] = "conflict" if info["conflicts"] else "behind" if info["behind"] else "up-to-date"
        elif info["state"] == "ok":
            info["state"] = "diverged" if info["ahead"] and info["behind"] else "behind" if info["behind"] else "ahead" if info["ahead"] else "up-to-date"
    elif info["state"] == "ok":
        info["state"] = "no-upstream"
    return info


def incoming_changes(path: str, limit: int = 60) -> Dict[str, object]:
    """Commits the upstream has that HEAD does not, and the files they touch."""
    fork_ref = fork_upstream_ref(path, get_current_branch(path) or "")
    target = fork_ref or "@{u}"
    ok, out, err = run_git(["log", f"--max-count={limit}", "--format=%h %cs %s", f"HEAD..{target}"], cwd=path)
    commits = [l for l in out.splitlines() if l.strip()] if ok else []
    ok2, out2, _ = run_git(["diff", "--numstat", f"HEAD...{target}"], cwd=path)
    files = []
    for l in (out2.splitlines() if ok2 else [])[:200]:
        parts = l.split("\t", 2)
        if len(parts) == 3:
            files.append({"added": parts[0], "deleted": parts[1], "path": parts[2]})
    conflicts = predict_conflicts(path, fork_ref) if fork_ref and commits else []
    return {"commits": commits, "files": files, "conflicts": conflicts, "error": "" if ok else (err or out).strip()[-300:]}


def repo_graph(path: str, limit: int = 80, tips: tuple = ()) -> Dict[str, object]:
    """Newest commits reachable from `tips` (default: HEAD and its upstream), with parents and ref labels for drawing the branch graph."""
    tips = tips or ("HEAD", "@{u}", fork_upstream_ref(path, get_current_branch(path) or ""))
    refs = [r for r in tips if r and run_git(["rev-parse", "--verify", "--quiet", r], cwd=path)[0]]
    ok, out, err = run_git(["log", f"--max-count={limit}", "--topo-order", "--format=%h%x1f%p%x1f%cs%x1f%D%x1f%s", *refs], cwd=path)
    commits = []
    for line in out.splitlines() if ok else []:
        h, parents, date, refs_label, subject = line.split("\x1f", 4)
        commits.append({"hash": h, "parents": parents.split(), "date": date, "refs": [x.strip() for x in refs_label.split(",") if x.strip()], "subject": subject})
    return {"commits": commits, "error": "" if ok else (err or out).strip()[-300:]}


def result_to_dict(res: UpdateResult) -> Dict[str, object]:
    cur = get_current_branch(res.path)  # a branch switch changes the answer
    if cur:
        res.branch = cur
    return {
        "name": res.name, "path": res.path, "branch": res.branch, "changed": res.changed, "skipped": res.skipped or "", "error": res.error or "",
        "commits": res.commit_messages, "files": [{"added": a, "deleted": d, "path": p} for a, d, p in res.numstat],
        "notes": res.notes, "last_update_at": res.last_update_at or "",
    }


# ------------------------- Git helpers -------------------------

NO_PROMPT_ENV = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}  # a missing / private repo must fail, not wait for a password


def run_git(args: List[str], cwd: str, env: Optional[Dict[str, str]] = None, timeout: Optional[int] = None) -> Tuple[bool, str, str]:
    try:
        proc = subprocess.run(
            ["git", *args], cwd=cwd,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
            env=env, check=False, timeout=timeout,
        )
        out = proc.stdout.decode("utf-8", errors="replace")
        err = proc.stderr.decode("utf-8", errors="replace")
        return proc.returncode == 0, out, err
    except FileNotFoundError:
        return False, "", "Git not found in PATH. Install Git."
    except subprocess.TimeoutExpired:
        return False, "", f"git did not finish in {timeout}s"


def fetch_all(path: str, extra: Tuple[str, ...] = (), env: Optional[Dict[str, str]] = None, timeout: Optional[int] = None) -> Tuple[bool, str, str, str]:
    """`git fetch --all --tags` -> (ok, out, err, note). Tags that the remote moved to other commits make git fail although
    the branches are fine: then the fetch is repeated without tags, the local tags stay as they are and `note` says so."""
    base = ["-c", "maintenance.auto=false", "-c", "gc.auto=0", "fetch", "--all", *extra]
    ok, out, err = run_git([*base, "--tags"], cwd=path, env=env, timeout=timeout)
    moved = (out + err).count("(would clobber existing tag)")
    if ok or not moved:
        return ok, out, err, ""
    ok, out, err = run_git([*base, "--no-tags"], cwd=path, env=env, timeout=timeout)
    return ok, out, err, f"the remote moved {moved} existing tag(s); the local tags were kept" if ok else ""


def fork_upstream_ref(path: str, branch: str) -> str:
    """`<remote>/<branch>` of the original repository when this is a fork with your own patches, else "".
    The original is the `upstream` remote, or `origin` when the branch tracks some other remote (e.g. `fork`)."""
    ok, out, _ = run_git(["remote"], cwd=path)
    remotes = out.split() if ok else []
    if "upstream" in remotes:
        remote = "upstream"
    elif "origin" in remotes and branch and run_git(["config", "--get", f"branch.{branch}.remote"], cwd=path)[1].strip() not in ("", "origin"):
        remote = "origin"
    else:
        return ""
    for b in (branch, "main", "master"):
        if run_git(["rev-parse", "--verify", "--quiet", f"{remote}/{b}"], cwd=path)[0]:
            return f"{remote}/{b}"
    return ""


def predict_conflicts(path: str, ref: str) -> List[str]:
    """Files that would conflict when HEAD is merged with ref; the working tree is not touched."""
    ok, out, _ = run_git(["merge-tree", "--write-tree", "--name-only", "--no-messages", "HEAD", ref], cwd=path)
    if ok:
        return []
    lines = out.splitlines()[1:]
    return lines[:lines.index("")] if "" in lines else lines


def repo_dirty(path: str) -> Tuple[bool, str, List[str]]:
    # Ignore untracked files in the "local changes" prompt to keep logs short.
    # Conflicting/untracked paths that block a pull are still captured from git pull output.
    ok, out, err = run_git(["status", "--porcelain", "--untracked-files=no"], cwd=path)
    if not ok:
        return False, (err or out).strip(), []
    kept_lines, _ignored_lines, ignored_paths = filter_porcelain(out)
    return bool(kept_lines), "\n".join(kept_lines).strip(), ignored_paths


def summarize_porcelain(status_out: str, limit: int = 30) -> List[str]:
    lines = [ln.rstrip() for ln in status_out.splitlines() if ln.strip()]
    if not lines:
        return []
    if len(lines) <= limit:
        return lines
    return lines[:limit] + [f"... (+{len(lines) - limit} more)"]


_IGNORED_STATUS_REGEX = [re.compile(p) for p in LOCAL_CHANGES_IGNORE_PATTERNS]
_AUTO_MERGE_REPOS: List[Tuple[re.Pattern, List[re.Pattern]]] = []


def _extract_porcelain_path(line: str) -> str:
    if len(line) < 3:
        return ""
    # Porcelain format: XY<space>path (status is 2 chars). Some outputs may omit leading space.
    if len(line) >= 4 and line[2] == " ":
        raw = line[3:].strip()
    else:
        parts = line.strip().split(maxsplit=1)
        if len(parts) < 2:
            return ""
        raw = parts[1].strip()
    if " -> " in raw:
        raw = raw.split(" -> ", 1)[-1].strip()
    if raw.startswith('"') and raw.endswith('"') and len(raw) >= 2:
        raw = _decode_git_quoted_path(raw[1:-1])
    return raw


def _decode_git_quoted_path(value: str) -> str:
    """
    Decode git's C-style quoted path (used by `git status --porcelain`).
    Handles octal escapes like \\343\\200\\220 and common escaped chars.
    """
    chunks: List[int] = []
    i = 0
    while i < len(value):
        ch = value[i]
        if ch != "\\":
            chunks.extend(ch.encode("utf-8", errors="surrogatepass"))
            i += 1
            continue
        if i + 1 >= len(value):
            chunks.append(ord("\\"))
            i += 1
            continue

        nxt = value[i + 1]
        # Git uses 3-digit octal escapes for non-ASCII bytes in quoted paths.
        if i + 3 < len(value) and value[i + 1:i + 4].isdigit() and all(c in "01234567" for c in value[i + 1:i + 4]):
            chunks.append(int(value[i + 1:i + 4], 8))
            i += 4
            continue
        if nxt == "n":
            chunks.append(ord("\n"))
            i += 2
            continue
        if nxt == "t":
            chunks.append(ord("\t"))
            i += 2
            continue
        if nxt in {'\\', '"'}:
            chunks.append(ord(nxt))
            i += 2
            continue

        # Unknown escape: keep literal char after backslash.
        chunks.extend(nxt.encode("utf-8", errors="surrogatepass"))
        i += 2

    return bytes(chunks).decode("utf-8", errors="replace")


def _is_ignored_status_path(path: str) -> bool:
    if not path:
        return False
    norm = path.replace("\\", "/")
    return any(rx.search(norm) for rx in _IGNORED_STATUS_REGEX)


def _compile_auto_merge_patterns() -> None:
    global _AUTO_MERGE_REPOS
    compiled: List[Tuple[re.Pattern, List[re.Pattern]]] = []
    for k, v in LOCAL_CHANGES_AUTO_MERGE.items():
        try:
            repo_rx = re.compile(k)
        except re.error:
            continue
        path_rxs: List[re.Pattern] = []
        for p in v:
            try:
                path_rxs.append(re.compile(p))
            except re.error:
                continue
        if path_rxs:
            compiled.append((repo_rx, path_rxs))
    _AUTO_MERGE_REPOS = compiled


def _get_auto_merge_patterns(repo_path: str, repo_name: str) -> List[re.Pattern]:
    patterns: List[re.Pattern] = []
    for rx, pats in _AUTO_MERGE_REPOS:
        if rx.search(repo_name) or rx.search(repo_path):
            patterns.extend(pats)
    return patterns


def _should_auto_merge(repo_path: str, repo_name: str, status_out: str) -> bool:
    patterns = _get_auto_merge_patterns(repo_path, repo_name)
    if not patterns:
        return False
    paths: List[str] = []
    for line in status_out.splitlines():
        if not line.strip():
            continue
        p = _extract_porcelain_path(line)
        if p:
            paths.append(p.replace("\\", "/"))
    if not paths:
        return False
    for p in paths:
        if not any(rx.search(p) for rx in patterns):
            return False
    return True


def _extract_status_paths(status_out: str) -> List[str]:
    paths: List[str] = []
    for line in status_out.splitlines():
        if not line.strip():
            continue
        p = _extract_porcelain_path(line)
        if p:
            paths.append(p.replace("\\", "/"))
    seen: set[str] = set()
    uniq: List[str] = []
    for p in paths:
        if p not in seen:
            uniq.append(p)
            seen.add(p)
    return uniq


def _maybe_prompt_add_auto_merge(repo_name: str, repo_path: str, status_out: str) -> None:
    if not sys.stdin.isatty():
        return
    if not UPDATE_CONFIG_PATH:
        return
    paths = _extract_status_paths(status_out)
    if not paths:
        return
    repo_rx = re.escape(repo_name)

    path_patterns: List[str] = []
    for p in paths:
        default_path = p
        print(f"\tPath: {p}")
        try:
            prx = input("\tPath regex (Enter=use exact, '-'=skip): ").strip()
        except (EOFError, KeyboardInterrupt):
            return
        if prx == "-":
            continue
        if prx == "":
            prx = default_path
        if prx.strip() == "":
            continue
        path_patterns.append(prx)

    if not path_patterns:
        return

    cfg = UPDATE_CONFIG if isinstance(UPDATE_CONFIG, dict) else {}
    raw = cfg.get("local_changes_auto_merge")
    if not isinstance(raw, dict):
        raw = {}
    existing = raw.get(repo_rx)
    if isinstance(existing, list):
        merged = [p for p in existing if isinstance(p, str)]
    else:
        merged = []
    for p in path_patterns:
        if p not in merged:
            merged.append(p)
    raw[repo_rx] = merged
    cfg["local_changes_auto_merge"] = raw
    UPDATE_CONFIG.update(cfg)
    write_update_config(UPDATE_CONFIG_PATH, UPDATE_CONFIG)
    apply_update_config(UPDATE_CONFIG)
    print("\tSaved auto-merge rule.")


def filter_porcelain(status_out: str) -> Tuple[List[str], List[str], List[str]]:
    kept: List[str] = []
    ignored: List[str] = []
    ignored_paths: List[str] = []
    for line in status_out.splitlines():
        if not line.strip():
            continue
        p = _extract_porcelain_path(line)
        if _is_ignored_status_path(p):
            ignored.append(line.rstrip())
            ignored_paths.append(p)
        else:
            kept.append(line.rstrip())
    return kept, ignored, ignored_paths


def clean_ignored_changes(path: str, ignored_paths: List[str]) -> Tuple[bool, str]:
    if not ignored_paths:
        return True, ""
    ok, out, err = run_git(["checkout", "--", *ignored_paths], cwd=path)
    return ok, (err or out).strip()


# Porcelain status codes meaning "unresolved merge conflict" (e.g. from a botched
# `git stash pop` or interrupted merge/rebase in a previous run).
_CONFLICT_CODES = {"UU", "AA", "DD", "AU", "UA", "DU", "UD"}


def find_conflicted_paths(status_out: str) -> List[str]:
    paths: List[str] = []
    for line in status_out.splitlines():
        if len(line) < 2 or line[:2] not in _CONFLICT_CODES:
            continue
        p = _extract_porcelain_path(line)
        if p:
            paths.append(p)
    return paths


def rebase_in_progress(path: str) -> bool:
    git_dir = os.path.join(path, ".git")
    return os.path.isdir(os.path.join(git_dir, "rebase-apply")) or os.path.isdir(os.path.join(git_dir, "rebase-merge"))


def merge_in_progress(path: str) -> bool:
    return os.path.isfile(os.path.join(path, ".git", "MERGE_HEAD"))


def abort_in_progress_operation(path: str) -> Optional[str]:
    """Best-effort cleanup so skipping a conflict doesn't leave the repo stuck mid-rebase/merge
    for the next run."""
    if rebase_in_progress(path):
        ok, _, _ = run_git(["rebase", "--abort"], cwd=path, env=_NO_EDITOR_ENV)
        return "Aborted the in-progress rebase (repo restored to its pre-rebase state)." if ok else None
    if merge_in_progress(path):
        ok, _, _ = run_git(["merge", "--abort"], cwd=path, env=_NO_EDITOR_ENV)
        return "Aborted the in-progress merge (repo restored to its pre-merge state)." if ok else None
    return None


_NO_EDITOR_ENV = dict(os.environ, GIT_EDITOR="true", GIT_SEQUENCE_EDITOR="true")


def hard_reset_to_remote(path: str, branch: str, remote: str = "origin") -> Tuple[bool, str]:
    """Unconditionally forget all local commits/edits and match the remote branch exactly.
    Aborts any in-progress rebase/merge first, so it works no matter what state the
    conflict left the repo in."""
    abort_note = abort_in_progress_operation(path)

    ok, out, err = run_git(["fetch", remote], cwd=path)
    if not ok:
        return False, f"git fetch failed: {(err or out).strip()}"

    ref = f"{remote}/{branch}" if branch and branch != "DETACHED" else f"{remote}/HEAD"
    ok, out, err = run_git(["reset", "--hard", ref], cwd=path)
    if not ok:
        return False, f"git reset --hard {ref} failed: {(err or out).strip()}"

    ok, out, err = run_git(["clean", "-fd"], cwd=path)
    if not ok:
        return False, f"git clean -fd failed: {(err or out).strip()}"

    msg = f"Hard reset to {ref} (all local commits/edits discarded)."
    if abort_note:
        msg = abort_note + " " + msg
    return True, msg


def extract_conflict_paths(git_output: str, limit: int = 40) -> List[str]:
    """
    Best-effort extraction of file paths from common Git conflict messages.
    Useful to show which files are blocking the update.
    """
    out = git_output or ""
    paths: List[str] = []

    if "would be overwritten by merge" in out.lower():
        in_list = False
        for line in out.splitlines():
            l = line.rstrip("\r\n")
            if "would be overwritten by merge" in l.lower():
                in_list = True
                continue
            if in_list:
                if not l.strip():
                    break
                if l.lstrip().lower().startswith(("please", "aborting", "hint:")):
                    break
                candidate = l.strip()
                if candidate:
                    paths.append(candidate)
                    if len(paths) >= limit:
                        break

    if len(paths) < limit:
        m = re.compile(r"^CONFLICT .* in (.+)$")
        for line in out.splitlines():
            mm = m.match(line.strip())
            if mm:
                paths.append(mm.group(1).strip())
                if len(paths) >= limit:
                    break

    if len(paths) < limit and "untracked working tree files would be overwritten" in out.lower():
        in_list = False
        for line in out.splitlines():
            l = line.rstrip("\r\n")
            if "untracked working tree files would be overwritten" in l.lower():
                in_list = True
                continue
            if in_list:
                if not l.strip():
                    break
                candidate = l.strip()
                if candidate and not candidate.lower().startswith(("please", "aborting", "hint:")):
                    paths.append(candidate)
                    if len(paths) >= limit:
                        break

    seen = set()
    uniq: List[str] = []
    for p in paths:
        if p not in seen:
            uniq.append(p)
            seen.add(p)
    return uniq


def print_repo_header(name: str, path: str, web_url: str, branch: str) -> None:
    title = f"{C.BOLD}{C.CYAN}{name}{C.RESET}"
    print(title)

    if web_url:
        print(f"\t-> {C.MAGENTA}{web_url}{C.RESET}")
    else:
        print(f"\t(local path: {path})")

    if branch:
        print(f"\t-> branch: {C.YELLOW}{branch}{C.RESET}")
    _PRINTED_HEADERS.add(name)


def prompt_local_changes_action(name: str, path: str, web_url: str, branch: str, status_out: str) -> str:
    if name not in _PRINTED_HEADERS:
        print_repo_header(name, path, web_url, branch)
    print(f"\t{C.YELLOW}Local changes detected.{C.RESET}")
    print(f"\t   Path: {path}")
    preview = summarize_porcelain(status_out, limit=12)
    if preview:
        print(f"\t   {C.GRAY}git status --porcelain:{C.RESET}")
        for ln in preview:
            print(f"\t   {C.GRAY}{ln}{C.RESET}")

    print("\tChoose an action:")
    print("\t  1 - replace from remote (discard local changes)")
    print("\t  2 - merge with local changes (update, then re-apply my changes)")
    print("\t  3 - skip this repository and continue")
    print("\t  4 - re-clone repository (overwrite folder completely)")
    print("\t  7 - add auto-merge rules for these files")

    if not sys.stdin.isatty():
        print(f"\t{C.GRAY}stdin is not interactive; defaulting to option 3 (skip).{C.RESET}")
        return "3"

    while True:
        try:
            choice = input("\tYour choice (default 3): ").strip() or "3"
        except (EOFError, KeyboardInterrupt):
            return "3"
        if choice == "7":
            _maybe_prompt_add_auto_merge(name, path, status_out)
            if _should_auto_merge(path, name, status_out):
                return "2"
            continue
        if choice in {"1", "2", "3", "4"}:
            return choice
        print("\tPlease enter 1, 2, 3, 4, or 7.")

def prompt_conflict_resolution(name: str, path: str, web_url: str, branch: str, conflicted: List[str]) -> Optional[str]:
    if name not in _PRINTED_HEADERS:
        print_repo_header(name, path, web_url, branch)
    print(f"\t{C.RED}Unresolved merge conflict (left over from a previous run):{C.RESET}")
    print(f"\t   Path: {path}")
    for f in conflicted:
        print(f"\t   {C.GRAY}UU {f}{C.RESET}")

    print("\tChoose how to resolve:")
    print("\t  1 - hard reset to remote (forget ALL local changes/commits, match origin exactly)")
    print("\t  2 - skip this repository (resolve manually, see notes above)")

    if not sys.stdin.isatty():
        print(f"\t{C.GRAY}stdin is not interactive; defaulting to option 2 (skip).{C.RESET}")
        return None

    while True:
        try:
            choice = input("\tYour choice (default 2): ").strip() or "2"
        except (EOFError, KeyboardInterrupt):
            return None
        if choice == "1":
            return "reset"
        if choice == "2":
            return None
        print("\tPlease enter 1 or 2.")


def reclone_repo(path: str, remote_url: str, branch: str) -> Tuple[bool, str]:
    """
    Re-clone the repository into the same folder name:
      1) clone into a temp folder in parent dir
      2) rename current folder to .bak_<timestamp>
      3) rename temp -> original
      4) delete backup
    """
    if not remote_url:
        return False, "Missing remote URL (origin)."

    parent = os.path.dirname(path.rstrip(os.sep))
    base = os.path.basename(path.rstrip(os.sep))
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    tmp = os.path.join(parent, f"{base}.tmp_clone_{ts}")
    bak = os.path.join(parent, f"{base}.bak_{ts}")

    clone_args = ["clone", "--no-tags", "--depth", "1"]
    if branch and branch != "DETACHED":
        clone_args += ["--branch", branch]
    clone_args += [remote_url, tmp]

    ok, out, err = run_git(clone_args, cwd=parent)
    if not ok:
        try:
            if os.path.isdir(tmp):
                shutil.rmtree(tmp, ignore_errors=True)
        except Exception:
            pass
        return False, (err or out).strip() or "git clone failed"

    try:
        os.replace(path, bak)
    except Exception as e:
        try:
            if os.path.isdir(tmp):
                shutil.rmtree(tmp, ignore_errors=True)
        except Exception:
            pass
        return False, f"Failed to rename existing folder to backup: {e}"

    try:
        os.replace(tmp, path)
    except Exception as e:
        # Attempt rollback
        try:
            os.replace(bak, path)
        except Exception:
            pass
        try:
            if os.path.isdir(tmp):
                shutil.rmtree(tmp, ignore_errors=True)
        except Exception:
            pass
        return False, f"Failed to move fresh clone into place: {e}"

    try:
        shutil.rmtree(bak, ignore_errors=True)
    except Exception:
        pass

    return True, "Repository re-cloned (local folder overwritten)."


def get_remote_url(path: str, remote: str = "origin") -> str:
    ok, out, _ = run_git(["config", f"--get", f"remote.{remote}.url"], cwd=path)
    return out.strip() if ok else ""


def to_web_url(remote_url: str) -> str:
    u = remote_url.strip()
    if u.startswith("git@github.com:"):
        u = u.replace("git@github.com:", "https://github.com/")
    if u.endswith(".git"):
        u = u[:-4]
    return u


def get_current_branch(path: str) -> str:
    ok, out, _ = run_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=path)
    if ok:
        return out.strip()
    return ""


def get_head_commit(path: str) -> str:
    ok, out, _ = run_git(["rev-parse", "HEAD"], cwd=path)
    return out.strip() if ok else ""


def list_remote_branches(path: str) -> List[str]:
    """Remote branch names (remote prefixes stripped, /HEAD pointers dropped), deduplicated."""
    ok, out, _ = run_git(["for-each-ref", "--format=%(refname:short)", "refs/remotes"], cwd=path)
    if not ok:
        return []
    names: List[str] = []
    for line in out.splitlines():
        line = line.strip()
        if "/" not in line or line.endswith("/HEAD"):
            continue
        name = line.split("/", 1)[1]
        if name and name not in names:
            names.append(name)
    return names


def checkout_branch(path: str, branch: str) -> Tuple[bool, str]:
    """Check out a branch, creating a local tracking branch from <remote>/<branch> when it doesn't exist yet."""
    ok, out, err = "", "", ""
    if run_git(["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], cwd=path)[0]:
        ok, out, err = run_git(["checkout", branch], cwd=path)
    else:
        for remote in ("origin", "upstream"):
            if run_git(["rev-parse", "--verify", "--quiet", f"refs/remotes/{remote}/{branch}"], cwd=path)[0]:
                ok, out, err = run_git(["checkout", "-b", branch, f"refs/remotes/{remote}/{branch}"], cwd=path)
                break
        if not ok and not out and not err:  # nothing matched at all
            return False, f"Branch '{branch}' not found locally or on the remote. Available remote branches: {', '.join(list_remote_branches(path)[:30]) or 'none'}"
    if not ok:
        return False, f"git checkout {branch} failed: {(err or out).strip()}"
    return True, ""


def branch_override(name: str, path: str) -> str:
    """BRANCH_OVERRIDES lookup: exact name/path match first, then a regex key (see the header examples)."""
    for key, val in BRANCH_OVERRIDES.items():
        if not isinstance(val, str) or not val.strip():
            continue
        if key in (name, path):
            return val.strip()
        try:
            if re.search(key, name) or re.search(key, path):
                return val.strip()
        except re.error:
            continue
    return ""


def checkout_commit(path: str, commit: str) -> Tuple[bool, str]:
    """Reset a repo to a specific commit (git reset --hard <commit>).
    Returns (ok, message)."""
    commit = commit.strip()
    if not commit:
        return False, "Empty commit hash"
    ok, out, err = run_git(["rev-parse", "--verify", "--quiet", f"refs/{commit}"], cwd=path)
    if not ok:
        ok, out, err = run_git(["rev-parse", "--verify", "--quiet", commit], cwd=path)
    if not ok:
        return False, f"Commit '{commit[:8]}' not found"
    sha = out.strip()[:8]
    ok, out, err = run_git(["reset", "--hard", commit], cwd=path)
    if not ok:
        return False, f"git reset --hard {sha} failed: {(err or out).strip()}"
    branch = get_current_branch(path) or "DETACHED"
    return True, f"Reset to {sha} on {branch}"


def fix_ref_lock(path: str, refs: List[str]) -> str:
    """Delete the local remote-tracking refs that clash by letter case (a/Foo vs a/foo share one file on Windows); the next fetch recreates them."""
    ok, out, err = run_git(["for-each-ref", "--format=%(refname)", "refs/remotes/"], cwd=path)
    if not ok:
        return f"git for-each-ref failed: {(err or out).strip()}"
    wanted = {r.lower() for r in refs}
    clashing = [r for r in out.splitlines() if r.lower() in wanted]
    for ref in clashing:
        run_git(["update-ref", "-d", ref], cwd=path)
    return f"Deleted {len(clashing)} local ref(s): " + ", ".join(clashing)


def get_commit_datetime(path: str, rev: str = "HEAD") -> Optional[datetime]:
    if not rev:
        return None
    ok, out, _ = run_git(["show", "-s", "--format=%cI", rev], cwd=path)
    if not ok:
        return None
    ts = out.strip()
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def _fmt_dt(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    try:
        return dt.astimezone().strftime("%Y-%m-%d %H:%M")
    except Exception:
        return dt.strftime("%Y-%m-%d %H:%M")


def _human_delta_seconds(seconds: float) -> str:
    total = int(round(abs(seconds)))
    if total == 0:
        return "0 days"
    days = total // 86400
    if days >= 365:
        years = max(1, days // 365)
        return f"{years} year" if years == 1 else f"{years} years"
    if days >= 30:
        months = max(1, days // 30)
        return f"{months} month" if months == 1 else f"{months} months"
    if days >= 1:
        return f"{days} day" if days == 1 else f"{days} days"
    hours = total // 3600
    if hours >= 1:
        return f"{hours} hour" if hours == 1 else f"{hours} hours"
    mins = total // 60
    if mins >= 1:
        return f"{mins} min"
    return f"{total} sec"


def _human_gap(local_dt: Optional[datetime], latest_dt: Optional[datetime]) -> Optional[str]:
    if local_dt is None or latest_dt is None:
        return None
    return _human_delta_seconds((latest_dt - local_dt).total_seconds())


def get_commit_messages(path: str, old: str, new: str) -> List[str]:
    if not old or not new:
        return []
    ok, out, _ = run_git(["log", "--pretty=format:%s", f"{old}..{new}"], cwd=path)
    if not ok:
        return []
    return [line.strip() for line in out.splitlines() if line.strip()]


def get_numstat(path: str, old: str, new: str) -> List[Tuple[int, int, str]]:
    if not old or not new:
        return []
    ok, out, _ = run_git(["diff", "--numstat", f"{old}..{new}"], cwd=path)
    if not ok:
        return []
    items: List[Tuple[int, int, str]] = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) == 3:
            a, d, p = parts
            try:
                added = int(a) if a.isdigit() else 0
                deleted = int(d) if d.isdigit() else 0
            except ValueError:
                added, deleted = 0, 0
            items.append((added, deleted, p))
    return items


# ------------------------- Remedies -------------------------

def remedy_not_git_repo(name: str, path: str) -> List[str]:
    return [
        "Fix suggestions:",
        "  * Initialize repository: git init; git remote add origin <URL>; git fetch; git checkout <branch>",
        "  * Or set REMOTE_OVERRIDES for this name/path and clone/init manually.",
        "  * If it's just an unpacked folder without git, consider deleting and reinstall via git clone.",
        'Script hint: REMOTE_OVERRIDES["%s"] = "https://github.com/user/%s.git"' % (name, name),
    ]


def remedy_unmerged_conflict(path: str, conflicted: List[str]) -> List[str]:
    if rebase_in_progress(path):
        cause = "a 'git pull --rebase' from a previous run was interrupted mid-rebase"
    elif merge_in_progress(path):
        cause = "a 'git merge'/'git pull' from a previous run was interrupted mid-merge"
    else:
        cause = "a 'git stash pop' from a previous run conflicted and was never resolved"

    lines = [
        f"This repo has unresolved merge conflicts (status 'UU'), most likely because {cause}.",
        "A new 'git stash'/'git pull' can't run until this is resolved. Conflicting file(s):",
    ]
    for f in conflicted:
        lines.append(f"  {f}")
    lines += [
        "Easiest fix: pick 'hard reset to remote' at the prompt below (forgets all local",
        "commits/edits for this repo and matches origin exactly).",
        "Manual fix instead:",
        f'  cd "{path}"',
        "  git rebase --abort   # or: git merge --abort   (whichever applies)",
        "  git reset --hard origin/<branch>",
        "  git clean -fd",
    ]
    return lines


def remedy_pull_failure(out: str, err: str) -> List[str]:
    text = (out + "\n" + err).lower()
    tips = ["What you can try:"]
    if "would be overwritten by merge" in text or "local changes" in text:
        tips += [
            "  * You have local edits. Set on_local_changes policy: 'stash' | 'commit' | 'reset' | 'skip' | 'abort'",
        ]
    if "divergent branches" in text or "rebase" in text:
        tips += [
            "  * Branches diverged. Try pull_method='rebase' or resolve conflicts manually.",
        ]
    if "couldn't find remote ref" in text or "repository not found" in text:
        tips += [
            "  * Check branch/URL existence. Consider BRANCH_OVERRIDES or REMOTE_OVERRIDES.",
        ]
    if "permission denied" in text or "authenticat" in text:
        tips += [
            "  * Auth issues. Verify SSH keys/tokens or use https URL.",
        ]
    tips += [
        "  * If it's a fork, pull from 'upstream' to get upstream changes.",
        "  * Or skip the problematic repo and return later.",
    ]
    return tips


# ------------------------- Reporting -------------------------

def print_report(res: UpdateResult) -> None:
    cur = get_current_branch(res.path)  # a branch switch changes the answer
    if cur:
        res.branch = cur
    header_printed = res.name in _PRINTED_HEADERS
    if header_printed:
        _PRINTED_HEADERS.discard(res.name)

    if not header_printed:
        title = f"{C.BOLD}{C.CYAN}{res.name}{C.RESET}"
        print(title)

        if res.web_url:
            print(f"\t-> {C.MAGENTA}{res.web_url}{C.RESET}")
        else:
            print(f"\t(local path: {res.path})")

        if res.branch:
            print(f"\t-> branch: {C.YELLOW}{res.branch}{C.RESET}")

    if res.last_update_at:
        suffix = f" ({res.delta_from_local})" if res.delta_from_local else ""
        print(f"\t-> last update: {C.CYAN}{res.last_update_at}{C.RESET}{C.GRAY}{suffix}{C.RESET}")

    if res.skipped:
        print(f"\t{C.GRAY}SKIP: {res.skipped}{C.RESET}")
        for n in res.notes:
            print(f"\t{C.GRAY}{n}{C.RESET}")
        print()
        return

    if res.error:
        print(f"\t{C.RED}ERROR: {res.error}{C.RESET}")
        for n in res.notes:
            print(f"\t   {C.GRAY}{n}{C.RESET}")
        print()
        return

    if res.changed:
        if res.commit_messages:
            print(f"\tCommits:")
            for msg in res.commit_messages:
                print(f"\t   - {msg}")
        if res.numstat:
            print(f"\n\tChanged files:")
            for added, deleted, path in res.numstat:
                print(f"\t   +{added} -{deleted}  {path}")
        print(f"\t{C.GREEN}OK{C.RESET} Updated")
    else:
        print(f"\t{C.GREEN}OK{C.RESET} No changes")

    for n in res.notes:
        print(f"\t{C.GRAY}{n}{C.RESET}")

    print()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nInterrupted by user.")
        sys.exit(130)
