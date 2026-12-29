"""Dual-pool reservation slots for trusted-group cross-private recall.

STRICT GUARDRAIL: Active ONLY when ``scope == "group"`` AND trusted-group
``private -> group`` ACL is explicitly enabled AND ``top_k >= 4``.
Guaranteed ZERO behavior change for pure private chats or normal non-trusted
groups.
"""

from __future__ import annotations

from typing import Any, Sequence


def _result_pool(item: Any) -> str:
    memory = getattr(item, "memory", item)
    scope = str(getattr(memory, "scope", "") or "").strip().lower()
    visibility = str(getattr(memory, "visibility", "") or "").strip().lower()
    # Never classify internal `bot_self` memories as user private-chat pool candidates.
    if visibility == "bot_self":
        return "other"
    if visibility == "private_pair" or scope == "private":
        return "private"
    return "group"


def apply_dual_pool_reservation(
    ranked_candidates: Sequence[Any],
    *,
    top_k: int,
    current_scope: str,
    trusted_private_to_group_enabled: bool,
    min_group_slots: int = 1,
    min_private_slots: int = 1,
) -> list[Any]:
    """Reserve balanced group + authorized-private slots strictly in trusted groups.

    When disabled (private chat, untrusted group, or ``top_k < 4``), returns
    ``list(ranked_candidates[:top_k])`` with zero reordering.
    """
    k = max(0, int(top_k or 0))
    items = list(ranked_candidates or ())
    if k <= 0 or not items:
        return []
    if (
        str(current_scope or "").strip().lower() != "group"
        or not bool(trusted_private_to_group_enabled)
        or k < 4
        or len(items) <= k
    ):
        return items[:k]

    req_group = max(0, min(k // 2, int(min_group_slots or 0)))
    req_priv = max(0, min(k // 2, int(min_private_slots or 0)))
    if req_group <= 0 and req_priv <= 0:
        return items[:k]

    group_pool = [it for it in items if _result_pool(it) == "group"]
    private_pool = [it for it in items if _result_pool(it) == "private"]

    # If either pool has no qualified candidates, keep original top-k untouched.
    if not group_pool or not private_pool:
        return items[:k]

    top_slice = items[:k]
    top_group_count = sum(1 for it in top_slice if _result_pool(it) == "group")
    top_priv_count = sum(1 for it in top_slice if _result_pool(it) == "private")
    if top_group_count >= req_group and top_priv_count >= req_priv:
        return top_slice

    selected: list[Any] = []
    selected_ids: set[int] = set()

    def _add(obj: Any) -> None:
        oid = id(obj)
        if oid not in selected_ids:
            selected_ids.add(oid)
            selected.append(obj)

    for it in group_pool[:req_group]:
        _add(it)
    for it in private_pool[:req_priv]:
        _add(it)
    for it in items:
        if len(selected) >= k:
            break
        _add(it)

    # Restore original relative ranking order among the chosen top-k items.
    order_index = {id(it): idx for idx, it in enumerate(items)}
    selected.sort(key=lambda it: order_index.get(id(it), 0))
    return selected[:k]
