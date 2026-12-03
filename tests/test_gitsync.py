import json
import subprocess

from mlblogs import gitsync


def sh(cwd, *args):
    return subprocess.run(args, cwd=cwd, check=True, text=True, capture_output=True).stdout


def write(repo, name, obj):
    (repo / "data").mkdir(exist_ok=True)
    (repo / "data" / name).write_text(json.dumps(obj, indent=1) + "\n")


def art(i, published, fs="2026-12-01T00:00:00+00:00"):
    return {"id": i, "title": i, "published": published, "first_seen": fs}


def test_concurrent_runs_are_merged(tmp_path, monkeypatch):
    remote = tmp_path / "remote.git"
    sh(tmp_path, "git", "init", "-q", "--bare", "-b", "main", str(remote))
    a, b = tmp_path / "a", tmp_path / "b"
    for d in (a, b):
        sh(tmp_path, "git", "clone", "-q", str(remote), str(d))
        sh(d, "git", "config", "user.email", "t@t"); sh(d, "git", "config", "user.name", "t")
    write(a, "articles.json", {"updated_at": "1", "articles": [art("old", "2020-01-01"), art("gone", "2019-01-01")]})
    write(a, "rejected.json", {})
    write(a, "state.json", {"last_newsletter_at": "2026-11-30", "sources": {"X": {"ok": 1}}})
    sh(a, "git", "add", "-A"); sh(a, "git", "commit", "-qm", "base"); sh(a, "git", "push", "-q", "-u", "origin", "main")
    sh(b, "git", "pull", "-q", "origin", "main"); sh(b, "git", "branch", "-q", "-u", "origin/main")

    # run A (weekly crawl) pushes a new article and state
    write(a, "articles.json", {"updated_at": "2", "articles": [art("weekly", "2026-12-02"), art("old", "2020-01-01"),
                                                              art("gone", "2019-01-01")]})
    write(a, "state.json", {"last_newsletter_at": "2026-12-01", "sources": {"X": {"ok": 2}}})
    sh(a, "git", "commit", "-qam", "weekly"); sh(a, "git", "push", "-q")

    # run B (backfill) started from the old state: adds backfilled posts, rejects "gone"
    write(b, "articles.json", {"updated_at": "3", "articles": [art("backfill", "2019-05-05"), art("old", "2020-01-01")]})
    write(b, "rejected.json", {"gone": {"title": "gone"}})
    write(b, "state.json", {"last_newsletter_at": "2026-11-30", "sources": {"Y": {"ok": 1}}})
    monkeypatch.setattr(gitsync, "ROOT", b)
    assert gitsync.main(["data: backfill"]) == 0

    sh(a, "git", "pull", "-q")
    arts = json.loads((a / "data" / "articles.json").read_text())["articles"]
    assert [x["id"] for x in arts] == ["weekly", "old", "backfill"]  # union, newest first; 'gone' rejected by B
    state = json.loads((a / "data" / "state.json").read_text())
    assert state["last_newsletter_at"] == "2026-12-01"               # never moves backwards
    assert set(state["sources"]) == {"X", "Y"}
    assert json.loads((a / "data" / "rejected.json").read_text()) == {"gone": {"title": "gone"}}


def test_nothing_to_commit(tmp_path, monkeypatch):
    sh(tmp_path, "git", "init", "-q")
    monkeypatch.setattr(gitsync, "ROOT", tmp_path)
    assert gitsync.main(["x"]) == 0
