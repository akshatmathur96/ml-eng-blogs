"""Commit data/ and push, merging with anything another run pushed in the meantime.

Two workflow runs can overlap (GitHub doesn't always serialise them), and both rewrite
data/*.json. Those files are collections keyed by id, so a conflict is always resolved by
taking the union: keep everything from both sides, with this run's version winning where
both touched the same entry.

    python -m mlblogs.gitsync "data: weekly crawl"
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from .common import ROOT

DATA = "data"


def git(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=ROOT, check=check, text=True, capture_output=True)


def _show(stage: int, path: str):
    r = git("show", f":{stage}:{path}", check=False)
    return json.loads(r.stdout) if r.returncode == 0 and r.stdout.strip() else None


def merge_file(name: str, upstream, mine):
    """upstream = what's already on the remote; mine = this run's version."""
    if upstream is None or mine is None:
        return mine if mine is not None else upstream
    if name == "articles.json":
        # rejected.json is already resolved on disk (conflicted or not; articles.json goes last)
        rej = ROOT / DATA / "rejected.json"
        mine_rejected = set(json.loads(rej.read_text()) if rej.exists() else {})
        merged = {a["id"]: a for a in upstream["articles"] if a["id"] not in mine_rejected}
        merged.update({a["id"]: a for a in mine["articles"]})
        arts = sorted(merged.values(), key=lambda a: (a["published"], a["first_seen"]), reverse=True)
        return {"updated_at": max(upstream.get("updated_at") or "", mine.get("updated_at") or ""),
                "articles": arts}
    if name == "state.json":
        out = {**upstream, **mine}
        out["sources"] = {**upstream.get("sources", {}), **mine.get("sources", {})}
        for k in ("last_newsletter_at", "last_crawl_at"):
            vals = [v for v in (upstream.get(k), mine.get(k)) if v]
            if vals:
                out[k] = max(vals)
        return out
    if isinstance(upstream, dict) and isinstance(mine, dict):  # rejected / skipped / report
        return {**upstream, **mine} if name != "backfill_report.json" else mine
    return mine


def resolve_conflicts() -> list[str]:
    files = sorted(git("diff", "--name-only", "--diff-filter=U").stdout.split(),
                   key=lambda p: p.endswith("articles.json"))  # articles last: it reads rejected.json
    for path in files:
        if not path.startswith(DATA + "/") or not path.endswith(".json"):
            raise RuntimeError(f"unexpected conflict outside data/: {path}")
        # during a rebase, stage 2 = upstream (already pushed), stage 3 = the commit being replayed (ours)
        merged = merge_file(Path(path).name, _show(2, path), _show(3, path))
        with open(ROOT / path, "w", encoding="utf-8") as f:
            json.dump(merged, f, ensure_ascii=False, indent=1)
            f.write("\n")
        git("add", path)
    return files


def main(argv=None) -> int:
    message = (argv or sys.argv[1:] or ["data: update"])[0]
    if not (ROOT / DATA).exists():
        print("no data directory")
        return 0
    git("add", DATA)
    if git("diff", "--cached", "--quiet", check=False).returncode == 0:
        print("no data changes")
        return 0
    git("commit", "-q", "-m", message)
    for attempt in range(1, 4):
        r = git("pull", "--rebase", "-q", check=False)
        if r.returncode != 0:
            files = resolve_conflicts()
            print(f"merged concurrent changes in: {', '.join(files)}")
            r = subprocess.run(["git", "-c", "core.editor=true", "rebase", "--continue"],
                               cwd=ROOT, text=True, capture_output=True)
            if r.returncode != 0:
                git("rebase", "--abort", check=False)
                raise RuntimeError(f"rebase failed: {r.stderr[:500]}")
        if git("push", "-q", check=False).returncode == 0:
            print(f"pushed ({message})")
            return 0
        print(f"push rejected (attempt {attempt}), retrying")
    raise RuntimeError("could not push data after 3 attempts")


if __name__ == "__main__":
    sys.exit(main())
