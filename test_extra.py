"""My own tests for Practice 11."""

import threading
import unittest

from student import MISSING, LearnedIndex, SharedStore, TieredCache


class ExtraTests(unittest.TestCase):
    def test_lru_eviction_order(self):
        store = SharedStore(max_keys=3)
        for key in "abc":
            store.set(key, key)
        store.get("a")                  # order is now b, c, a
        store.set("b", "B")             # order is now c, a, b
        store.set("d", "d")             # evicts c
        self.assertIs(store.get("c"), MISSING)
        store.set("e", "e")             # evicts a
        self.assertIs(store.get("a"), MISSING)
        self.assertEqual([store.get(k) for k in "bde"], ["B", "d", "e"])

    def test_loader_fails_then_succeeds(self):
        calls = []

        def loader(key):
            calls.append(key)
            if len(calls) == 1:
                raise ConnectionError("database down")
            return "value"

        store = SharedStore()
        cache = TieredCache(loader, store)
        with self.assertRaises(ConnectionError):
            cache.get("k")
        self.assertIs(store.get("k"), MISSING)
        self.assertEqual(cache.get("k"), "value")
        self.assertEqual(cache.get("k"), "value")
        self.assertEqual((len(calls), cache.last_tier), (2, "L1"))

    def test_stale_fill_invalidated_by_another_instance(self):
        data = {"p": "old"}
        started, release = threading.Event(), threading.Event()

        def loader(key):
            value = data[key]
            started.set()
            release.wait(5)
            return value

        store = SharedStore()
        reader, writer = TieredCache(loader, store), TieredCache(loader, store)
        result = []
        thread = threading.Thread(target=lambda: result.append(reader.get("p")))
        thread.start()
        self.assertTrue(started.wait(5))
        data["p"] = "new"
        writer.invalidate("p")
        release.set()
        thread.join()
        self.assertEqual(result, ["old"])
        self.assertIs(store.get("p"), MISSING)
        self.assertEqual(reader.get("p"), "new")
        self.assertEqual(reader.last_tier, "loader")

    def test_learned_index_huge_gap_and_negative_keys(self):
        keys = [-10**15, -5, -4, -3, 0, 1, 10**15]
        index = LearnedIndex(keys, eps=1)
        for position, key in enumerate(keys):
            self.assertLessEqual(abs(index.predict(key) - position), 1)
            self.assertEqual(index.lookup(key), position)
        for absent in (-10**16, -6, 2, 10**16):
            self.assertIsNone(index.lookup(absent))

    def test_put_on_one_server_read_from_another(self):
        store = SharedStore()
        a = TieredCache(lambda key: "from database", store)
        b = TieredCache(lambda key: "from database", store)
        self.assertEqual(b.get("p"), "from database")      # b now has an L1 copy
        a.put("p", "updated")
        self.assertEqual(b.get("p"), "updated")
        self.assertEqual(b.last_tier, "L2")


if __name__ == "__main__":
    unittest.main(verbosity=2)
