"""The settings stores keep every write when PROCESSES race — H-2.

Every store here is load -> change -> replace. A single-process suite cannot
see what happens when two of those interleave, and the server, the CLI and a
second container sharing /data are separate processes. Measured before the
fix, three processes saving five entries each kept 11-15 of 15 profiles, 9-13
episode orders and 6-15 remembered matches, and prefs lost up to five
revisions; remembered matches also threw FileNotFoundError, because every
writer shared one temporary filename.

These run real processes against a disposable data directory.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import app.main as main                              # noqa: E402
from app.core import aliases, episode_orders, match_store, prefs, profiles   # noqa: E402
from app.core.jobs import Busy                       # noqa: E402

REPO = Path(__file__).resolve().parent.parent
WORKERS = 4
WRITES_PER_WORKER = 4

# One write per call, numbered so every entry is distinct. Each store's own
# retention cap (20 profiles, 500 aliases...) is far above WORKERS * WRITES.
WRITERS = {
    "aliases": ("aliases.save_alias(f'Show {i}', 'series', None, "
                "{'media': 'series', 'datasource': 'tmdb', 'id': i, 'name': f'S{i}'})"),
    "orders": ("episode_orders.save_order('tmdb', str(i), 'order', "
               "[{'from': '1', 'season': 1, 'episode': 1}])"),
    "profiles": "profiles.save_profile({'name': f'p{i}', 'template': '{n}', 'action': 'move'})",
    "prefs": "prefs.save_prefs({'template': f't{i}'})",
    # CS-021: what a renamed file was confirmed as.
    "matches": ("match_store.remember([{'path': f'/library/{i}.mkv', "
                "'fingerprint': {'kind': 'file', 'size': i}, "
                "'metadata': {'title': f'T{i}', 'tmdbid': i, 'datasource': 'tmdb'}}], '')"),
}


def _race(store: str, data_dir: Path) -> list[str]:
    """Start WORKERS processes writing at once; return what they printed."""
    script = (
        "import sys\n"
        "from app.core import aliases, episode_orders, match_store, prefs, profiles\n"
        f"first = int(sys.argv[1]) * {WRITES_PER_WORKER}\n"
        f"for i in range(first, first + {WRITES_PER_WORKER}):\n"
        f"    {WRITERS[store]}\n"
    )
    environment = {**os.environ, "CINESORT_DATA_DIR": str(data_dir), "PYTHONPATH": str(REPO)}
    running = [subprocess.Popen([sys.executable, "-c", script, str(worker)],
                                cwd=REPO, env=environment,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
               for worker in range(WORKERS)]
    return [process.communicate(timeout=120)[0] for process in running]


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("CINESORT_DATA_DIR", str(tmp_path))
    return tmp_path


EXPECTED = WORKERS * WRITES_PER_WORKER


@pytest.mark.parametrize("store, count", [
    ("aliases", lambda: len(aliases.load_aliases())),
    ("orders", lambda: len(episode_orders.load())),
    ("profiles", lambda: len(profiles.load_profiles())),
    ("matches", lambda: len(match_store.load())),
])
def test_no_write_is_lost_between_processes(data_dir, store, count):
    output = _race(store, data_dir)

    assert all(not text.strip() for text in output), output
    assert count() == EXPECTED


def test_no_preferences_revision_is_lost_between_processes(data_dir):
    """Each save bumps the revision by one, which is what the stale-edit
    check compares against: a lost increment is a skipped check."""
    output = _race("prefs", data_dir)

    assert all(not text.strip() for text in output), output
    assert prefs.load_prefs()["revision"] == prefs.INITIAL_REVISION + EXPECTED


@pytest.mark.parametrize("failure", [FileNotFoundError("tmp renamed away"),
                                     Busy("another process holds the store")])
def test_failing_to_remember_a_pick_never_fails_the_match(monkeypatch, failure):
    """save_alias documents that not remembering is a missed convenience, but
    the match called it bare: a raise there was a 500 for every file in the
    request."""
    def refuse(*args, **kwargs):
        raise failure

    monkeypatch.setattr(main, "save_alias", refuse)

    snapshot = {}
    main._remember_pick("Show", "series", None,
                        {"media": "series", "datasource": "tmdb", "id": 1, "name": "Show"},
                        snapshot)

    # ...and a pick the store never took is not in the match's snapshot either.
    assert snapshot == {}


# ── CS-008: a match reads the store once; a save still goes through the lock ─

def test_a_pick_saved_from_a_snapshot_does_not_write_over_a_choice_made_meanwhile(
        data_dir, monkeypatch):
    """The match holds a snapshot taken when it started. Another process then
    remembers a different title. The pick this match makes has to be added to
    what is in the FILE — the snapshot is for lookups, never the basis of a
    write."""
    from app.core import aliases

    entry = {"media": "series", "datasource": "tmdb", "id": 1, "name": "Mine", "year": None}
    snapshot = aliases.load_aliases()                     # empty, as the match saw it
    aliases.save_alias("Theirs", "series", None, {**entry, "id": 2, "name": "Theirs"})

    main._remember_pick("Mine", "series", None, entry, snapshot)

    stored = aliases.load_aliases()
    assert {saved["name"] for saved in stored.values()} == {"Mine", "Theirs"}
    assert [saved["name"] for saved in snapshot.values()] == ["Mine"]


# ── CS-021: two processes remembering and forgetting file matches ────────

def test_a_writer_and_a_clearer_never_leave_a_broken_store(data_dir):
    """One process remembers while another clears. Whatever survives, the
    file is always one that loads."""
    script = (
        "import sys\n"
        "from app.core import match_store\n"
        "for i in range(30):\n"
        "    if sys.argv[1] == 'writer':\n"
        "        match_store.remember([{'path': f'/library/{i}.mkv', "
        "'fingerprint': {'kind': 'file', 'size': i}, "
        "'metadata': {'title': 'T', 'tmdbid': i + 1, 'datasource': 'tmdb'}}], '')\n"
        "    else:\n"
        "        match_store.clear()\n"
    )
    environment = {**os.environ, "CINESORT_DATA_DIR": str(data_dir), "PYTHONPATH": str(REPO)}
    running = [subprocess.Popen([sys.executable, "-c", script, role], cwd=REPO, env=environment,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
               for role in ("writer", "clearer", "writer")]
    output = [process.communicate(timeout=120)[0] for process in running]

    assert all(not text.strip() for text in output), output
    stored = __import__("json").loads(match_store.store_file().read_text(encoding="utf-8"))
    assert stored["schema"] == match_store.SCHEMA_VERSION
    assert len(match_store.load()) == len(stored["entries"]) <= 60


def test_config_process_merge(data_dir):
    script = """
import sys, time
from pathlib import Path
from app.core import config
write = config.write_private
def delayed(*args):
    time.sleep(.15)
    write(*args)
config.write_private = delayed
ready = Path(sys.argv[1])
ready.touch()
while not ready.with_name("start").exists():
    time.sleep(.01)
config.save_config({sys.argv[2]:sys.argv[3]})
"""
    updates = {"TMDB_LANGUAGE": "de", "CINESORT_TRAY": "1"}
    processes = [subprocess.Popen([sys.executable, "-c", script, str(data_dir / key), key, value],
                                  cwd=REPO) for key, value in updates.items()]
    import time
    for _ in range(500):
        if all((data_dir / key).exists() for key in updates):
            break
        time.sleep(.01)
    (data_dir / "start").touch()
    assert [p.wait(timeout=20) for p in processes] == [0, 0]
    saved = (data_dir / "config/keys.env").read_text()
    for key, value in updates.items():
        assert f"{key}={value}" in saved


def test_preferences_busy_keeps_health_responsive(data_dir, monkeypatch):
    import asyncio
    from fastapi import HTTPException
    from app.core.jobs import store_lock

    monkeypatch.setattr(prefs, "STORE_LOCK_TIMEOUT", .25)

    async def run():
        with store_lock(prefs.prefs_file()).hold(1):
            request = asyncio.create_task(main.put_prefs(main.PrefsRequest(template="{n}")))
            await asyncio.sleep(.05)
            assert (await main.health())["status"] == "ok"
            pending = not request.done()
            with pytest.raises(HTTPException) as caught:
                await request
            assert pending and caught.value.status_code == 503
            assert caught.value.headers["Retry-After"]
    asyncio.run(run())


def test_config_unsupported_lock(data_dir, monkeypatch, capsys):
    import errno
    import fcntl
    from app.core import config

    def unsupported(*args):
        raise OSError(errno.ENOLCK, "unavailable")

    monkeypatch.setattr(fcntl, "flock", unsupported)
    monkeypatch.delenv("TMDB_LANGUAGE", raising=False)
    config.save_config({"TMDB_LANGUAGE": "de"})
    assert "TMDB_LANGUAGE=de" in config.config_file().read_text()
    assert "does not support locking" in capsys.readouterr().out
