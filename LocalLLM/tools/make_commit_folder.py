"""Copy what belongs in the repository into ComplyAI_repo/ (or --out): the engine, templates, docs, tests with their
fixtures, tools and the synthetic mock ITs. Left out: CLAUDE.md, data/ (database, exports, logs, snapshots), the
documents LEONI provided (Leoni/, Cliente/, the filled forms and the brief at the root) and __pycache__.

    python tools/make_commit_folder.py [--out ComplyAI_repo]

Re-run after changes: the folder is emptied first (except a .git folder, so it can be a git working copy) and copied
again. Only the paths in KEEP are copied; add a new top-level file or folder there.
"""
import argparse
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
KEEP = ["complyai", "docs", "tests", "tools", "mock_data", "README.md", "requirements.txt", ".gitignore"]
SKIP = shutil.ignore_patterns("__pycache__", "*.pyc", Path(__file__).name)

ap = argparse.ArgumentParser()
ap.add_argument("--out", default=str(ROOT / "ComplyAI_repo"))
out = Path(ap.parse_args().out).resolve()
if out == ROOT or ROOT.is_relative_to(out):
    raise SystemExit(f"refusing to empty {out}")

out.mkdir(exist_ok=True)
for p in out.iterdir():
    if p.name != ".git":
        shutil.rmtree(p) if p.is_dir() else p.unlink()
for name in KEEP:
    src = ROOT / name
    if src.is_dir():
        shutil.copytree(src, out / name, ignore=SKIP)
    else:
        shutil.copy2(src, out / name)

files = [p for p in out.rglob("*") if p.is_file() and ".git" not in p.relative_to(out).parts]
print(f"{out}: {len(files)} files, {sum(p.stat().st_size for p in files) / 1e6:.1f} MB")
