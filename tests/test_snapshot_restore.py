"""Unit tests for batched admin snapshot restore and error/fallback safety."""
from __future__ import annotations

import asyncio
import threading
import types
import unittest
from unittest.mock import patch

from utils import snapshot as SN


class _FakeStore:
    def __init__(self, existing: dict[str, dict]):
        self.data = dict(existing)
        self.put_many_calls = 0

    def load_all(self) -> dict[str, dict]:
        return {k: dict(v) for k, v in self.data.items()}

    def put_many(self, batch: dict[str, dict], touch: bool = True) -> None:
        self.put_many_calls += 1
        self.data.update(batch)


class TestSnapshotRestoreFix(unittest.TestCase):
    def test_christmas_2026_is_in_side_files(self):
        keys = {k for k, _ in SN.SIDE_FILES}
        self.assertIn("christmas_2026", keys)

    def test_restore_everything_uses_single_batch_and_skips_malformed(self):
        store = _FakeStore({"1": {"user_id": "1", "coins": 10}})
        fake_db = types.SimpleNamespace(
            _users_lock=threading.Lock(),
            USER_STORE=store,
            _default_profile=lambda uid: {"user_id": uid, "coins": 0},
        )
        snap = {
            "profiles": {
                "1": {"user_id": "1", "coins": 500},
                "2": {"user_id": "2", "coins": 900},
                "bad": "not-a-dict",
            },
            "files": {},
        }
        with patch.dict("sys.modules", {"utils.database": fake_db}):
            res = asyncio.run(SN.restore(snap, (SN.ALL,)))

        self.assertEqual(store.put_many_calls, 1)
        self.assertEqual(res["profiles"], 2)
        self.assertEqual(res["skipped"], 1)
        self.assertEqual(store.data["1"]["coins"], 500)
        self.assertEqual(store.data["2"]["coins"], 900)

    def test_restore_section_preserves_other_fields_in_single_batch(self):
        store = _FakeStore({
            "1": {"user_id": "1", "coins": 9999, "inventory": ["OldBey"]},
        })
        fake_db = types.SimpleNamespace(
            _users_lock=threading.Lock(),
            USER_STORE=store,
            _default_profile=lambda uid: {"user_id": uid, "coins": 0},
        )
        snap = {
            "profiles": {
                "1": {"user_id": "1", "coins": 1, "inventory": ["Wolborg"]},
            },
            "files": {},
        }
        with patch.dict("sys.modules", {"utils.database": fake_db}):
            res = asyncio.run(SN.restore(snap, ("beys",)))

        self.assertEqual(store.put_many_calls, 1)
        self.assertEqual(res["profiles"], 1)
        self.assertEqual(store.data["1"]["coins"], 9999)
        self.assertEqual(store.data["1"]["inventory"], ["Wolborg"])


if __name__ == "__main__":
    unittest.main()
