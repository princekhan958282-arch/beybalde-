"""
cogs/story/story_permissions.py — Admin & Storywriter role/user permissions.
"""

from __future__ import annotations

from typing import Optional

from . import story_store as SS

K_ROLE_ID = "storywriter_role_id"
K_USER_IDS = "storywriter_user_ids"
K_ALLOW_WRITER_REWARDS = "storywriter_rewards_allowed"
DEFAULT_ROLE_NAME = "storywriter"


def is_admin(user) -> bool:
    from cogs.admin.actions import is_admin as _admin_check
    return bool(_admin_check(user))


def is_developer(user) -> bool:
    from cogs.admin.actions import is_developer as _dev_check
    return bool(_dev_check(user))


def is_admin_id(user_id) -> bool:
    """True when ``user_id`` belongs to a configured Bot Admin ID."""
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return False
    from cogs.admin.actions import MASTER_ID, _get_admin_ids
    return uid == MASTER_ID or uid in _get_admin_ids()


def get_storywriter_role_id() -> Optional[int]:
    val = SS.config_get(K_ROLE_ID, None)
    if val is None or val == "":
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def set_storywriter_role_id(role_id: Optional[int]) -> None:
    SS.config_put(K_ROLE_ID, int(role_id) if role_id is not None else None)


def get_storywriter_user_ids() -> list[int]:
    raw = SS.config_get(K_USER_IDS, [])
    out: list[int] = []
    for item in (raw or []):
        try:
            uid = int(item)
            if uid not in out:
                out.append(uid)
        except (TypeError, ValueError):
            continue
    return out


def add_storywriter_user(user_id: int) -> bool:
    uid = int(user_id)
    cur = get_storywriter_user_ids()
    if uid in cur:
        return False
    cur.append(uid)
    SS.config_put(K_USER_IDS, cur)
    return True


def remove_storywriter_user(user_id: int) -> bool:
    uid = int(user_id)
    cur = get_storywriter_user_ids()
    if uid not in cur:
        return False
    cur = [x for x in cur if x != uid]
    SS.config_put(K_USER_IDS, cur)
    return True


def storywriter_rewards_allowed() -> bool:
    val = SS.config_get(K_ALLOW_WRITER_REWARDS, True)
    return bool(val)


def set_storywriter_rewards_allowed(allowed: bool) -> None:
    SS.config_put(K_ALLOW_WRITER_REWARDS, bool(allowed))


def can_edit_rewards(user) -> bool:
    return (
        is_admin(user)
        or is_developer(user)
        or (is_storywriter(user) and storywriter_rewards_allowed())
    )


def excluded_reward_rarities(user) -> frozenset[str]:
    """Reward blade rarities hidden from ``user`` in Story Studio."""
    if is_admin(user):
        return frozenset()
    if is_developer(user):
        return SS.ADMIN_ONLY_REWARD_RARITIES
    return SS.RESTRICTED_REWARD_RARITIES


def can_set_reward_blade(user, blade_name: Optional[str]) -> bool:
    """True if ``user`` is allowed to assign ``blade_name`` as a chapter reward."""
    if not blade_name or is_admin(user):
        return True
    if is_developer(user):
        return not SS.is_admin_only_reward_blade(blade_name)
    return not SS.is_restricted_reward_blade(blade_name)


def is_storywriter(user) -> bool:
    """True for Bot Admins, Developers, configured Storywriter role/users, or @Storywriter."""
    if user is None:
        return False
    if is_admin(user) or is_developer(user):
        return True
    try:
        uid = int(getattr(user, "id", 0) or 0)
    except (TypeError, ValueError):
        uid = 0
    if uid and uid in get_storywriter_user_ids():
        return True

    configured_role_id = get_storywriter_role_id()
    roles = getattr(user, "roles", None) or []
    for role in roles:
        rid = getattr(role, "id", None)
        if configured_role_id is not None and rid == configured_role_id:
            return True
        if str(getattr(role, "name", "")).strip().lower() == DEFAULT_ROLE_NAME:
            return True
    return False
