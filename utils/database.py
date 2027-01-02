"""
utils/database.py
-----------------
Centralised character lookups and player persistence helpers.
All Cogs import from here so file-path logic lives in exactly one place.

Level System
------------
  XP is earned by battling:  WIN = 100 XP,  LOSS = 40 XP.
  Level formula: level = floor(sqrt(xp / 50))  capped at MAX_LEVEL (9,999).
  XP to next level: (next_level)^2 * 50
  The curve itself lives in utils/trainer_levels.py and is re-exported here.
"""

import asyncio
import copy
import json
import logging
import os
import threading
from typing import Optional

# Re-exported so `from utils.database import MAX_LEVEL` keeps working.
from .trainer_levels import MAX_LEVEL          # noqa: F401
from .trainer_levels import COINS_PER_LEVEL    # noqa: F401
from .trainer_levels import level_from_xp      # noqa: F401
from .trainer_levels import level_reward       # noqa: F401
from .trainer_levels import level_up_payout    # noqa: F401
from .trainer_levels import xp_for_level       # noqa: F401
from .trainer_levels import xp_to_next_level   # noqa: F401
from .userstore import UserStore

log = logging.getLogger("beyblade_bot")

# ── Absolute paths (works regardless of CWD) ──────────────────────────────────
BASE_DIR       = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BEYS_PATH      = os.path.join(BASE_DIR, "beys")
BEYBLADES_PATH = BEYS_PATH  # deprecated path alias; use load_beyblades()
USERS_PATH     = os.path.join(BASE_DIR, "data", "users.json")
CONFIG_PATH    = os.path.join(BASE_DIR, "data", "config.json")
SPAWN_PATH     = os.path.join(BASE_DIR, "data", "spawn_state.json")
AVATARS_PATH   = os.path.join(BASE_DIR, "data", "avatar_inventory.json")
USERS_DB_PATH  = os.path.join(BASE_DIR, "data", "users.db")

# ── User registry backend ─────────────────────────────────────────────────────
# users.json used to be re-parsed and rewritten in full (~1 MB) on every single
# profile write. It is now backed by SQLite: one row touched per write instead
# of the whole registry. The public helpers below keep their old signatures, so
# no calling code had to change. users.json is imported automatically on first
# run and then left untouched as a rollback backup.
USER_STORE = UserStore(USERS_DB_PATH, USERS_PATH)

# ── Optional MySQL backend ────────────────────────────────────────────────────
# If MYSQL_URL is configured AND the host answers, the registry moves to MySQL
# so it survives a container rebuild. If it is missing, malformed, the driver
# isn't installed, or the host is simply down, everything stays on the local
# SQLite store and the bot runs normally. A hard dependency here would mean a
# database outage takes the whole bot offline, which is a worse failure than
# losing durability.
SQLITE_STORE = USER_STORE
MYSQL_STORE = None
BACKEND = "sqlite"


def _init_mysql() -> None:
    global USER_STORE, MYSQL_STORE, BACKEND
    try:
        from .secrets import get as _secret
        url = _secret("MYSQL_URL")
        if not url:
            return
        from .mysql_store import MySQLStore, migrate
        store = MySQLStore(url)
        ok, msg = store.probe()
        if not ok:
            log.warning(f"[db] MYSQL_URL set but unusable ({msg}) — "
                        f"staying on SQLite")
            return

        store.ensure_ready()
        if store.count() == 0 and SQLITE_STORE.count() > 0:
            log.info("[db] MySQL is empty — migrating the local registry across")
            rep = migrate(SQLITE_STORE, os.path.join(BASE_DIR, "data"), store)
            log.info(f"[db] migrated {rep['users']:,} profiles, "
                     f"kv: {rep['kv']}")
            if rep["errors"]:
                log.warning(f"[db] migration warnings: {rep['errors']}")

        MYSQL_STORE = store
        USER_STORE = store
        BACKEND = "mysql"
        log.info(f"[db] backend: MySQL ({msg}) — {store.count():,} profiles")
    except Exception as exc:
        log.warning(f"[db] MySQL init failed ({type(exc).__name__}: {exc}) — "
                    f"staying on SQLite")


_init_mysql()

# ── Per-file locks (Bug #1 fix: prevent concurrent read-modify-write corruption) ─
_users_lock  = threading.RLock()
_config_lock = threading.RLock()
_spawn_lock  = threading.RLock()
_avatar_lock = threading.RLock()

# ── Level system constants ────────────────────────────────────────────────────
# The curve itself lives in `utils/trainer_levels.py` — a module with no
# imports and no side effects, so `utils/profile_card.py` can share it without
# dragging a MySQL probe into a renderer. Re-exported here so every existing
# `from utils.database import MAX_LEVEL` keeps working.
XP_WIN             = 100
XP_LOSS            = 40

# `STAT_BONUS_PER_10` (+2% per 10 levels) and `STAT_BONUS_MAX` (+20%) were here
# until v1.23. Trainer level no longer touches combat at all — it pays coins,
# `COINS_PER_LEVEL x the level reached`, imported above from
# `utils/trainer_levels.py`. Both names are deliberately NOT kept as zeroed
# stubs: a constant that exists and does nothing is how a caller silently keeps
# a feature alive after it was removed.


# ── Durable JSON persistence helpers ──────────────────────────────────────────
# A direct open("w")+json.dump truncates the file first, so a crash / disk-full
# mid-write can leave a half-written (corrupt) file and wipe live player data.
# These helpers make writes atomic (write to a temp file, fsync, then os.replace
# — an atomic rename on POSIX) and make reads self-healing (a missing/empty/
# corrupt file recovers to a safe default instead of crashing every command).

def _atomic_write_json(path: str, data) -> None:
    """Write JSON atomically: temp file → fsync → atomic rename."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)   # atomic on POSIX; never leaves a partial file
    with _cache_lock:       # the on-disk file changed — drop the parsed copy
        _json_cache.pop(path, None)


# ── Parsed-JSON cache ─────────────────────────────────────────────────────────
# Every read used to re-open and re-parse the whole file. beyblades.json is
# ~660 KB (1.8 ms) and users.json ~1 MB (8 ms), and several commands call these
# inside a loop — ;list on a large inventory burned ~125 ms and a tournament
# round ~194 ms of *synchronous* parsing, which blocks the asyncio event loop
# and freezes the whole bot for every other user meanwhile.
#
# The cache is keyed on (mtime_ns, size) so an external edit to the file is
# still picked up, and _atomic_write_json drops the entry on every write.
# Callers that mutate must copy — see get_beyblade / get_user, which hand back
# a deepcopy of the single record rather than the shared structure.
_json_cache: dict[str, tuple[tuple[int, int], object]] = {}
_cache_lock = threading.Lock()


def _read_json_cached(path: str, factory=dict):
    """_read_json, but reuses the parsed object while the file is unchanged.

    The returned object is SHARED — never mutate it, copy what you need.
    """
    try:
        st  = os.stat(path)
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        return factory()
    with _cache_lock:
        hit = _json_cache.get(path)
        if hit is not None and hit[0] == sig:
            return hit[1]
    data = _read_json(path, factory)
    with _cache_lock:
        _json_cache[path] = (sig, data)
    return data


def _read_json(path: str, factory=dict):
    """Read JSON, recovering to factory() if the file is missing/empty/corrupt.

    A corrupt file is renamed to  <path>.corrupt  (so it can be inspected) rather
    than silently discarded, then the default is returned so the bot keeps running.
    """
    try:
        with open(path, "r", encoding="utf-8") as f:
            text = f.read()
    except FileNotFoundError:
        return factory()
    if not text.strip():
        return factory()
    try:
        return json.loads(text)
    except (json.JSONDecodeError, ValueError):
        try:
            os.replace(path, f"{path}.corrupt")
        except OSError:
            pass
        return factory()


# `xp_for_level`, `level_from_xp` and `xp_to_next_level` were defined here and
# are now imported from `utils/trainer_levels.py` — see the note by the level
# constants above. They are still importable from this module.


# ══════════════════════════════════════════════════════════════════════════════
#  Beyblade helpers
# ══════════════════════════════════════════════════════════════════════════════

def load_beyblades() -> dict:
    """Return the full beyblades registry as a dict keyed by name.

    THE RETURNED DICT IS SHARED — do not mutate it. Copy what you need, or use
    `get_beyblade`, which hands back a private copy of one record.

    This was a raw `open` + `json.load` on every call, bypassing the parse
    cache defined three functions above it. 274 KB re-parsed at 21 call sites —
    including inside `;buybey` purely to read one blade's rarity, which
    `get_beyblade` answers for a fiftieth of the cost. At ~2 ms a call that is
    invisible at one bey and very much not at two thousand.
    """
    from .character_registry import load_beys
    return load_beys()


def beyblade_ref(name: str) -> Optional[dict]:
    """The SHARED blade record — no copy. Read-only callers only.

    `get_beyblade` deepcopies, which costs ~0.05 ms a record: fine once, ~100 ms
    when a 2,000-item inventory panel builds its cache, synchronously, on the
    event loop. Use this where the record is only read and never stored.
    """
    from .character_registry import REGISTRY
    return REGISTRY.find_bey(name)


def get_beyblade(name: str) -> Optional[dict]:
    """
    Case-insensitive lookup for a single Beyblade by name.
    Returns a private copy of the beyblade dict, or None if not found.

    Reads through the parse cache and deepcopies only the one record
    (~0.04 ms) instead of re-parsing the whole registry (~1.8 ms) — this is
    called once per item by ;list, ;inventory and the tournament seeder.
    """
    data = beyblade_ref(name)
    return copy.deepcopy(data) if data is not None else None


# ══════════════════════════════════════════════════════════════════════════════
#  User helpers
# ══════════════════════════════════════════════════════════════════════════════

def load_users() -> dict:
    """Return the full users registry as {uid: profile}.

    Kept for leaderboards / tournament seeding that genuinely need every row.
    Prefer get_user() for single lookups — that is now a single-row SELECT.
    """
    return USER_STORE.load_all()


def load_profiles_with_fields(*fields: str) -> dict:
    """Only candidate profiles for a sparse durable worker scan."""
    fast = getattr(USER_STORE, "load_with_fields", None)
    if callable(fast):
        return fast(fields)
    return {uid: p for uid, p in USER_STORE.load_all().items()
            if isinstance(p, dict) and any(p.get(key) for key in fields)}


def load_projected_profiles(*fields: str, required_fields=None) -> dict:
    """Sparse read-only worker/market summaries, never use them for saving.

    Native backends extract only the requested fields; lightweight simulation
    stores fall back to the existing candidate scan.
    """
    required = tuple(fields if required_fields is None else required_fields)
    if not fields or not required:
        return {}
    if not set(required).issubset(fields):
        raise ValueError("Required fields must be part of the projection.")
    fast = getattr(USER_STORE, "load_projected_fields", None)
    if callable(fast):
        return fast(fields, required)
    return {uid: {key: profile[key] for key in fields
                  if key in profile and profile[key] is not None}
            for uid, profile in load_profiles_with_fields(*required).items()}


def all_user_ids() -> list[int]:
    """Every registered player's id — ids only where the backend supports it.

    Falls back to load_all() keys rather than raising if a backend hasn't
    implemented the fast path. The fast path is an optimisation; "who is
    registered" must never depend on which store happens to be active, because
    a backend-specific AttributeError here surfaces as an announcement quietly
    reaching nobody.
    """
    store = USER_STORE
    fast = getattr(store, "all_user_ids", None)
    if callable(fast):
        return fast()
    log.warning("[db] %s has no all_user_ids() — falling back to load_all()",
                type(store).__name__)
    out: list[int] = []
    for uid in store.load_all().keys():
        try:
            out.append(int(uid))
        except (TypeError, ValueError):
            continue
    return out


def save_users(data: dict) -> None:
    """Bulk-persist a registry dict. Upserts only — it never deletes rows."""
    from .bey_components import reconcile
    for uid, profile in data.items():
        reconcile(profile)
        _update_user_sync(int(uid), profile, touch=False)


def _default_profile(user_id: str) -> dict:
    return {
        "user_id":          user_id,
        "active_beyblade":  None,
        "inventory":        [],
        "wins":             0,
        "losses":           0,
        "xp":               0,
        "level":            0,   # Bug #2 fix: level_from_xp(0) == 0, not 1
        "coins":            0,
        "rank_score":       0,
        "parts":            [],
        "last_daily":       None,
        "equipped_avatar":    None,   # Avatar system (Blader)
        "equipped_bit_beast": None,   # Bit Beast system
        "win_streak":       0,
        "best_streak":      0,
        "quests":           {},
    }


def _get_user_sync(user_id: int) -> dict:
    """
    Fetch a user profile by Discord ID (int).
    Auto-creates a blank profile if the user doesn't exist yet.
    Migrates old profiles that are missing xp/level fields.
    """
    with _users_lock:
        uid = str(user_id)
        def prepare(prof):

            if not prof:
                prof = _default_profile(uid)
                from .bey_components import reconcile
                reconcile(prof)
                _migrate_avatar_profile(prof, user_id)
                return prof, prof

            changed = False
            for field, default in [
                ("xp",              0),
                ("coins",           0),
                ("rank_score",      0),
                ("parts",           []),
                ("last_daily",      None),
                ("equipped_avatar",    None),   # Avatar system migration
                ("equipped_bit_beast", None),   # Dual equipment migration
                ("win_streak",      0),
                ("best_streak",     0),
                ("quests",          {}),
            ]:
                if field not in prof:
                    prof[field] = default
                    changed = True

            # Level is DERIVED from xp — it is never an independent value.
            # Recalculating only when the key was missing left profiles whose
            # xp was written by a path that didn't call grant_xp (imports,
            # admin grants, migrations) permanently desynced: the profile card
            # computes level from xp and showed L34 while get_stat_multiplier
            # read the stored L0 and gave them no level bonus in battle.
            # Self-heal on every read so both sides always agree.
            _true_level = level_from_xp(prof.get("xp", 0))
            if prof.get("level") != _true_level:
                prof["level"] = _true_level
                changed = True

            from .bey_components import reconcile
            previous = copy.deepcopy(prof)
            _migrate_avatar_profile(prof, user_id)
            reconcile(prof)
            changed = changed or previous != prof

            return prof if changed else None, prof
        # Most profiles have already been migrated. Read a detached snapshot
        # without opening a write transaction/locking a MySQL row. Re-run the
        # migration against the live row if anything changed, never persisting
        # the speculative snapshot over concurrent writes.
        store = USER_STORE
        current = store.get_one(uid)
        if current:
            changed, result = prepare(current)
            if changed is None:
                return result
        return store.mutate_one(uid, prepare, touch=False)


async def get_user(user_id: int) -> dict:
    """Async front door for `_get_user_sync` — see that docstring for behavior.

    Runs the (possibly network-blocking, when `BACKEND == "mysql"`) read on a
    worker thread via `asyncio.to_thread` so it never stalls the event loop.
    `_users_lock` is a real `threading.Lock`, safe to hold from a worker
    thread. Already-normalized profiles use a plain SELECT; migrations are
    still rechecked and committed transactionally against the latest row.
    """
    return await asyncio.to_thread(_get_user_sync, user_id)


async def read_existing_profile(user_id: int) -> Optional[dict]:
    """Read only; does not create profiles, migrate inventory or acquire a write lock.

    For gates that need only existing raw fields, not physical components.
    Both backends deserialize a fresh JSON object.
    """
    return await asyncio.to_thread(USER_STORE.get_one, str(user_id))


SHOP_REWARDS_REVISION = "shop_rewards_revision"


def bump_shop_rewards_revision(profile: dict) -> None:
    """Invalidate detached profile snapshots after atomic shop rewards."""
    profile[SHOP_REWARDS_REVISION] = int(profile.get(SHOP_REWARDS_REVISION, 0) or 0) + 1


def _update_user_sync(user_id: int, profile: dict, touch: bool = True) -> None:
    """Write a single user's profile back to disk (single-row upsert).

    `touch=False` writes the profile WITHOUT stamping `last_seen`. That field
    is what every "active players" report counts, so it has to mean "this
    player used the bot" — not "the bot wrote to this row". Chat XP pays out on
    every message, so with the default it was marking anyone who merely talked
    as an active player, and the audit numbers counted a busy chat channel as a
    busy game.
    """
    with _users_lock:
        def save(current):
            if current:
                from .bey_favorites import SALE_REVISION
                if int(profile.get(SALE_REVISION, 0) or 0) != int(current.get(SALE_REVISION, 0) or 0):
                    raise ValueError("Stale inventory sale; reload before saving.")
                if int(profile.get(SHOP_REWARDS_REVISION, 0) or 0) != int(current.get(SHOP_REWARDS_REVISION, 0) or 0):
                    raise ValueError("Stale shop rewards; reload before saving.")
                from .corruption_progress import PERSISTENT_FIELDS, REVISION
                if int(profile.get(REVISION, 0)) != int(current.get(REVISION, 0)):
                    raise ValueError("Stale Corruption inventory; reload before saving.")
                for field in PERSISTENT_FIELDS:
                    if field in current:
                        profile[field] = copy.deepcopy(current[field])
                    else:
                        profile.pop(field, None)
            if current and 'avatar_inventory' in current:
                if profile.get('avatar_revision', 0) != current.get('avatar_revision', 0):
                    raise ValueError('Stale avatar profile; reload before saving.')
                for key in ('avatar_inventory', 'avatar_copies', 'avatar', 'avatar_rewards', 'avatar_revision'):
                    if key in current:
                        profile[key] = copy.deepcopy(current[key])
                if profile.get('equipped_avatar') not in current['avatar_inventory']:
                    profile['equipped_avatar'] = None
                if profile.get('equipped_bit_beast') not in current['avatar_inventory']:
                    profile['equipped_bit_beast'] = None
            # Favorites are independently owned by the exact-copy star action.
            # A legacy save from a previously fetched profile cannot undo it.
            from .bey_favorites import KEY as FAVORITES_KEY
            if current and FAVORITES_KEY in current:
                profile[FAVORITES_KEY] = copy.deepcopy(current[FAVORITES_KEY])
            else:
                profile.pop(FAVORITES_KEY, None)
            from .vote_rewards import preserve_vote_rewards
            preserve_vote_rewards(profile, current)
            from .fallen_empire import preserve as preserve_fallen_empire
            preserve_fallen_empire(profile, current)
            from .bey_components import reconcile
            reconcile(profile)
            return profile, None
        USER_STORE.mutate_one(str(user_id), save, touch=touch)


async def update_user(user_id: int, profile: dict, touch: bool = True) -> None:
    """Async front door for `_update_user_sync` — see `asyncio.to_thread` note
    on `get_user` above; same reasoning applies here."""
    await asyncio.to_thread(_update_user_sync, user_id, profile, touch)


def _mutate_user_sync(user_id: int, fn, touch: bool = True):
    """Read-modify-write one profile atomically. Returns whatever `fn` returns.

    `get_user()` then `update_user()` is a race: the profile can change between
    the two calls and the write silently discards the change. That is tolerable
    for a coin reward — worst case somebody is paid twice — and NOT tolerable
    for a purchase, where the two halves are "take the coins" and "grant the
    thing". A crash or a concurrent write between them is the one bug in a
    shop that cannot be reconstructed afterwards without logs.

    `fn(profile)` receives the live profile and mutates it in place. It must not
    call get_user/update_user itself — `_users_lock` is a plain Lock, so a
    nested call deadlocks. Raising from `fn` abandons the write entirely, which
    is the desired behaviour for "you cannot afford this".

    `touch=False` writes without stamping `last_seen`, for the same reason
    `update_user` has the flag: anything driven by an incoming MESSAGE rather
    than by a command must not mark the author as an active player, or every
    "who played today" number counts a busy chat channel as a busy game.
    """
    with _users_lock:
        uid = str(user_id)
        def apply(prof):
            prof = prof or _default_profile(uid)
            from .bey_components import reconcile
            reconcile(prof)
            _migrate_avatar_profile(prof, user_id)
            before_revision = int(prof.get('avatar_revision', 0))
            before = copy.deepcopy({key: prof.get(key) for key in
                ('avatar_inventory', 'avatar_copies', 'avatar', 'avatar_rewards')})
            result = fn(prof)
            after = {key: prof.get(key) for key in before}
            if before != after:
                prof['avatar_revision'] = max(before_revision, int(prof.get('avatar_revision', 0) or 0)) + 1
            reconcile(prof)
            return prof, result
        return USER_STORE.mutate_one(uid, apply, touch=touch)


async def mutate_user(user_id: int, fn, touch: bool = True):
    """Async front door for `_mutate_user_sync` — see `asyncio.to_thread` note
    on `get_user` above; same reasoning applies here. `fn` itself still runs
    synchronously on the worker thread — it must remain a plain callable that
    does not call get_user/update_user/mutate_user itself (see the sync
    docstring: `_users_lock` would deadlock on a nested acquire regardless)."""
    return await asyncio.to_thread(_mutate_user_sync, user_id, fn, touch)


def _mutate_users_sync(user_ids, fn, touch: bool = True):
    """Atomically mutate multiple profiles and persist all of them or none."""
    ids = [str(uid) for uid in dict.fromkeys(user_ids)]
    if not ids:
        raise ValueError("at least one user id is required")
    with _users_lock:
        profiles = {
            uid: USER_STORE.get_one(uid) or _default_profile(uid)
            for uid in ids
        }
        from .bey_components import reconcile
        for profile in profiles.values():
            reconcile(profile)
        result = fn(profiles)
        for profile in profiles.values():
            reconcile(profile)
        USER_STORE.put_many(profiles, touch=touch)
        return result


async def mutate_users(user_ids, fn, touch: bool = True):
    """Async front door for one atomic multi-profile transaction."""
    return await asyncio.to_thread(_mutate_users_sync, user_ids, fn, touch)


def touch_user(user_id: int) -> None:
    """Record activity without rewriting the profile blob."""
    prof = USER_STORE.get_one(str(user_id))
    if prof is not None:
        USER_STORE.put_one(str(user_id), prof)


def user_exists(user_id: int) -> bool:
    """True if this ID already has a row (does NOT create one)."""
    return USER_STORE.has(str(user_id))


def grant_xp(user_id: int, xp_amount: int,
             boostable: bool = True,
             touch: bool = True) -> tuple[int, int, bool]:
    """
    Add xp_amount XP to a user and recalculate their level.
    Returns (new_level, total_xp, leveled_up: bool).

    This is the SINGLE choke point for trainer XP — every one of the five
    grant sites goes through it — so the EXP Surge multiplier is applied here
    rather than at each caller, where one missed site is a booster that
    silently covers four fifths of the game.

    `boostable=False` opts a source out. Chat passes it: even with the
    per-message cooldown added in v1.28, a boosted chat loop would run trainer
    level as fast as bey level, and trainer level gates far more. Admin grants
    should pass it too — an explicit `;givexp 500` means 500.

    `touch=False` grants the XP without marking the player as having used the
    bot — see `update_user`. Chat XP passes it, so talking still levels you up
    and still does not make you an "active player" in the audit reports.

    LEVEL-UP COINS ARE PAID HERE, in the same locked read-modify-write as the
    XP itself. They used to be paid by `LevelUpCog`, listening for a `level_up`
    event that `cogs/economy/profile.py:award_xp` dispatches — and `award_xp`
    has no callers at all, so that event has never once fired and nobody has
    ever been paid for a level. Every real XP grant in the game comes through
    this function, which is the only place the reward cannot be missed.
    """
    with _users_lock:
        uid = str(user_id)
        profile = USER_STORE.get_one(uid) or _default_profile(uid)
        result = apply_trainer_xp(profile, xp_amount, boostable=boostable)
        USER_STORE.put_one(uid, profile, touch=touch)
    return result


def apply_trainer_xp(profile: dict, xp_amount: int, *, boostable: bool = True):
    """Apply the existing XP/coin curve to a transaction-owned profile."""
    old_level = level_from_xp(profile.get("xp", 0))
    if boostable:
        from utils.xp_boost import apply as _surge
        xp_amount = _surge(xp_amount, profile)
    new_xp = profile.get("xp", 0) + xp_amount
    new_level = level_from_xp(new_xp)
    coins = level_up_payout(old_level, new_level)
    if coins:
        profile["coins"] = int(profile.get("coins", 0)) + coins
    profile["xp"] = new_xp
    profile["level"] = new_level
    return new_level, new_xp, (new_level > old_level)


def claim_high_water(user_id: int, key: str, value: int) -> bool:
    """Claim `value` under `key` if it beats what is stored. Atomic.

    `claim_once`'s sibling for things that happen once PER LEVEL rather than
    once ever: it returns True only for the caller that pushed the mark up,
    and every later caller at the same or a lower value gets False.

    The read and the write are inside `_users_lock` together for the same
    reason `claim_once` puts them there — a check here and a set there is the
    shape that announces one level-up twice, and it is worse than it looks,
    because two bot processes sharing a store will each pass a split check.
    Holding the lock does not make a SECOND process safe (nothing in-process
    can), but it does make the store's value monotonic, so the duplicate is
    bounded at one per process rather than one per message.

    Non-numeric or missing stored values read as 0, so a profile written
    before this key existed claims correctly on its first try instead of
    raising.
    """
    with _users_lock:
        uid = str(user_id)
        profile = USER_STORE.get_one(uid) or _default_profile(uid)
        try:
            seen = int(profile.get(key) or 0)
        except (TypeError, ValueError):
            seen = 0
        try:
            want = int(value)
        except (TypeError, ValueError):
            return False
        if want <= seen:
            return False
        profile[key] = want
        USER_STORE.put_one(uid, profile)
    return True


def claim_once(user_id: int, key: str) -> bool:
    """Flip a one-time flag on a profile. True ONLY for the caller that flipped it.

    The read and the write happen inside `_users_lock` together, which is the
    whole point: two wins landing at the same moment cannot both see the flag
    unset and both pay out. A read-modify-write split across the lock — check
    here, set there — is the shape that hands out two of a once-ever reward,
    and no amount of UI guarding fixes it because the UI is not where the race
    is.

    Deliberately generic. It is the reward-claim primitive, not one reward's:
    `starter_claimed` and the quest ledger both grew their own version of this
    and both are read-modify-write outside a lock.
    """
    with _users_lock:
        uid = str(user_id)
        profile = USER_STORE.get_one(uid) or _default_profile(uid)
        if profile.get(key):
            return False
        profile[key] = True
        USER_STORE.put_one(uid, profile)
    return True


def release_claim(user_id: int, key: str) -> None:
    """Undo a claim whose reward could not be delivered.

    `claim_once` marks BEFORE the reward is handed over, because paying twice
    is the failure that matters. That leaves one hole — marked, then the grant
    raised — and this closes it. Never call it on a delivered reward.
    """
    with _users_lock:
        uid = str(user_id)
        profile = USER_STORE.get_one(uid)
        if not profile or not profile.get(key):
            return
        profile[key] = False
        USER_STORE.put_one(uid, profile)


async def has_claimed(user_id: int, key: str) -> bool:
    """Read a claim flag without touching it."""
    return bool((await get_user(user_id)).get(key))


async def get_stat_multiplier(user_id: int, blade_name: Optional[str] = None) -> float:
    """
    Combat stat multiplier from blade mastery.

    Trainer level no longer affects combat. Blade mastery still gives +0.5%
    per mastery level (up to the mastery subsystem's own cap).
    """
    bonus = 0.0
    if blade_name:
        profile = await get_user(user_id)
        try:
            from cogs.extras.mastery import MASTERY_BONUS_PER_LEVEL, level_from_xp
            entry = (profile.get("mastery") or {}).get(blade_name) or {}
            bonus += level_from_xp(entry.get("xp", 0)) * MASTERY_BONUS_PER_LEVEL
        except Exception:
            pass

    return 1.0 + bonus


def add_beyblade_to_inventory(user_id: int, beyblade_name: str) -> bool:
    return add_beyblade_instance_to_inventory(user_id, beyblade_name) is not None


def add_beyblade_instance_to_inventory(user_id: int, beyblade_name: str) -> str | None:
    """
    Append a Beyblade to a user's inventory.
    If the user has no active Beyblade, automatically equip this one.
    Always adds the Beyblade, even if the user already owns a copy (duplicates allowed).
    Returns the new physical instance ID on success, None at capacity — callers
    must report that refusal rather than assume the bey landed.
    """
    from utils.inventory import can_add
    from .bey_components import reconcile
    with _users_lock:
        uid = str(user_id)
        def grant(profile):
            profile = profile or _default_profile(uid)
            if not can_add(profile):
                return None, None
            profile.setdefault("inventory", []).append(beyblade_name)
            if profile.get("active_beyblade") is None:
                profile["active_beyblade"] = beyblade_name
            reconcile(profile)
            return profile, profile["bey_instances"][-1]["instance_id"]
        return USER_STORE.mutate_one(uid, grant)


def set_active_beyblade(user_id: int, beyblade_name: str) -> bool:
    """
    Set the user's active Beyblade.
    Returns True on success, False if the blade isn't in their inventory.
    """
    with _users_lock:
        uid     = str(user_id)
        profile = USER_STORE.get_one(uid)
        if profile is None:
            return False
        if beyblade_name not in (profile.get("inventory") or []):
            return False
        profile["active_beyblade"] = beyblade_name
        # Equipping a database blade takes the copy off. Without this the copy
        # pointer outlives the swap, so ";equip <blade>" would report success
        # while every battle still resolved to the boss copy.
        profile["active_copy"] = None
        profile["active_custom_bey"] = False
        from .bey_components import reconcile
        from .bey_deck import sync_slot1_from_legacy
        reconcile(profile)
        sync_slot1_from_legacy(profile)
        reconcile(profile)
        USER_STORE.put_one(uid, profile)
    return True


# ══════════════════════════════════════════════════════════════════════════════
#  Guild config helpers  (spawn channel, etc.)
# ══════════════════════════════════════════════════════════════════════════════

def load_config() -> dict:
    """Load guild config from config.json. Returns {} if file doesn't exist yet."""
    return _read_json(CONFIG_PATH)


def save_config(data: dict) -> None:
    _atomic_write_json(CONFIG_PATH, data)


# ── The report channel ────────────────────────────────────────────────────────
# ONE destination for every server's bug reports and suggestions, not one per
# guild. Reports are for the person who maintains the bot, and the useful ones
# arrive from servers that person is not in — a per-guild setting would file
# them where nobody is reading.
#
# Stored under a top-level "reports" key. The per-guild entries in this file
# are keyed by a stringified guild id, so a non-numeric key cannot collide
# with one.
_REPORTS_KEY = "reports"


def get_report_channel() -> Optional[int]:
    """Where `/bugs` and `/suggest` post, or None if it was never set."""
    with _config_lock:
        cfg = load_config()
    entry = cfg.get(_REPORTS_KEY)
    if not isinstance(entry, dict):
        return None
    cid = entry.get("channel_id")
    try:
        return int(cid) if cid else None
    except (TypeError, ValueError):
        return None


def set_report_channel(channel_id: Optional[int]) -> None:
    with _config_lock:
        cfg = load_config()
        entry = cfg.get(_REPORTS_KEY)
        if not isinstance(entry, dict):
            entry = {}
        if channel_id is None:
            entry.pop("channel_id", None)
        else:
            entry["channel_id"] = int(channel_id)
        cfg[_REPORTS_KEY] = entry
        save_config(cfg)


def get_spawn_channel(guild_id: int) -> Optional[int]:
    """Return the configured spawn channel ID for a guild, or None if not set."""
    with _config_lock:
        cfg = load_config()
    return cfg.get(str(guild_id), {}).get("spawn_channel_id")


def set_spawn_channel(guild_id: int, channel_id: Optional[int]) -> None:
    """Save (or clear) the spawn channel for a guild."""
    with _config_lock:
        cfg = load_config()
        key = str(guild_id)
        if key not in cfg:
            cfg[key] = {}
        if channel_id is None:
            cfg[key].pop("spawn_channel_id", None)
        else:
            cfg[key]["spawn_channel_id"] = channel_id
        save_config(cfg)


def get_announce_channel(guild_id: int) -> Optional[int]:
    """The channel announcements go to for a guild, or None if unset."""
    with _config_lock:
        cfg = load_config()
    return cfg.get(str(guild_id), {}).get("announce_channel_id")


def set_announce_channel(guild_id: int, channel_id: Optional[int]) -> None:
    """Save (or clear) the announcement channel for a guild.

    Same shape as `set_spawn_channel` above and stored in the same per-guild
    dict, so a server's settings stay in one place rather than accumulating a
    file per feature.
    """
    with _config_lock:
        cfg = load_config()
        key = str(guild_id)
        if key not in cfg:
            cfg[key] = {}
        if channel_id is None:
            cfg[key].pop("announce_channel_id", None)
        else:
            cfg[key]["announce_channel_id"] = channel_id
        save_config(cfg)


# ══════════════════════════════════════════════════════════════════════════════
#  Spawn state helpers
#  spawn_state.json schema:
#  {
#    "<guild_id>": {
#      "counter": int,
#      "target":  int,
#      "active":  [{"bey": {...}, "channel_id": int, "spawned_at": float}, ...]
#    }
#  }
# ══════════════════════════════════════════════════════════════════════════════

def _load_spawn_file() -> dict:
    return _read_json(SPAWN_PATH)


def _save_spawn_file(data: dict) -> None:
    _atomic_write_json(SPAWN_PATH, data)


def load_spawn_state(guild_id: int) -> Optional[dict]:
    """
    Returns {"counter": int, "target": int} for the guild, or None if not set.
    """
    with _spawn_lock:
        data = _load_spawn_file()
    entry = data.get(str(guild_id))
    if not entry:
        return None
    return {"counter": entry.get("counter", 0), "target": entry.get("target", 18)}


def save_spawn_state(guild_id: int, counter: int, target: int) -> None:
    """Upsert counter + target for the guild."""
    with _spawn_lock:
        data = _load_spawn_file()
        key  = str(guild_id)
        if key not in data:
            data[key] = {}
        data[key]["counter"] = counter
        data[key]["target"]  = target
        _save_spawn_file(data)


def load_active_spawns(guild_id: int) -> list:
    """
    Returns list of {"bey": {...}, "channel_id": int, "spawned_at": float}.
    Returns [] if none stored.
    """
    with _spawn_lock:
        data = _load_spawn_file()
    return data.get(str(guild_id), {}).get("active", [])


def save_active_spawn(guild_id: int, channel_id: int, bey_data: dict, spawned_at: float) -> None:
    """Upsert one active spawn for (guild_id, channel_id). Replaces any existing entry for that channel."""
    with _spawn_lock:
        data = _load_spawn_file()
        key  = str(guild_id)
        if key not in data:
            data[key] = {}
        active = data[key].get("active", [])
        # Remove any existing entry for this channel before inserting
        active = [s for s in active if s.get("channel_id") != channel_id]
        active.append({"bey": bey_data, "channel_id": channel_id, "spawned_at": spawned_at})
        data[key]["active"] = active
        _save_spawn_file(data)


def clear_active_spawn(guild_id: int, channel_id: int) -> None:
    """Remove the active spawn entry for (guild_id, channel_id)."""
    with _spawn_lock:
        data = _load_spawn_file()
        key  = str(guild_id)
        if key not in data:
            return
        data[key]["active"] = [
            s for s in data[key].get("active", [])
            if s.get("channel_id") != channel_id
        ]
        _save_spawn_file(data)



# ══════════════════════════════════════════════════════════════════════════════
#  Avatar inventory helpers
#  avatar_inventory.json schema:
#  {
#    "<user_id>": ["avatar_001", "avatar_r003", ...]
#  }
# ══════════════════════════════════════════════════════════════════════════════

def _load_avatar_file() -> dict:
    return _read_json(AVATARS_PATH)


def _save_avatar_file(data: dict) -> None:
    _atomic_write_json(AVATARS_PATH, data)


def _migrate_avatar_profile(profile, user_id):
    from cogs.avatar.avatar_collection import migrate
    legacy = ()
    if 'avatar_inventory' not in profile:
        with _avatar_lock:
            legacy = _load_avatar_file().get(str(user_id), [])
    migrate(profile, legacy)


def get_avatar_inventory(user_id: int) -> list[str]:
    with _users_lock:
        profile = USER_STORE.get_one(str(user_id)) or _default_profile(str(user_id))
        _migrate_avatar_profile(profile, user_id)
        return list(profile['avatar_inventory'])


def add_avatar_to_inventory(user_id: int, avatar_id: str) -> bool:
    """Compatibility reward entry point; never grants or sells automatically.

    The reward worker presents the decision. Internal Keep calls AC.grant.
    Return whether this is a first-time reward, as legacy callers expect.
    """
    from cogs.avatar.avatar_rewards import enqueue
    def award(p):
        first = avatar_id not in p['avatar_inventory']
        enqueue(p, avatar_id)
        return first
    return _mutate_user_sync(user_id, award)


def player_owns_avatar(user_id: int, avatar_id: str) -> bool:
    """Check if a user owns a specific avatar."""
    return avatar_id in get_avatar_inventory(user_id)


async def get_equipped_avatar(user_id: int) -> Optional[str]:
    """Return the equipped avatar (Blader) ID for a user, or None."""
    profile = await get_user(user_id)
    return profile.get("equipped_avatar")

get_equipped_blader = get_equipped_avatar


async def get_equipped_bit_beast(user_id: int) -> Optional[str]:
    """Return the equipped Bit Beast ID for a user, or None."""
    profile = await get_user(user_id)
    return profile.get("equipped_bit_beast")


def _set_equipped_avatar_sync(user_id: int, avatar_id: Optional[str]) -> None:
    def equip(profile):
        if avatar_id is not None and avatar_id not in profile.get('avatar_inventory', []):
            raise ValueError("You no longer own this avatar.")
        profile['equipped_avatar'] = avatar_id
    _mutate_user_sync(user_id, equip)


async def set_equipped_avatar(user_id: int, avatar_id: Optional[str]) -> None:
    """Set or clear the equipped avatar (Blader) for a user."""
    await asyncio.to_thread(_set_equipped_avatar_sync, user_id, avatar_id)

set_equipped_blader = set_equipped_avatar


def _set_equipped_bit_beast_sync(user_id: int, bit_beast_id: Optional[str]) -> None:
    def equip(profile):
        if bit_beast_id is not None and bit_beast_id not in profile.get('avatar_inventory', []):
            raise ValueError("You no longer own this bit beast.")
        profile['equipped_bit_beast'] = bit_beast_id
    _mutate_user_sync(user_id, equip)


async def set_equipped_bit_beast(user_id: int, bit_beast_id: Optional[str]) -> None:
    """Set or clear the equipped Bit Beast for a user."""
    await asyncio.to_thread(_set_equipped_bit_beast_sync, user_id, bit_beast_id)


def get_custom_review_channel(guild_id: int) -> Optional[int]:
    with _config_lock:
        cfg = load_config()
        central = cfg.get("custom_review", {}).get("channel_id")
        if central:
            return central
        # Existing installs with one review destination already have an
        # unambiguous central channel; no need to run ;setcustom again.
        legacy = {value.get("custom_review_channel_id") for value in cfg.values()
                  if isinstance(value, dict) and value.get("custom_review_channel_id")}
        if len(legacy) == 1:
            return next(iter(legacy))
        return cfg.get(str(guild_id), {}).get("custom_review_channel_id")


def set_custom_review_channel(guild_id: int, channel_id: int) -> None:
    with _config_lock:
        cfg = load_config()
        cfg["custom_review"] = {"guild_id": guild_id, "channel_id": channel_id}
        cfg.setdefault(str(guild_id), {})["custom_review_channel_id"] = channel_id
        save_config(cfg)
