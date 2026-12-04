"""Panel identity helpers shared by the services that need a user's RemnaWave ids.

A single user can own multiple subscriptions, each pointing to a different
RemnaWave panel user (different ``remnawave_id``). Anything that asks the panel
about "the user" must therefore union the legacy single-tariff
``user.remnawave_id`` with every subscription's id instead of taking the first
non-null one.
"""

from __future__ import annotations

from app.database.models import User


def collect_panel_user_ids(user: User) -> list[int]:
    """Return every distinct RemnaWave panel user id the user is attached to.

    Includes the legacy single-tariff `user.remnawave_id` AND each
    multi-tariff subscription's `remnawave_id`. De-duped while preserving
    insertion order so the most-likely-active id is queried first.
    """
    seen: dict[int, None] = {}  # ordered set
    panel_user_id = getattr(user, 'remnawave_id', None)
    if panel_user_id:
        seen[panel_user_id] = None
    for sub in getattr(user, 'subscriptions', None) or []:
        sub_panel_user_id = getattr(sub, 'remnawave_id', None)
        if sub_panel_user_id:
            seen.setdefault(sub_panel_user_id, None)
    return list(seen.keys())
