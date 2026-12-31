"""Durable record of what a rename batch is doing, written as it happens.

The history file is written once, after a batch finishes. That is fine until
something interrupts the batch: the files have moved, the entries describing
where they came from are still in memory, and the process that held them is
gone. Undo then has nothing to work with — the record did not survive the
failure that made it necessary.

So every operation announces itself here first, at its own boundary, and the
file is flushed to the platter before the next one starts. The format is
append-only JSON Lines: an append needs no read-modify-write (a 500-file batch
would otherwise rewrite the whole log 500 times), a half-written final line
costs exactly that line, and a crash can never corrupt what is already there.

One line per transition:

    planned    the whole batch, before a single file is touched
    started    this operation is about to mutate the filesystem
    committed  it worked; carries the history entry it produced
    failed     it did not; carries the entry explaining why
    saved      history holds the batch, so these lines are spent

`recover()` turns what is left after an interruption back into history rows.
"""

import json
import os
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Optional

# Bumped only when a reader would misread an older line. Every line carries
# it, so a journal written by another build is skipped rather than guessed at.
JOURNAL_VERSION = 1

PLANNED = "planned"
STARTED = "started"
COMMITTED = "committed"
FAILED = "failed"
SAVED = "saved"

TERMINAL_STATES = (COMMITTED, FAILED)


class Journal:
    """Append-only operation log beside the history file.

    `path=None` disables it: every method becomes a no-op that reports
    success. That is for callers with nothing to recover — tests driving the
    rename worker directly, and dry runs — never for a production path.
    """

    def __init__(self, path: Optional[Path]):
        self.path = path

    # ── writing ──────────────────────────────────────────────────────────

    def _append(self, record: dict) -> None:
        """Write one line and flush it to the device.

        Opened per record with O_APPEND rather than held open: the cost next to
        a file copy is nothing, two batches appending cannot interleave, and
        there is no handle to lose across a thread or a restart.
        """
        if self.path is None:
            return
        record = {"v": JOURNAL_VERSION, "ts": datetime.now().isoformat(), **record}
        line = json.dumps(record, default=str) + "\n"
        with open(self.path, "a", encoding="utf-8") as handle:
            handle.write(line)
            handle.flush()
            # The whole point of the journal is surviving a power cut, and a
            # line sitting in the page cache does not.
            os.fsync(handle.fileno())

    def plan(self, batch_id: str, action: str, count: int) -> None:
        """Announce a batch, or raise OSError.

        This is the gate: it runs before the first mutation, so a read-only or
        full data directory stops the batch while the library is still intact
        rather than halfway through it.
        """
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._append({"batch": batch_id, "state": PLANNED,
                      "action": action, "count": count})

    def started(self, batch_id: str, entry_id: str, original: str, destination: str) -> None:
        self._append({"batch": batch_id, "state": STARTED, "op": entry_id,
                      "original": original, "destination": destination})

    def finished(self, batch_id: str, entry) -> None:
        """Record the outcome of one operation, carrying the entry it produced."""
        self._append({"batch": batch_id,
                      "state": COMMITTED if entry.success else FAILED,
                      "op": entry.id, "entry": asdict(entry)})

    def saved(self, batch_ids) -> None:
        """History now holds these batches; their lines are spent.

        Best-effort, and deliberately so: losing this record only means
        `recover()` later finds entries history already has, which it skips.
        """
        if self.path is None:
            return
        try:
            for batch_id in batch_ids:
                self._append({"batch": batch_id, "state": SAVED})
            self._compact()
        except OSError:
            pass

    # ── reading ──────────────────────────────────────────────────────────

    def _read(self, *, all_versions: bool = False) -> list:
        """Every intact line of this version, oldest first.

        A line that will not parse is skipped, not fatal: the last line of an
        interrupted journal is exactly the one expected to be half-written.
        """
        if self.path is None or not self.path.exists():
            return []
        records = []
        with open(self.path, encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if isinstance(record, dict) and (all_versions or record.get("v") == JOURNAL_VERSION):
                    records.append(record)
        return records

    def unfinished(self) -> list:
        """Batches whose entries never reached history, oldest first.

        Each is {"batch", "entries", "interrupted"}: the outcomes that were
        recorded, and the operations that announced themselves and then said
        nothing — the ones whose files may or may not have moved.
        """
        records = self._read()
        saved = {r.get("batch") for r in records if r.get("state") == SAVED}
        batches: dict = {}
        for record in records:
            batch_id = record.get("batch")
            if not batch_id or batch_id in saved:
                continue
            batch = batches.setdefault(batch_id, {"batch": batch_id, "entries": [],
                                                  "started": {}, "interrupted": []})
            state = record.get("state")
            if state == STARTED:
                batch["started"][record.get("op")] = record
            elif state in TERMINAL_STATES:
                entry = record.get("entry")
                required = {"id", "timestamp", "action", "original", "destination", "success"}
                if isinstance(entry, dict) and required <= entry.keys() and entry["id"] == record.get("op"):
                    batch["started"].pop(record.get("op"), None)
                    batch["entries"].append(entry)
        for batch in batches.values():
            batch["interrupted"] = list(batch.pop("started").values())
        return [b for b in batches.values() if b["entries"] or b["interrupted"]]

    def _compact(self) -> None:
        """Drop the file once nothing in it is unfinished."""
        if self.path is None or not self.path.exists():
            return
        if self.unfinished():
            return
        # An older reader cannot decide whether another version is spent.
        if any(r.get("v") != JOURNAL_VERSION for r in self._read(all_versions=True)):
            return
        try:
            self.path.unlink()
        except OSError:
            pass
