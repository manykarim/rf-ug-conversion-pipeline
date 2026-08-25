"""``rf-ug-convert`` — one-command RST→MkDocs conversion for the Robot Framework User Guide.

Resolves an RST source (a local directory or a remote git repo/subpath), runs the
full pipeline (clean → convert → fix → assets → validate), and writes the generated
MkDocs Markdown to an output directory. The process exit code mirrors the pipeline's
strict validation gate, so it is usable in scripts and CI.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

def _find_repo_root() -> Path:
    """Locate the pipeline repo (holds scripts/pipeline.py + mkdocs.yml).

    Honours RFUG_HOME; otherwise searches from this file's location and the CWD
    upward for the marker files, so it works as an editable install or a clone.
    """
    env = os.environ.get("RFUG_HOME")
    if env:
        return Path(env).expanduser().resolve()
    here = Path(__file__).resolve()
    candidates = [here.parent.parent, *here.parents, Path.cwd(), *Path.cwd().parents]
    for base in candidates:
        if (base / "scripts" / "pipeline.py").exists() and (base / "mkdocs.yml").exists():
            return base
    return here.parent.parent


REPO_ROOT = _find_repo_root()
SCRIPTS = REPO_ROOT / "scripts"
DOCS = REPO_ROOT / "docs"

DEFAULT_REPO = "https://github.com/robotframework/robotframework"
DEFAULT_SUBPATH = "doc/userguide/src"
DEFAULT_REF = "master"


def _fail(msg: str) -> "NoReturn":  # type: ignore[name-defined]
    print(f"rf-ug-convert: error: {msg}", file=sys.stderr)
    raise SystemExit(2)


def _run(cmd: list[str], **kw) -> None:
    r = subprocess.run(cmd, **kw)
    if r.returncode != 0:
        _fail(f"command failed ({r.returncode}): {' '.join(cmd)}")


def resolve_source(args, workdir: Path):
    """Return (rst_src_dir, provenance_dict_or_None)."""
    if args.source:
        src = Path(args.source).expanduser().resolve()
        if not src.is_dir():
            _fail(f"--source is not a directory: {src}")
        if not any(src.rglob("*.rst")):
            _fail(f"--source contains no .rst files: {src}")
        print(f"==> Source (local): {src}")
        return src, None

    # Remote git repository.
    if shutil.which("git") is None:
        _fail("--repo requires 'git' on PATH; pass a local --source instead")
    repo = args.repo
    subpath = args.subpath or DEFAULT_SUBPATH
    ref = args.ref or DEFAULT_REF
    clone = workdir / "repo"
    print(f"==> Source (remote): {repo} @ {ref} :: {subpath}")
    _run(["git", "clone", "--depth=1", "--branch", ref, "--filter=blob:none",
          "--sparse", repo, str(clone)])
    _run(["git", "-C", str(clone), "sparse-checkout", "set", subpath])
    commit = subprocess.check_output(
        ["git", "-C", str(clone), "rev-parse", "HEAD"]).decode().strip()
    src = clone / subpath
    if not src.is_dir():
        _fail(f"subpath not found in repo: {subpath}")
    if not any(src.rglob("*.rst")):
        _fail(f"no .rst files at {repo}:{subpath}@{ref}")
    prov = {"repo": repo, "ref": ref, "commit": commit, "subpath": subpath}
    return src, prov


def _pipeline(extra: list[str], env: dict) -> int:
    return subprocess.call(
        [sys.executable, str(SCRIPTS / "pipeline.py"), *extra], env=env)


def _copy_output(out: Path, prov) -> None:
    out.mkdir(parents=True, exist_ok=True)
    # Mirror the generated docs tree into the user's output directory.
    for src in DOCS.rglob("*"):
        if src.is_dir():
            continue
        rel = src.relative_to(DOCS)
        dst = out / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
    if prov is not None:
        (out / ".upstream-lock.json").write_text(
            json.dumps(prov, indent=2) + "\n", encoding="utf-8")
    print(f"==> Output written to: {out}")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="rf-ug-convert",
        description="Convert the Robot Framework User Guide RST to MkDocs Markdown.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  rf-ug-convert --source ./doc/userguide/src --out ./build\n"
            "  rf-ug-convert --repo https://github.com/robotframework/robotframework "
            "--subpath doc/userguide/src --ref master --out ./build\n"
            "  rf-ug-convert            # defaults to converting upstream master\n"
            "  rf-ug-convert --validate-only\n"),
    )
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--source", metavar="DIR",
                   help="Local directory containing the User Guide RST")
    g.add_argument("--repo", metavar="URL",
                   help="Git repository URL containing the User Guide RST")
    ap.add_argument("--subpath", metavar="PATH",
                    help=f"Subpath to the RST folder inside --repo (default: {DEFAULT_SUBPATH})")
    ap.add_argument("--ref", metavar="REF",
                    help=f"Branch/tag/commit for --repo (default: {DEFAULT_REF})")
    ap.add_argument("--out", metavar="DIR",
                    help="Output directory for generated docs (default: ./ug-out)")
    ap.add_argument("--validate-only", action="store_true",
                    help="Only run validation against the last build; no conversion")
    return ap


def main(argv=None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)

    env = os.environ.copy()
    # Suppress the Material-for-MkDocs "MkDocs 2.0" deprecation banner so the
    # strict-build warning count reflects only real content issues and the exit
    # code is meaningful. Does not affect conversion output.
    env.setdefault("DISABLE_MKDOCS_2_WARNING", "true")

    if args.validate_only:
        if args.source or args.repo:
            ap.error("--validate-only takes no input source")
        return _pipeline(["--validate-only"], env)

    # Neither source nor repo → default to upstream Robot Framework master.
    if not args.source and not args.repo:
        print(f"==> No input given; defaulting to {DEFAULT_REPO} @ {DEFAULT_REF}")
        args.repo = DEFAULT_REPO

    out = Path(args.out).expanduser().resolve() if args.out else (Path.cwd() / "ug-out")
    workdir = Path(tempfile.mkdtemp(prefix="rfug-"))
    try:
        src, prov = resolve_source(args, workdir)
        env["RFUG_RST_SRC"] = str(src)
        rc = _pipeline(["--skip-fetch"], env)
        _copy_output(out, prov)
        return rc
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
