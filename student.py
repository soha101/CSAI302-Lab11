"""Practice 11: a two-tier cache, a learned index, and a simple recommender."""

import bisect
import heapq
import math
import threading
import time
from collections import OrderedDict

MISSING = object()          # "no entry" marker returned by SharedStore.get


# ===================================================== Part A: the two-tier cache
class SharedStore:
    """The L2 tier (like Redis), shared by every TieredCache. Must be thread-safe."""

    def __init__(self, clock=time.monotonic, max_keys=None):
        self.clock = clock
        self.max_keys = max_keys
        self._data = OrderedDict()      # key -> (value, expires_at or None), LRU first
        self._expiries = []             # heap of (expires_at, sequence, key)
        self._sequence = 0              # tie-breaker, so keys are never compared
        self._subscribers = []
        self._lock = threading.RLock()
        # Held by the TieredCaches so that fills and invalidations cannot interleave.
        self.coherence_lock = threading.RLock()

    def _purge_expired(self):
        now = self.clock()
        while self._expiries and self._expiries[0][0] <= now:
            expires_at, _, key = heapq.heappop(self._expiries)
            entry = self._data.get(key)
            # The key may have been overwritten since this heap record was made.
            if entry is not None and entry[1] == expires_at:
                del self._data[key]

    def get(self, key):
        with self._lock:
            self._purge_expired()
            entry = self._data.get(key)
            if entry is None:
                return MISSING
            self._data.move_to_end(key)
            return entry[0]

    def set(self, key, value, ttl=None) -> None:
        with self._lock:
            self._purge_expired()
            expires_at = None if ttl is None else self.clock() + ttl
            self._data[key] = (value, expires_at)
            self._data.move_to_end(key)
            if expires_at is not None:
                self._sequence += 1
                heapq.heappush(self._expiries, (expires_at, self._sequence, key))
                self._purge_expired()   # a ttl <= 0 is already expired
            if self.max_keys is not None:
                while len(self._data) > self.max_keys:
                    self._data.popitem(last=False)

    def delete(self, key) -> bool:
        with self._lock:
            self._purge_expired()
            return self._data.pop(key, None) is not None

    def subscribe(self, callback) -> None:
        with self._lock:
            self._subscribers.append(callback)

    def publish(self, message) -> None:
        with self._lock:
            subscribers = list(self._subscribers)
        for callback in subscribers:    # called without the data lock
            callback(message)


class _Flight:
    """One load in progress; other callers of the same key wait on it."""

    def __init__(self):
        self.done = threading.Event()
        self.value = None
        self.error = None
        self.stale = False


class TieredCache:
    """One application server's cache: L1 (in process) -> L2 (SharedStore) -> loader."""

    def __init__(self, loader, store, clock=time.monotonic, l1_size=128, l1_ttl=5.0, l2_ttl=60.0,
                 negative_ttl=10.0):
        self.stats = {"l1_hits": 0, "l2_hits": 0, "loads": 0, "negative_hits": 0}
        self.last_tier = None
        self.loader = loader
        self.store = store
        self.clock = clock
        self.l1_size = l1_size
        self.l1_ttl = l1_ttl
        self.l2_ttl = l2_ttl
        self.negative_ttl = negative_ttl
        self._l1 = OrderedDict()        # key -> (value, expires_at), LRU first
        self._flights = {}              # key -> _Flight
        self._lock = store.coherence_lock
        store.subscribe(self._on_invalidate)

    def _on_invalidate(self, key):
        with self._lock:
            self._l1.pop(key, None)
            flight = self._flights.pop(key, None)   # later callers must load again
            if flight is not None:
                flight.stale = True

    def _l1_put(self, key, value):
        # A None value means "not in the database" and never outlives negative_ttl.
        ttl = self.l1_ttl if value is not None else min(self.l1_ttl, self.negative_ttl)
        self._l1[key] = (value, self.clock() + ttl)
        self._l1.move_to_end(key)
        while len(self._l1) > max(0, self.l1_size):
            self._l1.popitem(last=False)

    def _hit(self, tier, value):
        self.last_tier = tier
        self.stats["l1_hits" if tier == "L1" else "l2_hits"] += 1
        if value is None:
            self.stats["negative_hits"] += 1
        return value

    def get(self, key):
        with self._lock:
            entry = self._l1.get(key)
            if entry is not None:
                if self.clock() < entry[1]:
                    self._l1.move_to_end(key)
                    return self._hit("L1", entry[0])
                del self._l1[key]
            value = self.store.get(key)
            if value is not MISSING:
                self._l1_put(key, value)
                return self._hit("L2", value)
            self.last_tier = "loader"
            flight = self._flights.get(key)
            leader = flight is None
            if leader:
                flight = self._flights[key] = _Flight()
                self.stats["loads"] += 1

        if not leader:
            flight.done.wait()
            if flight.error is not None:
                raise flight.error
            return flight.value

        try:
            value = self.loader(key)    # outside the lock: other keys load in parallel
            with self._lock:
                if not flight.stale:
                    ttl = self.l2_ttl if value is not None else self.negative_ttl
                    self.store.set(key, value, ttl)
                    self._l1_put(key, value)
            flight.value = value
            return value
        except BaseException as exc:
            flight.error = exc
            raise
        finally:
            with self._lock:
                if self._flights.get(key) is flight:
                    del self._flights[key]
            flight.done.set()

    def put(self, key, value) -> None:
        with self._lock:
            self.store.publish(key)     # drops every L1 copy and marks loads stale
            self.store.set(key, value, self.l2_ttl)
            self._l1_put(key, value)

    def invalidate(self, key) -> None:
        with self._lock:
            self.store.delete(key)
            self.store.publish(key)


# ========================================== Part B: an error-bounded learned index
class LearnedIndex:
    """Piecewise linear index. Each segment is (first key, first position, slope, last position)."""

    def __init__(self, keys, eps=32, buffer_limit=256):
        self.eps = eps
        self.buffer_limit = buffer_limit
        self.segments = []
        self.last_probes = 0
        self.retrains = 0
        self._keys = sorted(keys)
        self._buffer = []
        self._build()

    def _build(self):
        """Greedy shrinking cone: keep every point of a segment within eps of one line."""
        keys, eps = self._keys, self.eps
        segments = []
        i, n = 0, len(keys)
        while i < n:
            k0 = keys[i]
            low, high = 0.0, math.inf
            j = i + 1
            while j < n:
                dx = keys[j] - k0
                new_low = max(low, (j - i - eps) / dx)
                new_high = min(high, (j - i + eps) / dx)
                if new_low > new_high:
                    break
                low, high = new_low, new_high
                j += 1
            slope = 0.0 if j == i + 1 else (low + high) / 2
            segments.append((k0, i, slope, j - 1))
            i = j
        self.segments = segments
        self._starts = [segment[0] for segment in segments]

    def predict(self, key) -> int:
        if not self.segments:
            return 0
        s = max(0, bisect.bisect_right(self._starts, key) - 1)
        k0, p0, slope, last = self.segments[s]
        position = p0 + round(slope * (key - k0))
        return min(last, max(p0, position))

    def lookup(self, key):
        self.last_probes = 0
        position = self.predict(key)
        lo = max(0, position - self.eps)
        hi = min(len(self._keys), position + self.eps + 1)
        while lo < hi:
            mid = (lo + hi) // 2
            self.last_probes += 1
            found = self._keys[mid]
            if found == key:
                return mid
            if found < key:
                lo = mid + 1
            else:
                hi = mid
        return None

    def contains(self, key) -> bool:
        if self.lookup(key) is not None:
            return True
        i = bisect.bisect_left(self._buffer, key)
        return i < len(self._buffer) and self._buffer[i] == key

    def insert(self, key) -> None:
        if self.contains(key):
            return
        bisect.insort(self._buffer, key)
        if len(self._buffer) >= self.buffer_limit:
            self._keys = list(heapq.merge(self._keys, self._buffer))
            self._buffer = []
            self._build()
            self.retrains += 1

    def range(self, lo, hi) -> list:
        parts = []
        for keys in (self._keys, self._buffer):
            parts.append(keys[bisect.bisect_left(keys, lo):bisect.bisect_left(keys, hi)])
        return list(heapq.merge(*parts))

    def __len__(self) -> int:
        return len(self._keys) + len(self._buffer)


# ======================================================== Part C: a simple recommender
def _buyers(interactions):
    buyers = {}
    for user, item in interactions:
        buyers.setdefault(item, set()).add(user)
    return buyers


def _cosine(x, y):
    if not x or not y:
        return 0.0
    return len(x & y) / math.sqrt(len(x) * len(y))


def item_similarity(interactions, a, b) -> float:
    """Cosine similarity of the sets of users who bought a and b."""
    buyers = _buyers(interactions)
    return _cosine(buyers.get(a, set()), buyers.get(b, set()))


def recommend(interactions, user, n=5) -> list:
    """Items the user has not bought, by summed similarity, then filled with popular items."""
    buyers = _buyers(interactions)
    bought = [item for item, users in buyers.items() if user in users]
    candidates = [item for item, users in buyers.items() if user not in users]
    scores = {j: math.fsum(_cosine(buyers[i], buyers[j]) for i in bought) for j in candidates}
    # Rounding makes mathematically equal scores tie despite floating-point noise.
    result = sorted((j for j in candidates if scores[j] > 0),
                    key=lambda j: (-round(scores[j], 12), j))
    chosen = set(result)
    result += sorted((j for j in candidates if j not in chosen),
                     key=lambda j: (-len(buyers[j]), j))
    return result[:max(0, n)]
