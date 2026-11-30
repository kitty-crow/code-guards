"""Opt-in, single-owner cache retention. A generation is a completed full scan.

Scores remain content-addressed. Failed attempts may leave useful scores, but
never age entries or award lives. Snapshots are authoritative, not merge unions.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import uuid

TOKEN_ENV = "CODE_GUARDS_CACHE_SCAN_ID"
TABLES = ("windows", "raw_nli")
SCHEMA = (
    "CREATE TABLE IF NOT EXISTS windows (key TEXT PRIMARY KEY, same REAL NOT NULL, different REAL NOT NULL) WITHOUT ROWID",
    "CREATE TABLE IF NOT EXISTS raw_nli (key TEXT PRIMARY KEY, logits TEXT NOT NULL) WITHOUT ROWID",
    "CREATE TABLE IF NOT EXISTS retention_state (singleton INTEGER PRIMARY KEY CHECK(singleton=1), lineage TEXT NOT NULL, generation INTEGER NOT NULL, active TEXT)",
    "CREATE TABLE IF NOT EXISTS retention (kind TEXT NOT NULL, key TEXT NOT NULL, expires INTEGER NOT NULL, last_seen INTEGER NOT NULL, bytes INTEGER NOT NULL, PRIMARY KEY(kind,key)) WITHOUT ROWID",
    "CREATE TABLE IF NOT EXISTS retention_seen (kind TEXT NOT NULL, key TEXT NOT NULL, PRIMARY KEY(kind,key)) WITHOUT ROWID",
    "CREATE TABLE IF NOT EXISTS retention_completed (generation INTEGER PRIMARY KEY, token TEXT NOT NULL UNIQUE)",
    "CREATE INDEX IF NOT EXISTS retention_expiry ON retention(expires,last_seen)",
)


def connect(root: Path) -> sqlite3.Connection:
    root.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(root / "windows.sqlite3", timeout=30)
    db.execute("PRAGMA busy_timeout=30000")
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=FULL")
    return db


def managed(db: sqlite3.Connection) -> bool:
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='retention_state'").fetchone() is not None


def state(db: sqlite3.Connection):
    if not managed(db):
        return None
    return db.execute("SELECT lineage,generation,active FROM retention_state WHERE singleton=1").fetchone()


def schema(db: sqlite3.Connection) -> None:
    for sql in SCHEMA:
        db.execute(sql)


def token_valid(token: str) -> None:
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", token):
        raise ValueError("Invalid cache scan identity")


def policy(initial: int, maximum: int, reward: int, budget: int) -> None:
    if not 1 <= initial <= maximum <= 365 or not 1 <= reward <= maximum or budget < 0:
        raise ValueError("Invalid cache retention policy")


def require_worker(db: sqlite3.Connection, token: str | None) -> None:
    current = state(db)
    if token is not None or current is not None:
        if current is None or token is None or current[2] != token:
            raise RuntimeError("Managed cache requires the active scan identity")


def mark(db: sqlite3.Connection, kind: str, keys, token: str | None) -> None:
    if token is None:
        return
    require_worker(db, token)
    db.executemany("INSERT OR IGNORE INTO retention_seen VALUES (?,?)",
                   ((kind, key) for key in keys))


def size_expression(kind: str) -> str:
    # Estimated logical bytes, including metadata/key/index overhead, not file size.
    if kind == "windows":
        return "128+length(key)+16"
    if kind == "raw_nli":
        return "128+length(key)+length(CAST(logits AS BLOB))"
    raise ValueError("Unknown cache table")


def initialise_untracked(db: sqlite3.Connection, generation: int, initial: int) -> None:
    for kind in TABLES:
        db.execute(
            f"INSERT OR IGNORE INTO retention SELECT ?,key,?,?,{size_expression(kind)} FROM {kind}",
            (kind, generation + initial, generation))


def begin(db: sqlite3.Connection, token: str, initial: int = 3, maximum: int = 10,
          reward: int = 2, budget: int = 512 * 1024 * 1024) -> dict:
    token_valid(token)
    policy(initial, maximum, reward, budget)
    with db:
        db.execute("BEGIN IMMEDIATE")
        schema(db)
        db.execute("INSERT OR IGNORE INTO retention_state VALUES (1,?,0,NULL)", (uuid.uuid4().hex,))
        _, generation, active = state(db)
        if db.execute("SELECT 1 FROM retention_completed WHERE token=?", (token,)).fetchone():
            raise ValueError("Scan identity already completed")
        if active != token:
            db.execute("DELETE FROM retention_seen")
            db.execute("UPDATE retention_state SET active=? WHERE singleton=1", (token,))
        initialise_untracked(db, generation, initial)
    return {"generation": generation, "active": token}


def evict(db: sqlite3.Connection, generation: int, budget: int) -> tuple[int, int, int]:
    db.execute("CREATE TEMP TABLE IF NOT EXISTS retention_victims (kind TEXT,key TEXT,PRIMARY KEY(kind,key)) WITHOUT ROWID")
    db.execute("DELETE FROM retention_victims")
    db.execute("INSERT INTO retention_victims SELECT kind,key FROM retention WHERE expires<=?", (generation,))
    expired = db.execute("SELECT COUNT(*) FROM retention_victims").fetchone()[0]
    logical = db.execute("SELECT COALESCE(SUM(bytes),0) FROM retention WHERE expires>?", (generation,)).fetchone()[0]
    pressure = 0
    if budget and logical > budget:
        # Protect today's working set. Evict the lowest life/oldest unused records first.
        # If the working set alone exceeds the budget, report rather than thrash.
        cursor = db.execute("SELECT kind,key,bytes FROM retention WHERE expires>? AND last_seen<? ORDER BY expires,last_seen,kind,key", (generation, generation))
        while logical > budget:
            batch = cursor.fetchmany(1024)
            if not batch:
                break
            victims = []
            for kind, key, size in batch:
                if logical <= budget:
                    break
                victims.append((kind, key))
                logical -= size
            db.executemany("INSERT INTO retention_victims VALUES (?,?)", victims)
            pressure += len(victims)
        cursor.close()
    for kind in TABLES:
        db.execute(f"DELETE FROM {kind} WHERE key IN (SELECT key FROM retention_victims WHERE kind=?)", (kind,))
    db.execute("DELETE FROM retention WHERE (kind,key) IN (SELECT kind,key FROM retention_victims)")
    return expired, pressure, logical


def finish(db: sqlite3.Connection, token: str, initial: int = 3, maximum: int = 10,
           reward: int = 2, budget: int = 512 * 1024 * 1024) -> dict:
    token_valid(token)
    policy(initial, maximum, reward, budget)
    with db:
        db.execute("BEGIN IMMEDIATE")
        current = state(db)
        if current is None:
            raise ValueError("Cache generation not begun")
        _, generation, active = current
        if db.execute("SELECT 1 FROM retention_completed WHERE token=?", (token,)).fetchone():
            return {"generation": generation, "already_completed": True}
        if active != token:
            raise ValueError("Scan identity is not active")
        generation += 1
        # Existing hits gain reward once, independently of GPU count or duplicate reads.
        db.execute("UPDATE retention SET expires=MIN(?,expires+?),last_seen=? WHERE (kind,key) IN (SELECT kind,key FROM retention_seen)",
                   (generation + maximum, reward, generation))
        # New results start with initial lives, not an extra reuse reward.
        initialise_untracked(db, generation, initial)
        # Policy changes also cap unused entries; initial/maximum cannot be negative.
        db.execute("UPDATE retention SET expires=? WHERE expires>?", (generation + maximum, generation + maximum))
        expired, pressure, logical = evict(db, generation, budget)
        db.execute("INSERT INTO retention_completed VALUES (?,?)", (generation, token))
        db.execute("UPDATE retention_state SET generation=?,active=NULL WHERE singleton=1", (generation,))
        hits = db.execute("SELECT COUNT(*) FROM retention_seen").fetchone()[0]
        db.execute("DELETE FROM retention_seen")
    return {"generation": generation, "seen": hits, "expired": expired,
            "pressure_evicted": pressure, "estimated_bytes": logical,
            "budget_bytes": budget, "over_budget": bool(budget and logical > budget),
            "sqlite_allocated_bytes": db.execute("PRAGMA page_count").fetchone()[0] * db.execute("PRAGMA page_size").fetchone()[0],
            "sqlite_free_pages": db.execute("PRAGMA freelist_count").fetchone()[0]}


def digest(path: Path) -> str:
    sha = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            sha.update(block)
    return sha.hexdigest()


def completed(db: sqlite3.Connection) -> list[str]:
    return [row[0] for row in db.execute("SELECT token FROM retention_completed ORDER BY generation")]


def shard_record(path: Path, rows: int) -> dict:
    if path.stat().st_size >= 90 * 1024 * 1024:
        raise ValueError("Managed shard exceeds Git file budget")
    return {"name": path.name, "rows": rows, "sha256": digest(path)}


def export(db: sqlite3.Connection, target: Path) -> None:
    current = state(db)
    if current is None or current[2] is not None:
        raise ValueError("Only completed cache generations may be published")
    lineage, generation, _ = current
    target.mkdir(parents=True, exist_ok=True)
    if any(target.iterdir()):
        raise ValueError("Managed snapshot target must be empty")
    shards = []
    for kind in TABLES:
        count = db.execute(f"SELECT COUNT(*) FROM {kind}").fetchone()[0]
        fields = "s.same,s.different" if kind == "windows" else "s.logits"
        rows = db.execute(f"SELECT s.key,{fields},r.expires,r.last_seen FROM {kind} s JOIN retention r ON r.kind=? AND r.key=s.key ORDER BY s.key", (kind,))
        handle = writer = None
        path = None
        written = total = 0
        try:
            for row in rows:
                name = kind + "-" + row[0][:2] + ".jsonl.gz"
                if not re.fullmatch(r"(windows|raw_nli)-[0-9a-f]{2}\.jsonl\.gz", name):
                    raise ValueError("Invalid cache key")
                if path is None or path.name != name:
                    if writer is not None:
                        writer.close()
                        handle.close()
                        shards.append(shard_record(path, written))
                    path = target / name
                    handle = path.open("wb")
                    writer = gzip.GzipFile(filename="", fileobj=handle, mode="wb", mtime=0)
                    written = 0
                writer.write((json.dumps(row, separators=(",", ":"), allow_nan=False) + "\n").encode())
                written += 1
                total += 1
        finally:
            if writer is not None:
                writer.close()
                handle.close()
                shards.append(shard_record(path, written))
        if total != count:
            raise ValueError("Untracked cache scores cannot be published")
    manifest = {"schema": 1, "lineage": lineage, "generation": generation,
                "completed": completed(db), "shards": shards}
    (target / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")


def restore(db: sqlite3.Connection, source: Path) -> dict:
    manifest = json.loads((source / "manifest.json").read_text(encoding="utf-8"))
    lineage, generation, history = manifest["lineage"], manifest["generation"], manifest["completed"]
    if (manifest["schema"] != 1 or not re.fullmatch(r"[0-9a-f]{32}", lineage)
            or type(generation) is not int or generation < 0 or len(history) != generation
            or len(set(history)) != generation):
        raise ValueError("Invalid managed snapshot identity")
    for token in history:
        token_valid(token)
    current = state(db)
    if current is not None:
        if current[0] != lineage:
            raise ValueError("Cache lineage conflict; do not merge unrelated writers")
        local_history = completed(db)
        common = min(generation, current[1])
        if local_history[:common] != history[:common]:
            raise ValueError("Divergent cache generation history")
        if current[1] >= generation:
            return {"generation": current[1], "restored": False}
    # Validate all rows and hashes before replacing any live scores.
    with tempfile.TemporaryDirectory() as tmp:
        fresh = connect(Path(tmp))
        try:
            with fresh:
                schema(fresh)
                fresh.execute("INSERT INTO retention_state VALUES (1,?,?,NULL)", (lineage, generation))
                fresh.executemany("INSERT INTO retention_completed VALUES (?,?)", enumerate(history, 1))
                names = set()
                for shard in manifest["shards"]:
                    name = shard["name"]
                    if (name in names or not re.fullmatch(r"(windows|raw_nli)-[0-9a-f]{2}\.jsonl\.gz", name)
                            or digest(source / name) != shard["sha256"]):
                        raise ValueError("Invalid or corrupt managed snapshot shard")
                    names.add(name)
                    kind, prefix = name.split("-")
                    prefix = prefix[:2]
                    count = 0
                    with gzip.open(source / name, "rt", encoding="utf-8") as stream:
                        for line in stream:
                            row = json.loads(line)
                            if len(row) != (5 if kind == "windows" else 4):
                                raise ValueError("Invalid cache row width")
                            key, *payload, expires, seen = row
                            if (not re.fullmatch(r"[0-9a-f]{64}", key) or not key.startswith(prefix)
                                    or type(expires) is not int or type(seen) is not int
                                    or not 0 <= seen <= generation < expires):
                                raise ValueError("Invalid cache retention row")
                            if kind == "windows":
                                if not all(type(x) in (int, float) and math.isfinite(x) for x in payload):
                                    raise ValueError("Invalid scores")
                                fresh.execute("INSERT INTO windows VALUES (?,?,?)", (key, *payload))
                                size = 128 + len(key) + 16
                            else:
                                logits = json.loads(payload[0])
                                if (not isinstance(logits, list) or len(logits) != 2
                                        or any(not isinstance(pair, list) or len(pair) != 3 or
                                               any(type(x) not in (int, float) or not math.isfinite(x) for x in pair)
                                               for pair in logits)):
                                    raise ValueError("Invalid raw scores")
                                fresh.execute("INSERT INTO raw_nli VALUES (?,?)", (key, payload[0]))
                                size = 128 + len(key) + len(payload[0].encode())
                            fresh.execute("INSERT INTO retention VALUES (?,?,?,?,?)", (kind, key, expires, seen, size))
                            count += 1
                    if count != shard["rows"]:
                        raise ValueError("Snapshot row count mismatch")
                if names != {p.name for p in source.glob("*.jsonl.gz")}:
                    raise ValueError("Unlisted snapshot shards")
            # SQLite backup replaces the destination atomically under its own transaction.
            fresh.backup(db)
        finally:
            fresh.close()
    return {"generation": generation, "restored": True}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["begin", "finish", "export", "restore", "status", "compact"])
    parser.add_argument("--cache-dir", type=Path, required=True)
    parser.add_argument("--scan-id")
    parser.add_argument("--snapshot-dir", type=Path)
    parser.add_argument("--initial", type=int, default=3)
    parser.add_argument("--maximum", type=int, default=10)
    parser.add_argument("--reward", type=int, default=2)
    parser.add_argument("--budget-bytes", type=int, default=512 * 1024 * 1024)
    args = parser.parse_args()
    db = connect(args.cache_dir)
    try:
        if args.action in ("begin", "finish"):
            fn = begin if args.action == "begin" else finish
            print(json.dumps(fn(db, args.scan_id, args.initial, args.maximum, args.reward, args.budget_bytes)))
        elif args.action == "export":
            export(db, args.snapshot_dir)
        elif args.action == "restore":
            print(json.dumps(restore(db, args.snapshot_dir)))
        elif args.action == "compact":
            if state(db) is None or state(db)[2] is not None:
                raise ValueError("Compact only an idle managed cache")
            db.execute("VACUUM")
        else:
            print(json.dumps({"state": state(db)}))
    finally:
        db.close()


if __name__ == "__main__":
    main()
