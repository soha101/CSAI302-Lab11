# Practice 11 results

## Required cases

The "without" outcomes come from temporary experiments that switched off one protection; `student.py` keeps all of them.

| Case | Observed outcome | Why |
|---|---|---|
| 1. Cold get, then a second server | Server A: `loader`. Server B: `L2`. 1 loader call in total. | A's load filled the shared L2, so B finds the value before it would reach the loader. |
| 2. 32 threads, one missing key, 0.2 s loader | With single flight: 1 call. Without: 32 calls. With a raising loader: 1 call and all 32 callers get the error. Without single flight: 32 calls and 32 errors. | Followers wait on the leader's flight and share its value or exception. Nothing is cached after an error. |
| 3. Stale fill race | Order: A starts loading "old"; the database changes to "new"; B invalidates; A's load finishes. With rule 5: L2 and A's L1 are empty, and the next get loads "new". Without it: L2 and L1 hold "old", and the next get returns "old" from L1. | The invalidation marks A's flight stale, so its result is returned to its callers but not stored. |
| 4. Missing product, 1,000 lookups | With negative caching: 1 loader call. Without: 1,000. Product created at t = 1 s (`negative_ttl` = 10 s): still `None` at t = 1 s, visible at t = 11 s. Without negative caching it is visible at once. | Creating the product without `put` or `invalidate` leaves the negative entry until it expires. Either call removes it immediately. |
| 5. Learned index | See the table below. | A larger `eps` gives fewer segments but more probes. |

| Keys | eps | Segments | Average probes | log2(n) |
|---|---|---|---|---|
| sequential | 8 | 1 | 1.0 | 17.6 |
| sequential | 64 | 1 | 1.0 | 17.6 |
| uniform | 8 | 1,035 | 3.4 | 17.6 |
| uniform | 64 | 17 | 6.1 | 17.6 |
| lognormal | 8 | 1,037 | 3.3 | 17.6 |
| lognormal | 64 | 60 | 6.0 | 17.6 |

Binary search over 200,000 keys needs about 17.6 comparisons. The learned index's final search needs far fewer, because it only looks inside the error window. These probes do not include finding the segment.

## Part C questions

**1.** buyers(laptop) = {u1, u2, u3} and buyers(mouse) = {u1, u2, u6}, so the shared buyers are {u1, u2}. The similarity is 2 / sqrt(3 × 3) = 2/3 ≈ 0.6667. The code gives the same value, and `test_similarity` checks it.

**2.** A grocery shop is one example, because customers buy items like milk and bread repeatedly. I would mark these as repeatable items and change the candidate filtering so that previously purchased repeatable items can still be recommended, while non-repeatable items remain excluded after purchase. Purchase dates and counts could also help rank repeatable items based on when the customer may need them again.

**3.** A new user has no purchases, so the code returns the most popular items, with ties ordered by name. It can never recommend an item that nobody has bought, because items are taken only from the purchase pairs. Such an item has no buyers, no similarity and no popularity.

**4.** I would cache recommendation lists in the L1/L2 TieredCache using a key such as rec:<user>:<n>, with a loader that calls recommend. A user's cached list must be invalidated when their purchases change. Purchases by other users can also affect similarity scores and popularity, so recommendation lists should be invalidated when relevant interaction data changes or allowed to expire using a suitable TTL. Lists should also be invalidated when recommended products are removed from the catalogue.

**5.** This is called popularity bias: popular items get shown more, so they are bought more and become even more popular. One way to reduce it is to reserve a few places for less popular or new items. Another is to lower the score of items in proportion to their popularity.

## Benchmark

### Cache: 40,000 requests on 4 servers

| L1 | L1 hits | L2 hits | Loader calls | Negative hits | Stale reads |
|---|---|---|---|---|---|
| off | 0.0% | 71.7% | 11,218 | 74 | 0 |
| 50 entries | 27.5% | 44.2% | 11,217 | 74 | 0 |
| 500 entries | 30.9% | 40.8% | 11,214 | 74 | 0 |

L1 mostly moves hits from L2 to the local process, so it saves trips to the shared cache but hardly changes database load. Going from 50 to 500 entries adds little, which fits a workload where a few keys are very popular and L1 entries expire after 5 s. No stale reads were seen.

The dashboard's chart shows loader calls per 100 reads over time with a 50-entry L1.

### Single flight

| Case | Loader calls | Wall time |
|---|---|---|
| 32 threads, one cold key, 0.2 s loader | 1 | 211 ms |

All 32 threads shared one load, so the total time is about one loader delay.

### Learned index

| Keys | eps | Segments | B+tree leaves | Average probes | log2(n) | Build |
|---|---|---|---|---|---|---|
| sequential | 8 | 1 | 3,125 | 1.0 | 17.6 | 0.15 s |
| sequential | 64 | 1 | 3,125 | 1.0 | 17.6 | 0.09 s |
| uniform | 8 | 1,035 | 3,125 | 3.4 | 17.6 | 0.13 s |
| uniform | 64 | 17 | 3,125 | 6.1 | 17.6 | 0.10 s |
| lognormal | 8 | 1,037 | 3,125 | 3.3 | 17.6 | 0.10 s |
| lognormal | 64 | 60 | 3,125 | 6.0 | 17.6 | 0.10 s |
| uniform + 5,000 inserts | 32 | 20 | | | | 5 retrains |

Sequential keys lie on one line. Uniform and lognormal keys need more segments, but far fewer than the number of B+tree leaves. The inserts caused 5 full rebuilds, one for every 1,000 new keys. Build times depend on the machine.

## Cache invariants

- After `invalidate` or `put` returns, no server serves the earlier value from L1 or L2.
- A load that started before an invalidation is never stored. Its own callers still receive the value it read, and later callers start a new load.
- L1 never holds more than `l1_size` entries.
- Loader errors are never cached.
- If the database changes without `put` or `invalidate`, an old value can be served for up to `l2_ttl + l1_ttl` (65 s by default), because an L2 entry can be copied to L1 just before it expires. An old "not found" can last up to `negative_ttl + min(l1_ttl, negative_ttl)` (15 s by default).
- Between a database write and the matching `invalidate`, the old value can still be served.

## Comparison with the lab's B+tree

Measured with the lab's `BPlusTree` (64 keys per leaf) on the benchmark's data sets. Learned index size is counted as 24 bytes per segment; this is an estimate of a compact layout, not Python memory use.

| Keys | B+tree comparisons | B+tree size | Learned segments, eps 8 / 64 | Learned size, eps 8 / 64 |
|---|---|---|---|---|
| sequential | 18.8 | 49.6 KB | 1 / 1 | 0.02 / 0.02 KB |
| uniform | 18.8 | 49.6 KB | 1,035 / 17 | 24.3 / 0.4 KB |
| lognormal | 18.8 | 49.6 KB | 1,037 / 60 | 24.3 / 1.4 KB |

The B+tree count covers the whole lookup, while `last_probes` covers only the final search, so the two are not directly comparable. A learned lookup also binary searches the segment starts (about 10 to 11 extra comparisons for 1,000 segments, 5 to 6 for 60). The learned index is smaller here, but a B+tree handles inserts and deletes locally, while this index rebuilds all segments.

## Representation and known simplifications

- A segment is `(first key, first position, slope, last position)`.
- L1 is an `OrderedDict`. The store adds a heap of expiry times so expired keys are removed before LRU eviction.
- A cached "not found" is stored as `None`, so `put(key, None)` also reads as "not found".
- All caches on one store share one lock for cache updates. It is not held during loads, but it limits parallel cache hits.
- Publish/subscribe is in memory and immediate. A real network could delay or lose messages, and there is no unsubscribe.
- `LearnedIndex` is not thread-safe and has no delete.
- The recommender rebuilds the buyer sets on every call.

## Test evidence

Run with Python 3.12.0:

- `test_student.py`: `Ran 19 tests ... OK`
- `test_extra.py`: `Ran 5 tests ... OK`
- `benchmark.py`: completed and wrote `practice_dashboard.html`, with 0 stale reads
