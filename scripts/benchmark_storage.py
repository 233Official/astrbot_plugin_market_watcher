"""Run from repository root: python3 -m scripts.benchmark_storage > results.jsonl"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import resource
import sqlite3
import subprocess
import sys
import tempfile
import time
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from market_watcher.detect import detect_changes
from market_watcher.merge import merge_sources
from market_watcher.models import (
    EndpointSnapshot,
    FetchResult,
    GitHubRepoCache,
    SourceKind,
    SourceObservation,
    SourceState,
    WatcherState,
)
from market_watcher.outbox import create_batches
from market_watcher.service import MarketWatcherService
from market_watcher.state import JsonStateStore

NOW = "2026-01-01T00:00:00Z"
URL = "https://example.invalid/catalog"
MARKET = SourceKind.MARKET
CASES = ("idle", "single", "multi", "retry")
BACKENDS = ("json", "split", "sqlite")


def catalog(n):
    state = WatcherState(updated_at=NOW)
    observations = {}
    for i in range(n):
        name = f"plugin-{i:05}"
        key = f"github:example/{name}"
        observations[name] = SourceObservation(
            MARKET,
            name,
            URL,
            NOW,
            URL,
            key,
            name=name,
            version="1.0.0",
            author="example",
            repo_owner="example",
            repo_name=name,
            repo_url=f"https://github.com/example/{name}",
            description=f"合成插件 {i:05}，仅供离线基准使用。",
            tags=("offline", "test"),
            observation_hash=f"{i:064x}",
        )
        state.github.repos[key] = GitHubRepoCache(
            key,
            etag=name,
            stars=i,
            forks=1,
            archived=False,
            fetched_at=NOW,
            repo_updated_at=NOW,
            status="fresh",
        )
    state.sources[MARKET.value] = SourceState(
        baseline_established=True,
        complete=True,
        last_success_at=NOW,
        observations=observations,
        snapshots={URL: EndpointSnapshot(URL, observations=observations)},
    )
    state.plugins = merge_sources(state.sources)
    assert len(state.plugins) == n
    return state


def queue(state, case):
    if case == "idle":
        return {}
    sample = dict(list(state.plugins.items())[:4])
    events = detect_changes({}, sample, detected_at=NOW)
    batches = create_batches(
        events,
        targets(case),
        max_items=2,
        created_at=NOW,
        enable_image_card=True,
        image_card_max_items=2,
    )
    assert len(batches) == 2
    return {b.batch_id: b for b in batches}


def targets(case):
    return [f"group-{i}" for i in range(3 if case == "multi" else 1)]


def hot(state):
    return replace(
        state, sources={}, plugins={}, id_aliases={}, github=WatcherState().github
    )


def cold(state):
    return WatcherState(
        sources=state.sources,
        plugins=state.plugins,
        id_aliases=state.id_aliases,
        github=state.github,
    )


class Partitioned:
    """Only idle performs a market refresh; drains never materialize the catalog."""

    def __init__(self, root, refresh):
        self.root = root
        self.refresh = refresh

    def load(self):
        state = self.read_hot()
        if self.refresh:
            snapshot = self.read_cold()
            state.sources = snapshot.sources
            state.plugins = snapshot.plugins
            state.github = snapshot.github
            state.id_aliases = snapshot.id_aliases
        return state


class Split(Partitioned):
    # Two generations suffice for this experiment's one refresh. The pointer
    # travels inside the same atomic file as the outbox, not a second rename.
    def __init__(self, root, refresh):
        super().__init__(root, refresh)
        self.manifest = JsonStateStore(root / "hot")
        self.generation = "cold-0"

    def read_hot(self):
        state = self.manifest.load()
        self.generation = state.last_run.pop("benchmark_generation")
        return state

    def read_cold(self):
        return JsonStateStore(self.root / self.generation).load()

    def save(self, state):
        if self.refresh:
            self.generation = "cold-1"
            snapshot = JsonStateStore(self.root / self.generation)
            snapshot._write_fsynced(snapshot.temp_path, snapshot.dumps(cold(state)))
            snapshot._read(snapshot.temp_path)
            os.replace(snapshot.temp_path, snapshot.path)
            snapshot._fsync_directory()
        manifest = hot(state)
        manifest.last_run = dict(state.last_run, benchmark_generation=self.generation)
        self.manifest.save(manifest)


class SQLite(Partitioned):
    def __init__(self, root, refresh):
        super().__init__(root, refresh)
        # Service operations are serialized, but to_thread may change threads.
        self.db = sqlite3.connect(root / "state.db", check_same_thread=False)
        assert self.db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("PRAGMA wal_autocheckpoint=0")

    def read(self, key):
        row = self.db.execute("SELECT body FROM parts WHERE id=?", (key,)).fetchone()
        return WatcherState.from_dict(json.loads(row[0]))

    def read_hot(self):
        return self.read(1)

    def read_cold(self):
        return self.read(2)

    def save(self, state):
        with self.db:
            self.db.execute(
                "UPDATE parts SET body=? WHERE id=1",
                (JsonStateStore.dumps(hot(state)),),
            )
            if self.refresh:
                self.db.execute(
                    "UPDATE parts SET body=? WHERE id=2",
                    (JsonStateStore.dumps(cold(state)),),
                )


class Offline:
    def __init__(self, case):
        self.fail = case == "retry"
        self.now = "2026-01-01T00:05:00Z" if case == "idle" else NOW
        self.calls = []
        self.page = None

    async def fetch(self, previous):
        return FetchResult(
            MARKET,
            True,
            True,
            list(previous.observations.values()),
            endpoint=URL,
            http_status=304,
            not_modified=True,
        )

    async def prepare(self, batch):
        self.page = batch.card_payload["batch_index"]
        return b"offline"

    async def send(self, target, message):
        self.calls.append((target, self.page))
        if self.fail:
            self.fail = False
            return False, "send_failed"
        return True, None

    def clear_prepared(self):
        self.page = None


async def exercise(store, case):
    io = Offline(case)
    service = MarketWatcherService(
        store=store, fetchers={MARKET: io}, notifier=io, clock=lambda: io.now
    )
    if case == "idle":
        report = await service.check(
            enabled_sources={MARKET}, push_targets=targets(case), max_items_per_push=2
        )
        assert (
            report.status == "success" and not report.discovered and not report.updated
        )
        assert not report.batches_created and not io.calls
    else:
        result = await service.drain_pending(image_send_interval_seconds=0)
        if case == "retry":
            assert io.calls == [("group-0", 1)] and result["pending"] == 2
            io.now = "2026-01-01T01:00:00Z"
            result = await service.drain_pending(image_send_interval_seconds=0)
        assert result["pending"] == 0
        for target in targets(case):
            pages = [p for t, p in io.calls if t == target]
            assert pages == ([1, 1, 2] if case == "retry" else [1, 2])
    return len(io.calls)


def rss():
    value = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return value if sys.platform == "darwin" else value * 1024


async def measure(root, backend, case):
    refresh = case == "idle"
    if backend == "json":
        store = JsonStateStore(root / "full")
    elif backend == "split":
        store = Split(root, refresh)
    else:
        store = SQLite(root, refresh)
    loads, move, save = json.loads, os.replace, store.save
    parses = writes = size = commits = 0

    def decode(*args, **kwargs):
        nonlocal parses
        data = loads(*args, **kwargs)
        if isinstance(data, dict) and data.get("plugins"):
            parses += 1
        return data

    def rename(src, dst):
        nonlocal writes, size
        size += src.stat().st_size
        writes += int(dst.name.startswith(("full", "cold-")))
        move(src, dst)

    def checkpoint(state):
        nonlocal commits, writes
        save(state)
        commits += 1
        if backend == "sqlite" and refresh:
            writes += 1

    loop = asyncio.get_running_loop()
    lag = 0.0
    period = 0.001

    def tick(due):
        nonlocal lag, timer
        now = loop.time()
        lag = max(lag, now - due)
        timer = loop.call_at(now + period, tick, now + period)

    await asyncio.to_thread(time.monotonic)
    with (
        patch.object(json, "loads", decode),
        patch.object(os, "replace", rename),
        patch.object(store, "save", checkpoint),
    ):
        before = rss()
        start = loop.time()
        timer = loop.call_at(start + period, tick, start + period)
        calls = await exercise(store, case)
        end = loop.time()
        peak = rss()
        lag = max(lag, end - timer.when())
        timer.cancel()
    assert commits == (2 * calls if calls else 1)
    if backend == "sqlite":
        size = (root / "state.db-wal").stat().st_size
        store.db.close()
        store = SQLite(root, True)
    elif backend == "split":
        store = Split(root, True)
    final = store.load()
    assert not final.outbox and final.sources["market"].baseline_established
    assert (
        len(final.plugins) == len(final.github.repos) == int((root / "n").read_text())
    )
    if calls:
        assert all(
            final.image_delivery_windows[t].used_attempts == 2 for t in targets(case)
        )
    if backend == "sqlite":
        store.db.close()
    return dict(
        backend=backend,
        case=case,
        attempts=calls,
        saves=commits,
        full_parses=parses,
        full_writes=writes,
        bytes=size,
        rss_start=before,
        rss_delta=peak - before,
        ms=round((end - start) * 1000, 3),
        lag_ms=round(lag * 1000, 3),
    )


def emit(**row):
    print(json.dumps(row), flush=True)


def run(n, repeat):
    state = catalog(n)
    snapshot = JsonStateStore.dumps(cold(state))
    parts = json.loads(snapshot)
    sizes = {
        k: len(json.dumps(parts[k], ensure_ascii=False, separators=(",", ":")).encode())
        for k in ("sources", "plugins", "github")
    }
    del parts
    for case in CASES:
        state.outbox = queue(state, case)
        full = JsonStateStore.dumps(state).encode()
        delivery = hot(state)
        emit(
            n=n,
            case=case,
            **sizes,
            full=len(full),
            outbox=len(
                json.dumps(
                    delivery.to_dict()["outbox"],
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode()
            ),
        )
        for trial in range(repeat):
            for backend in BACKENDS:
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    (root / "n").write_text(str(n))
                    if backend == "json":
                        for name in ("full", "full.bak"):
                            (root / name).write_bytes(full)
                    elif backend == "split":
                        (root / "cold-0").write_text(snapshot, encoding="utf-8")
                        Split(root, False).save(delivery)
                    else:
                        db = SQLite(root, False).db
                        db.execute(
                            "CREATE TABLE parts(id INTEGER PRIMARY KEY, body TEXT)"
                        )
                        db.executemany(
                            "INSERT INTO parts VALUES (?,?)",
                            [(1, JsonStateStore.dumps(delivery)), (2, snapshot)],
                        )
                        db.commit()
                        db.close()
                    output = subprocess.check_output(
                        [
                            sys.executable,
                            "-m",
                            "scripts.benchmark_storage",
                            "--worker",
                            tmp,
                            backend,
                            case,
                        ]
                    )
                    emit(n=n, trial=trial, **json.loads(output))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sizes", nargs="+", type=int, default=[4000, 8000])
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--worker", nargs=3, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker:
        root, backend, case = args.worker
        emit(**asyncio.run(measure(Path(root), backend, case)))
        return
    if not __debug__ or args.repeat < 1 or min(args.sizes) < 4:
        parser.error("requires assertions, positive repeat and at least four records")
    emit(
        system=platform.system(),
        release=platform.release(),
        arch=platform.machine(),
        python=platform.python_version(),
        sqlite=sqlite3.sqlite_version,
        render_ms=None,
        network_ms=None,
    )
    for n in args.sizes:
        run(n, args.repeat)


if __name__ == "__main__":
    main()
