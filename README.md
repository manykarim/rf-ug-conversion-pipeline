# rf-ug-conversion-pipeline

Standalone pipeline that converts the **Robot Framework User Guide** from reStructuredText
(RST) into MkDocs Markdown. It runs the full chain — clean → convert → fix (~20 passes) →
assets → validate — behind a single command, against any RST source you point it at.

## Requirements

- [`uv`](https://docs.astral.sh/uv/) (manages Python and dependencies)
- `git` — only needed for the remote (`--repo`) input mode

## Getting started

```bash
git clone https://github.com/manykarim/rf-ug-conversion-pipeline
cd rf-ug-conversion-pipeline
uv sync            # creates the environment and installs the CLI
```

## Convert

Two input modes — pass **either** a local directory **or** a repo URL:

```bash
# 1) A local checkout of the User Guide RST
uv run rf-ug-convert --source /path/to/robotframework/doc/userguide/src --out ./build

# 2) A remote repository (with optional subpath and ref)
uv run rf-ug-convert \
    --repo https://github.com/robotframework/robotframework \
    --subpath doc/userguide/src \
    --ref master \
    --out ./build

# 3) No input -> defaults to converting upstream robotframework master
uv run rf-ug-convert --out ./build
```

The generated Markdown, MkDocs config, and assets are written to `--out` (default `./ug-out`).
For a remote source, a `.upstream-lock.json` provenance file (repo, ref, resolved commit) is
written alongside the output.

The command **exits non-zero if the strict validation gate fails** (strict MkDocs build error
or content-integrity failure), so it is safe to use in CI.

## Preview & validate

```bash
# Preview the generated site (point mkdocs at your --out or the repo's docs/)
uv run mkdocs serve

# Re-run only validation against the last build
uv run rf-ug-convert --validate-only
```

## Options

| Option | Meaning |
| --- | --- |
| `--source DIR` | Local directory of User Guide RST |
| `--repo URL` | Git repo URL containing the RST (mutually exclusive with `--source`) |
| `--subpath PATH` | RST folder within `--repo` (default `doc/userguide/src`) |
| `--ref REF` | Branch/tag/commit for `--repo` (default `master`) |
| `--out DIR` | Output directory (default `./ug-out`) |
| `--validate-only` | Run only the validation stage |

## What's inside

- `scripts/` — the pipeline: `pipeline.py` orchestrator, `convert.py`, `reorganize.py`,
  `split_pages.py`, ~20 `fix_*.py` passes, `validate.py`, `content_check.py`, `render_roles.py`,
  and the config maps (`reference_map.json`, `manual_file_map.json`, …).
- `rf_ug_convert/` — the `rf-ug-convert` CLI (source resolution + orchestration).
- `mkdocs.yml`, `docs/` (theme scaffolding + assets), `includes/` — the buildable site.

The RST source location is passed to the scripts via the `RFUG_RST_SRC` environment variable
(the CLI sets it); nothing depends on a checked-out `robotframework` tree.
