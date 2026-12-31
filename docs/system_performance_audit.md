# System performance audit (December 31, 2026)

## Reproduction
Run from the repository root:

```bash
python -m tools.benchmark_system_hotpaths --copies 500 --delay-ms 8
python -m tools.benchmark_system_hotpaths --copies 2000 --delay-ms 8
python tools/benchmark_battle_card.py --cold-runs 3 --warm-runs 8
python -m unittest tools.test_system_hotpaths
```

The hot-path benchmark uses a temporary SQLite database, real profile reconciliation,
real inventory and BattleSession creation, synthetic duplicate Beys, fake Discord
transport, and an artificial 8ms delay per instrumented store operation to model
remote database overhead. Reported medians are local measurements, not production
MySQL/Discord timings. Compare on the same machine and settings.

| Operation (500 Beys per player) | Before | After | Profile reads before/after |
|---|---:|---:|---:|
| Inventory build | 209.0ms | 42.9ms | 5 → 1 |
| Normal two-player battle setup | 614.5ms | 102.9ms | 10 → 2 |
| Chat XP reward | 86.7ms | 39.2ms | 2 → 1 |

The original inventory/Chat XP performed blocking store I/O on the event-loop
thread. After the changes they perform zero store I/O on that thread. The
500-copy test observed median peak loop delay of 30.7 → 7.1ms for inventory,
50.7 → 19.7ms for match setup, and 21.2 → 5.4ms for chat awards. Timings vary;
the store-operation counts are asserted in a regression suite. A 2,000-copy
profile was also exercised; no storage limits, exact instance IDs, or combat
rules were changed.

## Changes grouped by impact

* **Profile read path:** plain SELECT for unchanged, reconciled profiles; migrations
  re-read and commit atomically. Starter command gates only read existing fields.
* **Inventory, Bladers, Bit Beasts, and cards:** reuse one detached profile, index
  physical components and deck membership once, prepare inventory snapshots outside
  Discord's gateway loop. Preserve exact copy identity, parts, favorites and all
  cached category/pagination controls. Recognize mount buttons immediately.
* **Combat:** one loaded profile per human during normal battle construction.
  Reuse mastery, equipped cards and bonus snapshot; build a single component
  ledger per assembly. Unknown Org raid panels/close operations overlap, while all
  moves still have to be committed before any round resolves.
* **Chat and events:** trainer and Bey XP in one atomic background transaction.
  Move remaining high-frequency synchronous spawn fsync and XP paths off the
  event loop. Sparse vote reminder, avatar reward and corruption notification workers fetch
  candidate profiles instead of deserializing the entire player registry. Community XP refusal reads bypass full inventory migration and cold community settings reads coalesce off the gateway thread.
* **Render contention:** bounded dedicated pools (3 general card, 2 battle card
  workers) leave the default executor available to DB operations. Existing card
  formats, quality and caches stay intact; old boss Pillow fallback no longer
  blocks Discord's gateway. A saturation regression proves DB and battle work
  remain available while three info render workers are occupied.
* **Live diagnostics:** `;ping` adds the last minute's processing delay (P95/peak)
  to Discord WebSocket/API timing. Rate-limited warnings log stalls >=250ms.

The prior marketplace PR separately eliminates per-member profile scans and
blocks excessive listings. Vote amounts, Corruption forms, Turbo Wings, Unknown
Org stages/Judgement, rewards, timers, rarity/stat values and game mechanics are
unchanged here. The normal battle renderer already showed a ~12ms warm median
and ~149ms cold median in the synthetic local benchmark, so this change targets
contention, duplicate profile work and event-loop blocking rather than degrading
artwork or changing battle rules.

## Deployment
The production host, actual SQL latency, CPU/memory pressure, Discord network
timings and live event-loop measurements were unavailable during the audit.
After deployment use `;ping` and gateway/lag warnings during a busy server and
compare against the current revision. A slow Discord API with low processing
delay is different from a bot CPU/DB stall.
