# Workflows Arrange — AGENTS.md

Analyze and organize ComfyUI workflow JSON files. GUI: **Workflows → Library**. Console, from the repo root:

```
python -m workflows_arrange                      # statistics of the "My workflows" folder
python -m workflows_arrange path/to/file.json    # everything known about one workflow
python -m workflows_arrange --moves [--rename]   # preview the suggested moves
python -m workflows_arrange --apply [--rename]   # perform them
python -m workflows_arrange --undo               # take the last move back
```

Images (`png`, `webp`, `jpg`) that carry a workflow are listed too; arranging or importing them writes a JSON and keeps the image.

## Layout

| File | Content |
|---|---|
| `rules.json` | all keywords and limits; extend this, not the code |
| `parse.py` | one file → models, families, domain, task, complexity, features |
| `library.py` | folder scan, duplicates and their diff, node packs on disk, new places, moves, deletions, undo journal and trash (`install_logs/`) |
| `models.py` | model files on disk (`models` and `extra_model_paths.yaml`): have / similar (quantization, shared words) / missing |
| `__main__.py` | console view |

## Detection

- **Models**: every widget / input value that is a model file; the kind comes from the node type (`model_kinds`), a few from the file name (`file_kinds`: helpers such as background removal or MoGe are not base models, so they name no family beside one).
- **Family**: every base model file, switched-off ones included (the folder follows the ones in use; `multi_families` or more go to `common`) → CLIP loader type → LoRA / ControlNet / VAE names → node types → file name; a file of the library kept in `common/` that names none counts as `common`. Muted and bypassed nodes only count when nothing else does.
- **Learned family**: a workflow that names no family takes the one set by hand on another workflow with the same base model (file name without folder and `precision_words`), from the scanned folder or, for Import / GitHub, from My workflows. Not when the hand picks disagree.
- **Generations**: families that mix model versions get a subfolder, `<family>/<generation>/<folder>` (`generations`: qwen, flux, wan), told by the base model file names; none when the files name no generation or several.
- **Cloud APIs**: a graph without a local base model that calls a service (`api_nodes`) gets the family `api`; the service name is the first feature.
- **Techniques**: examples of a method, not of a model, live in `techniques/<task>`. Every graph that loads no base model and names no family goes there automatically: the task as told, else the first `technique_nodes` topic found in node types or file name (loops, llm, text, video, filters), else `misc`. A graph with a base model goes there by setting family `techniques`, or by keeping it in that folder.
- **By hand**: `extra.arrange` = `{family, task, name}` inside a workflow overrides both (the GUI's **Set** row writes it). `name` is a pattern for the file name with one `{NAME}` (`AXXX_{NAME}`): the generated or kept name goes there, without the leading task and the trailing `_L<n>`, which stay first and last (`t2i_AXXX_words_L2`), and what the pattern adds is stripped before the name is read, so it is never added twice. Set leaves it alone when its field is empty.
- **Preview**: `extra.arrange.preview` = an image in ComfyUI's `output` (relative path) or a full path; the picture preview of a workflow file shows it, else the newest image in `output` (`output_scan_limit`; Settings → Output folder; the folders the workflow's save nodes write to are searched first, see `save_folders`) that carries the same graph or one that shares `preview_similarity` of its nodes and values (a node added or removed since the run is fine), else the graph is drawn. The detail panel writes it as soon as a path is pasted or chosen (folder button = the Open file window); a path that is no image file is dropped.
- **Domain** (3d, video, audio, else image): by node types (`domains`); in a graph that saves pictures (`image_output_nodes`), loading a video does not make it `video`.
- **Task**: words in the file name, else the graph (only nodes that are wired to something; switched off ones only when the running ones tell nothing) (a loaded image that reaches a sampler through the wires, Set/Get and Anything Everywhere included, means it is not `t2i`). Prompt texts are not read.
- **Suggested folder**: `<family>[/<generation>]/<folder>`, `common/<folder>` for several families; `folders` maps task / domain to the folder.
- **Folders** a move, import, deletion or undo leaves empty are removed (not links).
- **Protected** (listed, never moved or deleted): files starting with `_`, folders starting with `_`, and links leading into them or into the downloaded folder.
- **Downloaded** (Settings → Downloaded workflows, anywhere on disk): not part of the library, even when it lies inside it. The GUI lists it as **GitHub**: files can be copied into the library, never changed.
- **Duplicates**: exact = same nodes and values wired the same way, ignoring seeds (`seed_nodes`, `seed_only_nodes`), `note_nodes`, `pass_nodes` (reroutes, Set/Get) and layout; similar = same base models, almost the same node types.
- **Node packs**: `cnr_id` / `aux_id` of the nodes (older workflows: ComfyUI-Manager's `extension-node-map.json`), matched against folder, `pyproject.toml` and git remote names in `custom_nodes` and node storage.

## Extending

- Short names for the GUI search (`zit`, `ups`): `search_aliases`, word → family or task.
- New model family: add `{"name", "files", "nodes"}` to `families`. Order matters: specific patterns go first.
- New task or folder: `task_names`, `task_nodes`, `folders`.
- Patterns are case-insensitive regular expressions.

## Naming

Files keep their names unless renaming is asked for: `<task>_<words>[_v<version>]_L<1-5>.json`, the version taken from the old name. The words are the author's (the current name, or the one it had before the first move, from the journals; `name_junk` and family words dropped), cloud APIs: the service name, then the author's words that name no other model or service; an old `<task>_<model word>_L<n>` name or an empty one gives up to 3 features that not every file of the target folder has.

**Features** (GUI column **About**): the first heading of the notes (`heading_junk` ones skipped), LoRA names, subgraph names, `feature_nodes`, words of the main model file. A workflow with none gets up to 2 custom node names that fewer than 3 files of its target folder have. Existing files are never overwritten (`_02`, `_03`, …).
