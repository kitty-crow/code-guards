"""Adaptive retention: no network, GPU, or source scan required."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from inference_cache_retention import begin, connect, export, finish, restore, state, TOKEN_ENV
from inference_cache_store import WindowCache, export_snapshot, import_snapshot


class RetentionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = connect(self.root / "cache")
        self.addCleanup(self.db.close)
        self.a, self.b, self.c = "a"*64, "b"*64, "c"*64

    def worker(self, token, hits=(), additions=(), raw=False):
        with patch.dict(os.environ, {TOKEN_ENV: token}):
            cache = WindowCache(self.root / "cache", "test")
            try:
                cache.get_many(hits)
                cache.put_many((key, .6, .4) for key in additions)
                if raw:
                    pair = ((1.,2.,3.),(4.,5.,6.))
                    cache.put_raw_many(((self.a, pair),), "provider")
                    cache.get_raw_many([self.a], "provider")
            finally:
                cache.close()

    def lives(self, key):
        row = self.db.execute("SELECT expires FROM retention WHERE kind='windows' AND key=?", (key,)).fetchone()
        return None if row is None else row[0] - state(self.db)[1]

    def scan(self, token, hits=(), additions=(), **kwargs):
        begin(self.db, token, **kwargs)
        self.worker(token, hits, additions)
        return finish(self.db, token, **kwargs)

    def test_adaptive_lives_reward_once_and_expire(self):
        self.scan("one", additions=[self.a,self.b])
        self.assertEqual(self.lives(self.a), 3)
        self.scan("two", hits=[self.a]*20)
        self.assertEqual(self.lives(self.a), 4)
        self.assertEqual(self.lives(self.b), 2)
        self.scan("three", hits=[self.a])
        self.scan("four", hits=[self.a])
        self.assertIsNone(self.lives(self.b))
        self.assertEqual(self.lives(self.a), 6)
        for n in range(5, 20):
            self.scan(str(n), hits=[self.a])
        self.assertEqual(self.lives(self.a), 10)

    def test_failed_and_duplicate_attempts_do_not_age_or_reward(self):
        self.scan("one", additions=[self.a])
        begin(self.db, "failed")
        self.worker("failed", [self.a]*10, [self.b])
        self.assertEqual(self.lives(self.a), 3)
        self.scan("retry", hits=[self.a])
        self.assertEqual(self.lives(self.a), 4)
        self.assertEqual(self.lives(self.b), 2)
        self.assertTrue(finish(self.db, "retry")["already_completed"])
        self.assertEqual(state(self.db)[1], 2)

    def test_pressure_preserves_current_working_set(self):
        self.scan("one", additions=[self.a,self.b,self.c], budget=0)
        result = self.scan("two", hits=[self.a], budget=208)
        self.assertEqual(result["pressure_evicted"], 2)
        self.assertEqual(self.lives(self.a), 4)
        self.assertIsNone(self.lives(self.b))
        self.assertIsNone(self.lives(self.c))
        result = self.scan("three", hits=[self.a], budget=1)
        self.assertTrue(result["over_budget"])

    def test_raw_scores_expire_and_snapshot_does_not_resurrect(self):
        begin(self.db, "one")
        self.worker("one", additions=[self.a,self.b], raw=True)
        finish(self.db, "one")
        first = self.root / "first"
        export(self.db, first)
        mirror = connect(self.root / "mirror")
        self.addCleanup(mirror.close)
        self.assertTrue(restore(mirror, first)["restored"])
        self.scan("two", hits=[self.a])
        self.scan("three", hits=[self.a])
        self.scan("four", hits=[self.a])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM raw_nli").fetchone()[0], 0)
        second = self.root / "second"
        export(self.db, second)
        self.assertTrue(restore(mirror, second)["restored"])
        self.assertFalse(restore(mirror, first)["restored"])
        self.assertEqual(mirror.execute("SELECT key FROM windows").fetchall(), [(self.a,)])
        self.assertEqual(mirror.execute("SELECT COUNT(*) FROM raw_nli").fetchone()[0], 0)
        with self.assertRaises(ValueError):
            import_snapshot(first, self.root / "mirror")
        with self.assertRaises(ValueError):
            export_snapshot(self.root / "mirror", self.root / "legacy")

    def test_deterministic_export_and_divergent_lineage(self):
        self.scan("one", additions=[self.a])
        first, second = self.root / "first", self.root / "second"
        export(self.db, first)
        export(self.db, second)
        self.assertEqual({p.name:p.read_bytes() for p in first.iterdir()},
                         {p.name:p.read_bytes() for p in second.iterdir()})
        foreign = connect(self.root / "foreign")
        self.addCleanup(foreign.close)
        begin(foreign, "foreign")
        finish(foreign, "foreign")
        with self.assertRaises(ValueError):
            restore(foreign, first)
        self.assertEqual(state(foreign)[1], 1)

    def test_corrupt_snapshot_does_not_replace_live_database(self):
        self.scan("one", additions=[self.a])
        first = self.root / "first"
        export(self.db, first)
        mirror = connect(self.root / "mirror")
        self.addCleanup(mirror.close)
        restore(mirror, first)
        self.scan("two", hits=[self.a], additions=[self.b])
        second = self.root / "second"
        export(self.db, second)
        shard = next(second.glob("*.gz"))
        shard.write_bytes(shard.read_bytes()+b"corrupt")
        with self.assertRaises(ValueError):
            restore(mirror, second)
        self.assertEqual(state(mirror)[1], 1)
        self.assertEqual(mirror.execute("SELECT key FROM windows").fetchall(), [(self.a,)])

    def test_migrates_legacy_and_blocks_untracked_workers(self):
        legacy = WindowCache(self.root / "cache", "test")
        legacy.put_many([(self.a,.6,.4)])
        legacy.close()
        begin(self.db, "one")
        with self.assertRaises(RuntimeError):
            WindowCache(self.root / "cache", "test")
        self.worker("one", [self.a])
        finish(self.db, "one")
        self.assertEqual(self.lives(self.a), 4)


if __name__ == "__main__":
    unittest.main()
