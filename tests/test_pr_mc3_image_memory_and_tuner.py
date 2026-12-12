"""Tests for PR-MC3: 64-bit dHash Visual Image Memory, Zone C Injection,
ScopeEnvelope Privacy Isolation, Offline Retrieval Auto-Tuner, and CEP /ext/memory/summary.
"""

from __future__ import annotations

import base64
import io
import json
from pathlib import Path
from types import SimpleNamespace

from PIL import Image, ImageDraw
import pytest

from core.astrbot_compat import TextPart
from core.external_api import (
    ExternalApiKey,
    ExternalApiStore,
    dispatch_external_api_request,
    is_image_asset_accessible_by_key,
)
from core.image_memory import (
    DEFAULT_SUMMARY_IMAGE_CAPTION_MAX_CHARS,
    VISUAL_MEMORY_HINTS_HEADER,
    build_summary_image_caption,
    compute_dhash64,
    compute_sha256_hex,
    extract_inbound_image_entries,
    hamming_distance_hex64,
    inject_visual_memory_hints,
    recall_visual_memories,
    record_image_observation,
    sanitize_image_caption,
    unpack_embedding_f32,
)
from core.models import EntityRef, MemoryRecord, SessionContext, utc_now
from core.service import MemoryCompanionService
from core.store import MemoryStore
from scripts.tune_retrieval import run_tuner


def _make_distinct_test_image(seed_variant: int = 0) -> Image.Image:
    """Create a structured 128x128 synthetic image with clear spatial gradients."""
    img = Image.new("RGB", (128, 128), color=(30, 40, 60))
    draw = ImageDraw.Draw(img)
    if seed_variant == 0:
        # High-contrast landscape bands + bright sun + dark diagonal mountain
        draw.rectangle([0, 0, 128, 52], fill=(235, 220, 170))
        draw.ellipse([86, 8, 118, 40], fill=(255, 250, 220))
        draw.polygon([(0, 128), (58, 36), (128, 128)], fill=(25, 35, 55))
        draw.rectangle([10, 88, 70, 118], fill=(210, 90, 50))
    else:
        # Completely different checkerboard/vertical stripes
        for x in range(0, 128, 16):
            color = (240, 240, 240) if (x // 16) % 2 == 0 else (15, 15, 15)
            draw.rectangle([x, 0, x + 15, 127], fill=color)
    return img


def _encode_image(img: Image.Image, fmt: str, **kwargs) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format=fmt, **kwargs)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# 1. S12: 64-bit dHash Recompression Match, <1ms Recall, Zone C Injection, Scope Wall
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s12_dhash_recompression_recall_zone_c_only_and_scope_privacy(tmp_path: Path):
    store = MemoryStore(tmp_path / "mc_img.db")
    store.initialize()

    priv_ctx = SessionContext(
        session_id="qq:FriendMessage:u_alice",
        platform="qq",
        scope="private",
        user_id="u_alice",
        bot_id="bot_1",
        persona_id="kazusa",
    )
    group_ctx = SessionContext(
        session_id="qq:GroupMessage:g_public",
        platform="qq",
        scope="group",
        group_id="g_public",
        user_id="u_bob",
        bot_id="bot_1",
        persona_id="kazusa",
    )
    other_priv_ctx = SessionContext(
        session_id="qq:FriendMessage:u_other",
        platform="qq",
        scope="private",
        user_id="u_other",
        bot_id="bot_1",
        persona_id="kazusa",
    )

    img = _make_distinct_test_image(0)
    png_bytes = _encode_image(img, "PNG")
    # Recompress as lossy JPEG + slightly resized -> DIFFERENT SHA-256, near-identical dHash!
    jpg_bytes = _encode_image(img.resize((120, 120)), "JPEG", quality=72)
    other_png = _encode_image(_make_distinct_test_image(1), "PNG")

    sha_png = compute_sha256_hex(png_bytes)
    sha_jpg = compute_sha256_hex(jpg_bytes)
    assert sha_png != sha_jpg

    dh_png = compute_dhash64(png_bytes)
    dh_jpg = compute_dhash64(jpg_bytes)
    dh_other = compute_dhash64(other_png)
    assert dh_png and dh_jpg and dh_other
    assert hamming_distance_hex64(dh_png, dh_jpg) <= 6
    assert hamming_distance_hex64(dh_png, dh_other) > 10

    # Record PNG observation in private session with caption + embedding
    rec1 = await record_image_observation(
        store,
        image_bytes=png_bytes,
        ctx=priv_ctx,
        caption="上次旅行在京都岚山拍的日落照片",
        memory_id="mem_kyoto_01",
        embedding=[0.9, 0.2, 0.1, 0.0],
    )
    assert rec1 is not None
    assert rec1["seen_count"] == 1
    assert rec1["deduplicated"] is False

    # Recall with recompressed JPEG in the SAME private session -> dHash match, <15ms (typically <1ms)
    matches, elapsed_ms = await recall_visual_memories(
        store,
        ctx=priv_ctx,
        image_bytes_list=[jpg_bytes],
        limit=2,
        max_hamming=6,
    )
    assert len(matches) == 1
    assert matches[0].match_kind == "dhash_near"
    assert matches[0].hamming_distance is not None and matches[0].hamming_distance <= 6
    assert "京都岚山" in matches[0].caption
    assert "mem_kyoto_01" in matches[0].linked_memory_ids
    assert elapsed_ms < 25.0

    # Recording recompressed JPEG in same scope deduplicates & increments seen_count!
    rec2 = await record_image_observation(
        store,
        image_bytes=jpg_bytes,
        ctx=priv_ctx,
        memory_id="mem_kyoto_02",
    )
    assert rec2 is not None
    assert rec2["deduplicated"] is True
    assert rec2["seen_count"] == 2
    assert set(rec2["linked_memory_ids"]) == {"mem_kyoto_01", "mem_kyoto_02"}

    # Caption vector similarity recall on text-only follow-up turn
    cap_matches, _ = await recall_visual_memories(
        store,
        ctx=priv_ctx,
        query_embedding=[0.88, 0.25, 0.12, 0.0],
        min_caption_similarity=0.72,
    )
    assert len(cap_matches) == 1
    assert cap_matches[0].match_kind == "caption_vector"
    assert cap_matches[0].similarity >= 0.9

    # STRICT ScopeEnvelope PRIVACY WALL:
    # Private image MUST NEVER leak into group session or another user's private session!
    group_matches, _ = await recall_visual_memories(
        store,
        ctx=group_ctx,
        image_bytes_list=[png_bytes, jpg_bytes],
        query_embedding=[0.9, 0.2, 0.1, 0.0],
    )
    assert group_matches == []

    other_priv_matches, _ = await recall_visual_memories(
        store,
        ctx=other_priv_ctx,
        image_bytes_list=[png_bytes, jpg_bytes],
        query_embedding=[0.9, 0.2, 0.1, 0.0],
    )
    assert other_priv_matches == []

    # Zone C injection ONLY: system_prompt stays 100% byte-identical!
    original_sys = "FROZEN_SYSTEM_PROMPT_V1"
    fake_req = SimpleNamespace(system_prompt=original_sys, extra_user_content_parts=[])
    injected = inject_visual_memory_hints(fake_req, matches, max_items=2)
    assert injected is True
    assert fake_req.system_prompt == original_sys
    assert len(fake_req.extra_user_content_parts) == 1
    part_text = str(getattr(fake_req.extra_user_content_parts[0], "text", fake_req.extra_user_content_parts[0]))
    assert VISUAL_MEMORY_HINTS_HEADER in part_text
    assert "京都岚山" in part_text

    # Privacy erasure: erase_person_data deletes u_alice's image assets cleanly!
    erased = await store.erase_person_data(user_id="u_alice", bot_id="bot_1")
    assert erased.get("deleted", {}).get("memory_image_assets", 0) >= 1
    after_erase, _ = await recall_visual_memories(store, ctx=priv_ctx, image_bytes_list=[png_bytes])
    assert after_erase == []

    store.close()


# ---------------------------------------------------------------------------
# 2. Offline Retrieval Auto-Tuner (--eval-only & --tune)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_offline_retrieval_auto_tuner_eval_and_tune():
    eval_report = await run_tuner(eval_only=True, top_k=5)
    assert eval_report["mode"] == "eval_only"
    assert eval_report["dataset"] == "synthetic_builtin"
    assert eval_report["baseline_metrics"]["cases"] >= 4
    assert 0.0 <= eval_report["baseline_metrics"]["recall_at_5"] <= 1.0
    assert eval_report["baseline_metrics"]["recall_at_5"] >= 0.75
    assert eval_report["baseline_metrics"]["mrr"] >= 0.75
    assert eval_report["baseline_metrics"]["p95_ms"] >= 0.0
    assert "params" in eval_report["rollback_snapshot"]

    tune_report = await run_tuner(eval_only=False, top_k=5)
    assert tune_report["mode"] == "coordinate_tune"
    assert tune_report["trials_evaluated"] > 1
    assert tune_report["best_metrics"]["objective"] >= tune_report["baseline_metrics"]["objective"] - 1e-6
    assert tune_report["rollback_snapshot"]["params"] == tune_report["baseline_params"]


# ---------------------------------------------------------------------------
# 3. Read-Only CEP /ext/memory/summary Endpoint (ACL & ScopeEnvelope Enforcement)
# ---------------------------------------------------------------------------


class _FakeConfig:
    def __init__(self, values: dict[str, object]) -> None:
        self._values = values

    def get(self, key: str, default: object = None) -> object:
        return self._values.get(key, default)

    def bool(self, key: str, default: bool = False) -> bool:
        return bool(self._values.get(key, default))

    def int(self, key: str, default: int = 0) -> int:
        return int(self._values.get(key, default))

    def str(self, key: str, default: str = "") -> str:
        return str(self._values.get(key, default))


@pytest.mark.asyncio
async def test_cep_ext_memory_summary_auth_acl_and_scope_isolation(tmp_path: Path):
    store = MemoryStore(tmp_path / "mc_cep.db")
    store.initialize()

    await store.insert_memory(
        MemoryRecord(
            id="mem_cep_priv",
            scope="private",
            session_id="qq:FriendMessage:u_priv",
            platform="qq",
            owner_bot_id="bot_1",
            visibility="private_pair",
            sensitivity="private",
            lifecycle="summary",
            memory_type="conversation_summary",
            content="私密日记内容绝不能暴露给群聊读取密钥",
            subject=EntityRef(kind="user", id="u_priv", name="私密好友"),
            metadata={"persona_id": "kazusa"},
        )
    )
    await store.insert_memory(
        MemoryRecord(
            id="mem_cep_grp",
            scope="group",
            session_id="qq:GroupMessage:g_100",
            platform="qq",
            group_id="g_100",
            owner_bot_id="bot_1",
            visibility="group_public",
            sensitivity="internal",
            lifecycle="summary",
            memory_type="conversation_summary",
            content="群聊公开约定周末去练琴室排练",
            subject=EntityRef(kind="user", id="u_grp", name="阿哲"),
            metadata={"persona_id": "kazusa"},
        )
    )

    api_store = ExternalApiStore(store)
    _key_obj, group_only_secret = await api_store.create_key(
        name="android-group-reader",
        scopes=["read"],
        allowed_scopes=["group"],
        allowed_personas=["kazusa"],
    )
    fake_service = SimpleNamespace(
        store=store,
        config=_FakeConfig({"external_api.enabled": True, "external_api.allow_remote": False}),
    )

    # 1. Unauthenticated request -> 401
    unauth = await dispatch_external_api_request(
        fake_service,
        api_store,
        endpoint="/ext/memory/summary",
        method="GET",
        payload={"scope": "group"},
        headers={},
        remote_addr="127.0.0.1",
    )
    assert unauth.status_code == 401

    # 2. Requesting forbidden private scope with group-only key -> 403
    forbid = await dispatch_external_api_request(
        fake_service,
        api_store,
        endpoint="/ext/memory/summary",
        method="GET",
        payload={"scope": "private"},
        headers={"authorization": f"Bearer {group_only_secret}"},
        remote_addr="127.0.0.1",
    )
    assert forbid.status_code == 403

    # 3. Authorized group summary -> 200, read_only=True, ONLY group memory returned (zero private leak!)
    ok_res = await dispatch_external_api_request(
        fake_service,
        api_store,
        endpoint="/ext/memory/summary",
        method="GET",
        payload={"scope": "group", "group_id": "g_100", "persona_id": "kazusa", "owner_bot_id": "bot_1"},
        headers={"authorization": f"Bearer {group_only_secret}"},
        remote_addr="127.0.0.1",
    )
    assert ok_res.status_code == 200
    body = ok_res.body
    assert body["success"] is True
    assert body["read_only"] is True
    assert body["counts"]["accessible_memories"] == 1
    returned_ids = [m["id"] for m in body["recent_memories"]]
    assert returned_ids == ["mem_cep_grp"]
    assert "mem_cep_priv" not in returned_ids

    # 4. Single-valued ACL auto-narrowing: omitting persona_id (and scope) with a single-persona/single-scope key
    #    must auto-bind persona_id="kazusa" and scope="group" instead of failing closed with total_memories=0.
    auto_narrow_res = await dispatch_external_api_request(
        fake_service,
        api_store,
        endpoint="/ext/memory/summary",
        method="GET",
        payload={"scope": "group", "group_id": "g_100", "owner_bot_id": "bot_1"},
        headers={"authorization": f"Bearer {group_only_secret}"},
        remote_addr="127.0.0.1",
    )
    assert auto_narrow_res.status_code == 200
    assert auto_narrow_res.body["total_memories"] == 1
    assert auto_narrow_res.body["filter"]["persona_id"] == "kazusa"
    assert [m["id"] for m in auto_narrow_res.body["recent_memories"]] == ["mem_cep_grp"]

    auto_scope_res = await dispatch_external_api_request(
        fake_service,
        api_store,
        endpoint="/ext/memory/summary",
        method="GET",
        payload={"group_id": "g_100", "owner_bot_id": "bot_1"},
        headers={"authorization": f"Bearer {group_only_secret}"},
        remote_addr="127.0.0.1",
    )
    assert auto_scope_res.status_code == 200
    assert auto_scope_res.body["total_memories"] == 1
    assert auto_scope_res.body["filter"]["scope"] == "group"
    assert auto_scope_res.body["filter"]["persona_id"] == "kazusa"

    # 5. Image asset ACL isolation: counts.image_assets must enforce allowed_user_ids (both single- and multi-valued)
    #    as well as allowed_personas / allowed_scopes.
    img_u2 = _encode_image(_make_distinct_test_image(0), "PNG")
    await store.upsert_image_asset(
        content_sha256="sha_u2_g100",
        dhash64=compute_dhash64(img_u2),
        scope="group",
        owner_bot_id="bot_1",
        persona_id="kazusa",
        session_id="qq:GroupMessage:g_100",
        group_id="g_100",
        user_id="u2",
        visibility="group_public",
        caption="u2 上传的群聊图片",
    )
    img_u1 = _encode_image(_make_distinct_test_image(1), "PNG")
    await store.upsert_image_asset(
        content_sha256="sha_u1_g100",
        dhash64=compute_dhash64(img_u1),
        scope="group",
        owner_bot_id="bot_1",
        persona_id="kazusa",
        session_id="qq:GroupMessage:g_100",
        group_id="g_100",
        user_id="u1",
        visibility="group_public",
        caption="u1 上传的群聊图片",
    )
    await store.upsert_image_asset(
        content_sha256="sha_u1_other_persona",
        dhash64=compute_dhash64(img_u1),
        scope="group",
        owner_bot_id="bot_1",
        persona_id="setsuna",
        session_id="qq:GroupMessage:g_100",
        group_id="g_100",
        user_id="u1",
        visibility="group_public",
        caption="其他人设的群聊图片",
    )

    _u1_key, u1_only_secret = await api_store.create_key(
        name="u1-strict-reader",
        scopes=["read"],
        allowed_scopes=["group"],
        allowed_personas=["kazusa"],
        allowed_user_ids=["u1"],
    )
    # Only u1's kazusa image is countable; u2's image and setsuna's image must NEVER be counted.
    u1_res = await dispatch_external_api_request(
        fake_service,
        api_store,
        endpoint="/ext/memory/summary",
        method="GET",
        payload={"scope": "group", "group_id": "g_100", "owner_bot_id": "bot_1", "persona_id": "kazusa"},
        headers={"authorization": f"Bearer {u1_only_secret}"},
        remote_addr="127.0.0.1",
    )
    assert u1_res.status_code == 200
    assert u1_res.body["filter"]["user_id"] == "u1"
    assert u1_res.body["counts"]["image_assets"] == 1

    # Key restricted strictly to u9 (no images uploaded by u9) -> counts.image_assets MUST be 0 (not 2!).
    _u9_key, u9_only_secret = await api_store.create_key(
        name="u9-strict-reader",
        scopes=["read"],
        allowed_scopes=["group"],
        allowed_personas=["kazusa"],
        allowed_user_ids=["u9"],
    )
    u9_res = await dispatch_external_api_request(
        fake_service,
        api_store,
        endpoint="/ext/memory/summary",
        method="GET",
        payload={"scope": "group", "group_id": "g_100", "owner_bot_id": "bot_1", "persona_id": "kazusa"},
        headers={"authorization": f"Bearer {u9_only_secret}"},
        remote_addr="127.0.0.1",
    )
    assert u9_res.status_code == 200
    assert u9_res.body["counts"]["image_assets"] == 0

    # Multi-valued allowed_user_ids=["u1", "u3"] (user_id omitted, not single-auto-narrowed):
    # u2's image must still be filtered out, leaving only u1's image (1).
    _multi_u_key, multi_u_secret = await api_store.create_key(
        name="multi-user-reader",
        scopes=["read"],
        allowed_scopes=["group"],
        allowed_personas=["kazusa"],
        allowed_user_ids=["u1", "u3"],
    )
    multi_u_res = await dispatch_external_api_request(
        fake_service,
        api_store,
        endpoint="/ext/memory/summary",
        method="GET",
        payload={"scope": "group", "group_id": "g_100", "owner_bot_id": "bot_1"},
        headers={"authorization": f"Bearer {multi_u_secret}"},
        remote_addr="127.0.0.1",
    )
    assert multi_u_res.status_code == 200
    assert multi_u_res.body["filter"]["persona_id"] == "kazusa"
    assert multi_u_res.body["filter"]["user_id"] == ""
    assert multi_u_res.body["counts"]["image_assets"] == 1

    store.close()


def test_is_image_asset_accessible_by_key_fail_closed():
    key = ExternalApiKey(
        id="k1",
        name="scoped",
        key_prefix="mc_test",
        key_hash="sha256:test",
        scopes=("read",),
        allowed_scopes=("group",),
        allowed_personas=("kazusa",),
        allowed_user_ids=("u1",),
    )
    base_asset = {
        "scope": "group",
        "owner_bot_id": "bot_1",
        "persona_id": "kazusa",
        "session_id": "qq:GroupMessage:g_100",
        "group_id": "g_100",
        "user_id": "u1",
        "visibility": "group_public",
    }
    assert (
        is_image_asset_accessible_by_key(
            key,
            base_asset,
            req_scope="group",
            req_persona="kazusa",
            req_user="u1",
            req_group="g_100",
            req_bot="bot_1",
        )
        is True
    )
    # Wrong user / wrong persona / wrong scope / private_pair in group / internal visibility / conflicting req_* all fail closed.
    assert is_image_asset_accessible_by_key(key, {**base_asset, "user_id": "u2"}) is False
    assert is_image_asset_accessible_by_key(key, {**base_asset, "user_id": ""}) is False
    assert is_image_asset_accessible_by_key(key, {**base_asset, "persona_id": "setsuna"}) is False
    assert is_image_asset_accessible_by_key(key, {**base_asset, "scope": "private"}) is False
    assert is_image_asset_accessible_by_key(key, {**base_asset, "visibility": "private_pair"}, req_scope="group") is False
    assert is_image_asset_accessible_by_key(key, {**base_asset, "visibility": "internal"}) is False
    assert is_image_asset_accessible_by_key(key, base_asset, req_scope="private") is False
    assert is_image_asset_accessible_by_key(key, base_asset, req_user="u2") is False

    # Private scope image with empty user_id falls back to session_id target user.
    priv_key = ExternalApiKey(
        id="k2",
        name="priv-u1",
        key_prefix="mc_priv",
        key_hash="sha256:priv",
        scopes=("read",),
        allowed_scopes=("private",),
        allowed_personas=("kazusa",),
        allowed_user_ids=("u1",),
    )
    priv_asset = {
        "scope": "private",
        "owner_bot_id": "bot_1",
        "persona_id": "kazusa",
        "session_id": "qq:FriendMessage:u1",
        "group_id": "",
        "user_id": "",
        "visibility": "private_pair",
    }
    assert is_image_asset_accessible_by_key(priv_key, priv_asset, req_scope="private", req_user="u1") is True
    assert is_image_asset_accessible_by_key(priv_key, {**priv_asset, "session_id": "qq:FriendMessage:u2"}) is False


# ---------------------------------------------------------------------------
# 4. FIX-8 Live E2E: Inbound Caption/Embedding -> Summary Writeback -> Re-sent dHash Recall
# ---------------------------------------------------------------------------


class _FakeImageSeg:
    def __init__(
        self,
        *,
        file: str = "",
        data: bytes | None = None,
        caption: str = "",
        description: str = "",
        summary: str = "",
    ) -> None:
        self.file = file
        self.data = data
        self.caption = caption
        self.description = description
        self.summary = summary


class _StaticSummaryProvider:
    def __init__(self, payload: dict[str, object]) -> None:
        self.payload = payload
        self.calls = 0

    async def text_chat(self, **_kwargs):
        self.calls += 1
        return SimpleNamespace(completion_text=json.dumps(self.payload, ensure_ascii=False))


def _live_service_config(*, embedding_enabled: bool = False) -> dict[str, object]:
    return {
        "startup": {"background_grace_seconds": 0},
        "memory_summary": {
            "enabled": True,
            "min_events": 1,
            "trigger_event_count": 1,
            "max_events_per_summary": 20,
            "max_retries": 2,
            "retry_backoff_seconds": 0,
            "max_calls_per_session_hour": 60,
            "worthiness_gate_enabled": False,
        },
        "memory_capture": {
            "enabled": True,
            "capture_user_messages": True,
            "capture_bot_responses": True,
            "reliable_sources_enabled": False,
            "extract_stable_facts": False,
            "record_relationship_edges": False,
        },
        "memory_injection": {
            "enabled": True,
            "enable_injection_logs": False,
        },
        "core_memory": {"enabled": False},
        "retrieval": {
            "mode": "basic",
            "embedding_enabled": embedding_enabled,
        },
        "source_semantic": {"enabled": False},
    }


def _collect_zone_c_text(req: object) -> str:
    parts = getattr(req, "extra_user_content_parts", None) or []
    return "\n".join(str(getattr(p, "text", p)) for p in parts)


@pytest.mark.asyncio
async def test_fix8_live_inbound_image_summary_writeback_and_resent_dhash_recall(tmp_path: Path):
    plugin_root = Path(__file__).resolve().parents[1]
    service = MemoryCompanionService(
        context=None,
        config=_live_service_config(embedding_enabled=False),
        plugin_root=plugin_root,
        data_dir=tmp_path,
    )
    try:
        priv_ctx = SessionContext(
            session_id="qq:FriendMessage:u_alice",
            platform="qq",
            scope="private",
            user_id="u_alice",
            user_name="阿青",
            bot_id="bot_1",
            persona_id="kazusa",
            message_id="msg_img_01",
            message_text="快看我今天逛街拍的照片",
        )
        group_ctx = SessionContext(
            session_id="qq:GroupMessage:g_public",
            platform="qq",
            scope="group",
            group_id="g_public",
            user_id="u_bob",
            user_name="阿哲",
            bot_id="bot_1",
            persona_id="kazusa",
            message_id="msg_grp_01",
            message_text="群里也发一下这张图",
        )
        other_priv_ctx = SessionContext(
            session_id="qq:FriendMessage:u_other",
            platform="qq",
            scope="private",
            user_id="u_other",
            user_name="小周",
            bot_id="bot_1",
            persona_id="kazusa",
            message_id="msg_other_01",
            message_text="这张照片你见过吗",
        )

        img = _make_distinct_test_image(0)
        png_bytes = _encode_image(img, "PNG")
        jpg_bytes = _encode_image(img.resize((120, 120)), "JPEG", quality=72)
        assert compute_sha256_hex(png_bytes) != compute_sha256_hex(jpg_bytes)

        # Turn 1: inbound PNG via AstrBot base64:// Image component with placeholder summary="[图片]"
        b64_png = base64.b64encode(png_bytes).decode("ascii")
        event1 = SimpleNamespace(
            extra={},
            message_obj=SimpleNamespace(
                message_id="msg_img_01",
                message=[_FakeImageSeg(file=f"base64://{b64_png}", summary="[图片]")],
            ),
        )
        original_sys = "FROZEN_SYSTEM_PROMPT_LIVE_V1"
        req1 = SimpleNamespace(
            system_prompt=original_sys,
            prompt="快看我今天逛街拍的照片",
            extra_user_content_parts=[],
            image_urls=[],
            contexts=[],
        )

        await service.inject_memories(priv_ctx, req1, event=event1)
        await service.flush_hook_persistence()

        # Turn 1 must NOT self-match its own brand-new image and must keep system_prompt frozen.
        assert req1.system_prompt == original_sys
        assert VISUAL_MEMORY_HINTS_HEADER not in _collect_zone_c_text(req1)

        observed_ids = service._event_observed_image_asset_ids(event1)
        assert len(observed_ids) == 1
        asset_id = observed_ids[0]

        before_assets = await service.store.list_scoped_image_assets(
            scope="private",
            session_id=priv_ctx.session_id,
            owner_bot_id=priv_ctx.bot_id,
            persona_id=priv_ctx.persona_id,
            user_id=priv_ctx.user_id,
        )
        assert len(before_assets) == 1
        assert before_assets[0]["id"] == asset_id
        assert before_assets[0]["caption"] == ""
        assert before_assets[0]["linked_memory_ids"] == []
        assert before_assets[0]["seen_count"] == 1

        # Capture user turn (attaching image_asset_ids/image_refs onto timeline) + bot multimodal reply
        await service._capture_async(priv_ctx, event1, req1, reply_chain=None)
        bot_tl_id = await service.store.add_timeline_event(
            event_type="bot_response",
            session_id=priv_ctx.session_id,
            scope="private",
            subject_id=priv_ctx.bot_id,
            object_id=priv_ctx.user_id,
            content="哇，这是维也纳老琴行橱窗里那架古董三角钢琴吧！周末我们一起去听音乐会。",
            metadata={"sender_name": "和纱", "owner_bot_id": priv_ctx.bot_id},
            occurred_at=utc_now(),
        )
        tl_rows = await service.store.recent_timeline(
            limit=10,
            scope="private",
            session_id=priv_ctx.session_id,
            entity_id=priv_ctx.user_id,
        )
        user_tl_rows = [r for r in tl_rows if r.get("event_type") == "user_message"]
        assert user_tl_rows
        user_tl_id = str(user_tl_rows[0]["id"])
        raw_meta = user_tl_rows[0].get("metadata")
        parsed_meta = raw_meta if isinstance(raw_meta, dict) else json.loads(raw_meta or "{}")
        assert asset_id in (parsed_meta.get("image_asset_ids") or [])
        assert asset_id in (parsed_meta.get("image_refs") or [])

        # Summary writeback binds memory_id & enriches empty caption from summary!
        summary_provider = _StaticSummaryProvider(
            {
                "outcome": "memory",
                "summary": "2026-12-12 晚上阿青发来维也纳老琴行古董三角钢琴的照片，我们约好周末去听音乐会。",
                "canonical_summary": "2026-12-12 晚上阿青分享了维也纳老琴行古董三角钢琴的照片并约定周末听音乐会。",
                "summary_refs": [user_tl_id, bot_tl_id],
                "topics": ["维也纳老琴行", "音乐会"],
                "key_facts": [
                    {
                        "fact": "阿青分享了维也纳老琴行古董三角钢琴的照片",
                        "subject_ids": [priv_ctx.user_id],
                        "refs": [user_tl_id, bot_tl_id],
                        "evidence": [{"ref": bot_tl_id, "quote": "维也纳老琴行橱窗里那架古董三角钢琴"}],
                    }
                ],
                "assertions": [],
                "associations": [],
                "routine_check_notes": [],
                "self_experience": "",
                "sentiment": "positive",
                "memory_tier": "normal",
                "sensitivity": "internal",
                "importance": 0.72,
            }
        )

        async def _summary_attempts(*_args, **_kwargs):
            return [{"provider": summary_provider, "provider_id": "p_sum", "source": "primary"}]

        service._summary_provider_attempts = _summary_attempts
        summary_id = await service.maybe_summarize_session(priv_ctx, force=True)
        assert summary_id

        summary_mem = await service.store.get_memory(summary_id)
        assert summary_mem is not None
        assert asset_id in (summary_mem.metadata.get("image_refs") or [])

        after_summary_assets = await service.store.list_scoped_image_assets(
            scope="private",
            session_id=priv_ctx.session_id,
            owner_bot_id=priv_ctx.bot_id,
            persona_id=priv_ctx.persona_id,
            user_id=priv_ctx.user_id,
        )
        assert len(after_summary_assets) == 1
        assert summary_id in after_summary_assets[0]["linked_memory_ids"]
        assert "维也纳老琴行" in after_summary_assets[0]["caption"]
        assert after_summary_assets[0]["seen_count"] == 1  # summary bind must NOT inflate seen_count

        # Cross-scope bind attempt MUST fail closed (cannot hijack priv_ctx's asset_id!)
        hijack_group = await service.store.bind_image_assets_to_memory(
            memory_id="mem_evil_group",
            scope="group",
            owner_bot_id=group_ctx.bot_id,
            persona_id=group_ctx.persona_id,
            session_id=group_ctx.session_id,
            group_id=group_ctx.group_id,
            user_id=group_ctx.user_id,
            asset_ids=[asset_id],
            caption="不应该覆盖私聊图",
            overwrite_caption=True,
        )
        assert hijack_group == []

        # Turn 2: re-send lossy resized JPEG in SAME private session -> <1ms dHash + rich Zone C hint!
        event2 = SimpleNamespace(
            extra={"_memory_inbound_images": [jpg_bytes]},
            message_obj=SimpleNamespace(message_id="msg_img_02", message=[]),
        )
        req2 = SimpleNamespace(
            system_prompt=original_sys,
            prompt="再看一次这张图",
            extra_user_content_parts=[],
            image_urls=[],
            contexts=[],
        )
        priv_ctx2 = SessionContext(
            session_id=priv_ctx.session_id,
            platform=priv_ctx.platform,
            scope="private",
            user_id=priv_ctx.user_id,
            user_name=priv_ctx.user_name,
            bot_id=priv_ctx.bot_id,
            persona_id=priv_ctx.persona_id,
            message_id="msg_img_02",
            message_text="再看一次这张图",
        )

        # Measure pure recall speed (<1ms typical, <15ms CI ceiling)
        direct_matches, elapsed_ms = await recall_visual_memories(
            service.store,
            ctx=priv_ctx2,
            image_bytes_list=[jpg_bytes],
            limit=2,
        )
        assert len(direct_matches) == 1
        assert direct_matches[0].match_kind == "dhash_near"
        assert direct_matches[0].hamming_distance is not None and direct_matches[0].hamming_distance <= 6
        assert elapsed_ms < 15.0

        await service.inject_memories(priv_ctx2, req2, event=event2)
        await service.flush_hook_persistence()

        # Verify Zone C injection has rich historical caption + memory_id and 0 system_prompt drift!
        assert req2.system_prompt == original_sys
        zone_c_text = _collect_zone_c_text(req2)
        assert VISUAL_MEMORY_HINTS_HEADER in zone_c_text
        assert "维也纳老琴行" in zone_c_text
        assert f"refs={summary_id}" in zone_c_text
        assert "（无历史图片说明）" not in zone_c_text

        # Strict ScopeEnvelope isolation on live inject_memories:
        # Group and another private user sending the EXACT same image get 0 leaked hints!
        for foreign_ctx in (group_ctx, other_priv_ctx):
            foreign_req = SimpleNamespace(
                system_prompt=original_sys,
                prompt=foreign_ctx.message_text,
                extra_user_content_parts=[],
                image_urls=[],
                contexts=[],
            )
            foreign_event = SimpleNamespace(
                extra={"_memory_inbound_images": [png_bytes, jpg_bytes]},
                message_obj=SimpleNamespace(message_id=foreign_ctx.message_id, message=[]),
            )
            await service.inject_memories(foreign_ctx, foreign_req, event=foreign_event)
            await service.flush_hook_persistence()
            assert foreign_req.system_prompt == original_sys
            assert VISUAL_MEMORY_HINTS_HEADER not in _collect_zone_c_text(foreign_req)
    finally:
        service.close()


@pytest.mark.asyncio
async def test_fix8_inbound_vlm_caption_async_embedding_and_offline_fallback(tmp_path: Path):
    plugin_root = Path(__file__).resolve().parents[1]
    service = MemoryCompanionService(
        context=None,
        config=_live_service_config(embedding_enabled=True),
        plugin_root=plugin_root,
        data_dir=tmp_path,
    )
    try:
        priv_ctx = SessionContext(
            session_id="qq:FriendMessage:u_vlm",
            platform="qq",
            scope="private",
            user_id="u_vlm",
            user_name="小岚",
            bot_id="bot_1",
            persona_id="kazusa",
            message_id="msg_vlm_01",
            message_text="看我刚拍的晚霞",
        )
        img_bytes = _encode_image(_make_distinct_test_image(0), "PNG")
        img_other_bytes = _encode_image(_make_distinct_test_image(1), "PNG")

        embed_calls: list[str] = []

        class _FakeEmbeddingProvider:
            async def get_embedding(self, text: str) -> list[float]:
                embed_calls.append(text)
                return [0.9, 0.2, 0.1, 0.0]

        fake_emb_provider = _FakeEmbeddingProvider()

        async def _resolve_emb(_ctx):
            return fake_emb_provider, "fake_emb_v1"

        service._resolve_embedding_provider = _resolve_emb

        # AstrBot agent_media.py injects <image_caption>...</image_caption> into extra_user_content_parts
        vlm_part = (
            TextPart(text="<image_caption>京都岚山渡月桥旁的秋日红叶与金色晚霞</image_caption>")
            if TextPart is not None
            else SimpleNamespace(text="<image_caption>京都岚山渡月桥旁的秋日红叶与金色晚霞</image_caption>")
        )
        event1 = SimpleNamespace(
            extra={"_memory_inbound_images": [img_bytes]},
            message_obj=SimpleNamespace(message_id="msg_vlm_01", message=[]),
        )
        req1 = SimpleNamespace(
            system_prompt="FROZEN_VLM_SYS",
            prompt="看我刚拍的晚霞",
            extra_user_content_parts=[vlm_part],
            image_urls=[],
        )

        entries = extract_inbound_image_entries(event=event1, req=req1)
        assert len(entries) == 1
        assert entries[0][1] == "京都岚山渡月桥旁的秋日红叶与金色晚霞"

        await service.recall_and_inject_visual_hints(priv_ctx, req1, event=event1)
        await service.flush_hook_persistence()

        assert embed_calls == ["京都岚山渡月桥旁的秋日红叶与金色晚霞"]
        assets = await service.store.list_scoped_image_assets(
            scope="private",
            session_id=priv_ctx.session_id,
            owner_bot_id=priv_ctx.bot_id,
            persona_id=priv_ctx.persona_id,
            user_id=priv_ctx.user_id,
        )
        assert len(assets) == 1
        asset_id = assets[0]["id"]
        assert assets[0]["caption"] == "京都岚山渡月桥旁的秋日红叶与金色晚霞"
        stored_vec = unpack_embedding_f32(assets[0]["embedding_blob"])
        assert len(stored_vec) == 4

        # Summary writeback binds memory_id while PRESERVING the existing rich VLM caption!
        bound = await service._bind_summary_image_assets(
            priv_ctx,
            [{"id": "tl_1", "occurred_at": utc_now(), "metadata": {"image_asset_ids": [asset_id]}}],
            {"canonical_summary": "泛泛的对话总结不应覆盖已有精准视觉描述"},
            "mem_vlm_summary_01",
        )
        assert len(bound) == 1
        assert "mem_vlm_summary_01" in bound[0]["linked_memory_ids"]
        assert bound[0]["caption"] == "京都岚山渡月桥旁的秋日红叶与金色晚霞"

        # Text-only follow-up recalls the visual memory via caption_vector cosine similarity!
        req_text = SimpleNamespace(
            system_prompt="FROZEN_VLM_SYS",
            prompt="还记得京都岚山那张晚霞吗",
            extra_user_content_parts=[],
            image_urls=[],
        )
        matches = await service.recall_and_inject_visual_hints(
            priv_ctx,
            req_text,
            query_embedding=[0.88, 0.24, 0.11, 0.0],
        )
        assert len(matches) == 1
        assert matches[0].match_kind == "caption_vector"
        assert req_text.system_prompt == "FROZEN_VLM_SYS"
        hint_text = _collect_zone_c_text(req_text)
        assert "京都岚山渡月桥" in hint_text
        assert "refs=mem_vlm_summary_01" in hint_text

        # Offline / failing embedding provider must gracefully fall back without raising
        # First verify summary-enriched caption (when inbound caption was empty) also backfills embedding_blob!
        img_summary_embed_bytes = _encode_image(_make_distinct_test_image(0).resize((100, 100)), "PNG")
        priv_ctx_sum = SessionContext(
            session_id="qq:FriendMessage:u_vlm_sum",
            platform="qq",
            scope="private",
            user_id="u_vlm_sum",
            user_name="小岚",
            bot_id="bot_1",
            persona_id="kazusa",
            message_id="msg_vlm_sum_01",
            message_text="",
        )
        saved_no_cap = await service.observe_inbound_images(
            priv_ctx_sum,
            image_bytes_list=[img_summary_embed_bytes],
        )
        assert len(saved_no_cap) == 1
        assert saved_no_cap[0]["caption"] == ""
        assert saved_no_cap[0]["has_embedding"] is False
        await service._bind_summary_image_assets(
            priv_ctx_sum,
            [{"id": "tl_sum_emb", "occurred_at": utc_now(), "metadata": {"image_asset_ids": [saved_no_cap[0]["id"]]}}],
            {"canonical_summary": "2026-12-12 晚上在音乐厅门口拍的金色灯光海报。"},
            "mem_sum_emb_01",
        )
        await service.flush_hook_persistence()
        sum_emb_assets = await service.store.list_scoped_image_assets(
            scope="private",
            session_id=priv_ctx_sum.session_id,
            owner_bot_id=priv_ctx_sum.bot_id,
            persona_id=priv_ctx_sum.persona_id,
            user_id=priv_ctx_sum.user_id,
        )
        assert len(sum_emb_assets) == 1
        assert "音乐厅门口" in sum_emb_assets[0]["caption"]
        assert "mem_sum_emb_01" in sum_emb_assets[0]["linked_memory_ids"]
        assert len(unpack_embedding_f32(sum_emb_assets[0]["embedding_blob"])) == 4

        # Offline / failing embedding provider must gracefully fall back without raising
        class _OfflineEmbeddingProvider:
            async def get_embedding(self, _text: str) -> list[float]:
                raise RuntimeError("embedding gateway offline")

        async def _resolve_offline(_ctx):
            return _OfflineEmbeddingProvider(), "offline_emb"

        service._resolve_embedding_provider = _resolve_offline
        event_offline = SimpleNamespace(
            extra={},
            message_obj=SimpleNamespace(
                message_id="msg_vlm_02",
                message=[
                    _FakeImageSeg(
                        data=img_other_bytes,
                        description="咖啡馆靠窗位置的拿铁拉花特写",
                    )
                ],
            ),
        )
        saved_offline = await service.observe_inbound_images(priv_ctx, event=event_offline)
        await service.flush_hook_persistence()
        assert len(saved_offline) == 1
        assert saved_offline[0]["caption"] == "咖啡馆靠窗位置的拿铁拉花特写"
        assets_after = await service.store.list_scoped_image_assets(
            scope="private",
            session_id=priv_ctx.session_id,
            owner_bot_id=priv_ctx.bot_id,
            persona_id=priv_ctx.persona_id,
            user_id=priv_ctx.user_id,
        )
        coffee_row = next(a for a in assets_after if a["id"] == saved_offline[0]["id"])
        assert coffee_row["embedding_blob"] is None
    finally:
        service.close()


@pytest.mark.asyncio
async def test_fix8_image_only_time_window_binding_and_tool_loop_idempotency(tmp_path: Path):
    plugin_root = Path(__file__).resolve().parents[1]
    service = MemoryCompanionService(
        context=None,
        config=_live_service_config(embedding_enabled=False),
        plugin_root=plugin_root,
        data_dir=tmp_path,
    )
    try:
        priv_ctx = SessionContext(
            session_id="qq:FriendMessage:u_imgonly",
            platform="qq",
            scope="private",
            user_id="u_imgonly",
            user_name="小枫",
            bot_id="bot_1",
            persona_id="kazusa",
            message_id="msg_only_01",
            message_text="",
        )
        png_bytes = _encode_image(_make_distinct_test_image(0), "PNG")
        event1 = SimpleNamespace(
            extra={"_memory_inbound_images": [png_bytes]},
            message_obj=SimpleNamespace(message_id="msg_only_01", message=[]),
        )
        req1 = SimpleNamespace(
            system_prompt="FROZEN_TOOL_LOOP_SYS",
            prompt="",
            extra_user_content_parts=[],
            image_urls=[],
            contexts=[],
        )

        # First call observes image (seen_count=1); second call on SAME event (tool-loop retry)
        # must NOT self-match or double-increment seen_count!
        m1 = await service.recall_and_inject_visual_hints(priv_ctx, req1, event=event1)
        m2 = await service.recall_and_inject_visual_hints(priv_ctx, req1, event=event1)
        assert m1 == []
        assert m2 == []

        assets_before = await service.store.list_scoped_image_assets(
            scope="private",
            session_id=priv_ctx.session_id,
            owner_bot_id=priv_ctx.bot_id,
            persona_id=priv_ctx.persona_id,
            user_id=priv_ctx.user_id,
        )
        assert len(assets_before) == 1
        assert assets_before[0]["seen_count"] == 1

        # Image-only turn has no user_message row with image_asset_ids, only a bot_response row in window.
        now_iso = utc_now()
        bound = await service._bind_summary_image_assets(
            priv_ctx,
            [{"id": "tl_bot_only", "occurred_at": now_iso, "metadata": {}}],
            {"canonical_summary": "2026-12-12 晚上小枫发来雨夜便利店门口的橘猫照片。"},
            "mem_imgonly_01",
        )
        assert len(bound) == 1
        assert "mem_imgonly_01" in bound[0]["linked_memory_ids"]
        assert "橘猫" in bound[0]["caption"]
        assert bound[0]["seen_count"] == 1

        # Re-sent image in a NEW turn now recalls the bound caption + memory_id!
        event2 = SimpleNamespace(
            extra={"_memory_inbound_images": [png_bytes]},
            message_obj=SimpleNamespace(message_id="msg_only_02", message=[]),
        )
        req2 = SimpleNamespace(
            system_prompt="FROZEN_TOOL_LOOP_SYS",
            prompt="",
            extra_user_content_parts=[],
            image_urls=[],
            contexts=[],
        )
        m3 = await service.recall_and_inject_visual_hints(priv_ctx, req2, event=event2)
        assert len(m3) == 1
        assert req2.system_prompt == "FROZEN_TOOL_LOOP_SYS"
        hint = _collect_zone_c_text(req2)
        assert "橘猫" in hint
        assert "refs=mem_imgonly_01" in hint

        # Group-scope image observation + summary binding recalls inside the SAME group
        # for another member, and NEVER leaks into another group!
        grp_a_bob = SessionContext(
            session_id="qq:GroupMessage:g_alpha",
            platform="qq",
            scope="group",
            group_id="g_alpha",
            user_id="u_bob",
            user_name="阿哲",
            bot_id="bot_1",
            persona_id="kazusa",
            message_id="msg_ga_01",
            message_text="",
        )
        grp_a_carol = SessionContext(
            session_id="qq:GroupMessage:g_alpha",
            platform="qq",
            scope="group",
            group_id="g_alpha",
            user_id="u_carol",
            user_name="小夏",
            bot_id="bot_1",
            persona_id="kazusa",
            message_id="msg_ga_02",
            message_text="",
        )
        grp_b_dave = SessionContext(
            session_id="qq:GroupMessage:g_beta",
            platform="qq",
            scope="group",
            group_id="g_beta",
            user_id="u_dave",
            user_name="老周",
            bot_id="bot_1",
            persona_id="kazusa",
            message_id="msg_gb_01",
            message_text="",
        )
        grp_img = _encode_image(_make_distinct_test_image(1), "PNG")
        ev_ga = SimpleNamespace(extra={"_memory_inbound_images": [grp_img]}, message_obj=SimpleNamespace(message=[]))
        req_ga = SimpleNamespace(system_prompt="FROZEN_GRP_SYS", prompt="", extra_user_content_parts=[], image_urls=[])
        await service.recall_and_inject_visual_hints(grp_a_bob, req_ga, event=ev_ga)
        ga_ids = service._event_observed_image_asset_ids(ev_ga)
        assert len(ga_ids) == 1
        await service._bind_summary_image_assets(
            grp_a_bob,
            [{"id": "tl_ga_1", "occurred_at": utc_now(), "metadata": {"image_asset_ids": ga_ids}}],
            {"canonical_summary": "2026-12-12 群里阿哲发了排练室鼓组的照片。"},
            "mem_ga_01",
        )
        req_carol = SimpleNamespace(system_prompt="FROZEN_GRP_SYS", prompt="", extra_user_content_parts=[], image_urls=[])
        ev_carol = SimpleNamespace(extra={"_memory_inbound_images": [grp_img]}, message_obj=SimpleNamespace(message=[]))
        carol_hits = await service.recall_and_inject_visual_hints(grp_a_carol, req_carol, event=ev_carol)
        assert len(carol_hits) == 1
        assert "排练室鼓组" in _collect_zone_c_text(req_carol)
        assert "refs=mem_ga_01" in _collect_zone_c_text(req_carol)
        assert req_carol.system_prompt == "FROZEN_GRP_SYS"

        req_beta = SimpleNamespace(system_prompt="FROZEN_GRP_SYS", prompt="", extra_user_content_parts=[], image_urls=[])
        ev_beta = SimpleNamespace(extra={"_memory_inbound_images": [grp_img]}, message_obj=SimpleNamespace(message=[]))
        beta_hits = await service.recall_and_inject_visual_hints(grp_b_dave, req_beta, event=ev_beta)
        assert beta_hits == []
        assert VISUAL_MEMORY_HINTS_HEADER not in _collect_zone_c_text(req_beta)
    finally:
        service.close()


# ---------------------------------------------------------------------------
# 5. Summary Backfill Caption Hygiene (No [P0]/[P1]/[P2] Leaks or Multi-Topic Group Dumps)
# ---------------------------------------------------------------------------


def _make_extra_distinct_image(variant: int) -> bytes:
    img = Image.new("RGB", (128, 128), color=(20, 20, 20))
    draw = ImageDraw.Draw(img)
    if variant == 2:
        # Horizontal alternating bars
        for y in range(0, 128, 16):
            color = (245, 210, 80) if (y // 16) % 2 == 0 else (30, 50, 120)
            draw.rectangle([0, y, 127, y + 15], fill=color)
    elif variant == 3:
        # Concentric bright frames
        for inset in range(0, 56, 12):
            color = (230, 80, 110) if (inset // 12) % 2 == 0 else (25, 45, 45)
            draw.rectangle([inset, inset, 127 - inset, 127 - inset], fill=color)
    else:
        # Diagonal split with bright corner square
        draw.polygon([(0, 0), (128, 0), (0, 128)], fill=(240, 240, 240))
        draw.rectangle([72, 72, 120, 120], fill=(220, 160, 40))
    return _encode_image(img, "PNG")


def test_summary_image_caption_strips_priority_tags_and_enforces_200_char_cap():
    raw = (
        "[P0] 2026-12-12 傍晚，群聊中[P1]（林小雨）与[BOT]讨论排练曲目安排，"
        "[P2]（周小风）补充了周末场地时间，还顺手贴了[图片][CQ:image,file=abc.png]参考图。"
    )
    cleaned = sanitize_image_caption(raw)
    assert "[P0]" not in cleaned
    assert "[P1]" not in cleaned
    assert "[P2]" not in cleaned
    assert "[BOT]" not in cleaned
    assert "[CQ:" not in cleaned
    assert "[图片]" not in cleaned
    assert "林小雨" in cleaned
    assert "周小风" in cleaned
    assert len(cleaned) <= DEFAULT_SUMMARY_IMAGE_CAPTION_MAX_CHARS

    # Long single clause strictly capped at <= 200 chars
    long_clause = "2026-12-12 晚上在音乐厅门口拍的复古海报，" + ("细节非常丰富且灯光温暖明亮，" * 25)
    built = build_summary_image_caption({"canonical_summary": long_clause}, scope="private")
    assert built
    assert len(built) <= 200

    # Multi-topic group summary with no matched sender/turn returns "" instead of dumping unrelated topics
    multi_topic_group = (
        "2026-12-12 傍晚，群聊中[P1]（林小雨）与Bot讨论舞台走位和排练细节。"
        "2026-12-12 晚上，[P2]（周小风）测试图片生成功能并分享了结果截图。"
    )
    assert build_summary_image_caption({"canonical_summary": multi_topic_group}, scope="group") == ""

    # When sender matches a specific clause, ONLY that matched clause is returned (stripped of [P#])
    matched = build_summary_image_caption(
        {"canonical_summary": multi_topic_group},
        scope="group",
        sender_name="周小风",
    )
    assert "周小风" in matched
    assert "林小雨" not in matched
    assert "舞台走位" not in matched
    assert "[P1]" not in matched and "[P2]" not in matched
    assert len(matched) <= 200


@pytest.mark.asyncio
async def test_group_summary_backfill_avoids_multi_topic_pollution_and_preserves_existing_captions(
    tmp_path: Path,
):
    plugin_root = Path(__file__).resolve().parents[1]
    service = MemoryCompanionService(
        context=None,
        config=_live_service_config(embedding_enabled=False),
        plugin_root=plugin_root,
        data_dir=tmp_path,
    )
    try:
        base_group = {
            "session_id": "qq:GroupMessage:g_hygiene",
            "platform": "qq",
            "scope": "group",
            "group_id": "g_hygiene",
            "bot_id": "bot_1",
            "persona_id": "kazusa",
        }
        ctx_turn_cap = SessionContext(user_id="u_alpha", user_name="阿宁", **base_group)
        ctx_clause_match = SessionContext(user_id="u_beta", user_name="周小风", **base_group)
        ctx_unmatched = SessionContext(user_id="u_gamma", user_name="小蓝", **base_group)
        ctx_vlm = SessionContext(user_id="u_delta", user_name="阿岚", **base_group)

        img_turn = _encode_image(_make_distinct_test_image(0), "PNG")
        img_clause = _encode_image(_make_distinct_test_image(1), "PNG")
        img_unmatched = _make_extra_distinct_image(2)
        img_vlm = _make_extra_distinct_image(3)

        rec_turn = await service.observe_inbound_images(ctx_turn_cap, image_bytes_list=[img_turn])
        rec_clause = await service.observe_inbound_images(ctx_clause_match, image_bytes_list=[img_clause])
        rec_unmatched = await service.observe_inbound_images(ctx_unmatched, image_bytes_list=[img_unmatched])
        rec_vlm = await service.observe_inbound_images(
            ctx_vlm,
            image_bytes_list=[img_vlm],
            caption="夕阳下的海边灯塔与白色帆船",
        )
        aid_turn = rec_turn[0]["id"]
        aid_clause = rec_clause[0]["id"]
        aid_unmatched = rec_unmatched[0]["id"]
        aid_vlm = rec_vlm[0]["id"]

        now_iso = utc_now()
        rows = [
            {
                "id": "tl_unrelated",
                "event_type": "user_message",
                "subject_id": "u_other",
                "content": "刚才讨论一下周末排练曲目吧",
                "occurred_at": now_iso,
                "metadata": {"sender_name": "林小雨"},
            },
            {
                "id": "tl_img_turn",
                "event_type": "user_message",
                "subject_id": "u_alpha",
                "content": "[图片] 今天在咖啡店拍的焦糖布丁",
                "occurred_at": now_iso,
                "metadata": {"sender_name": "阿宁", "image_asset_ids": [aid_turn]},
            },
            {
                "id": "tl_img_clause",
                "event_type": "user_message",
                "subject_id": "u_beta",
                "content": "[图片]",
                "occurred_at": now_iso,
                "metadata": {"sender_name": "周小风", "image_asset_ids": [aid_clause]},
            },
            {
                "id": "tl_img_unmatched",
                "event_type": "user_message",
                "subject_id": "u_gamma",
                "content": "[图片]",
                "occurred_at": now_iso,
                "metadata": {"sender_name": "小蓝", "image_asset_ids": [aid_unmatched]},
            },
            {
                "id": "tl_img_vlm",
                "event_type": "user_message",
                "subject_id": "u_delta",
                "content": "这张海边照片真好看",
                "occurred_at": now_iso,
                "metadata": {"sender_name": "阿岚", "image_asset_ids": [aid_vlm]},
            },
        ]
        payload = {
            "canonical_summary": (
                "2026-12-12 傍晚，群聊中[P1]（林小雨）与Bot讨论周末排练曲目安排，气氛很热烈。"
                "2026-12-12 晚上，[P2]（周小风）测试图片生成功能两次失败，Bot输出了报错信息。"
            ),
            "key_facts": [
                {
                    "fact": "[P1]（林小雨）与Bot讨论了周末排练曲目安排",
                    "refs": ["tl_unrelated"],
                }
            ],
        }

        bound = await service._bind_summary_image_assets(
            ctx_clause_match,
            rows,
            payload,
            "mem_group_multi_01",
        )
        by_id = {item["id"]: item for item in bound}
        assert set(by_id.keys()) == {aid_turn, aid_clause, aid_unmatched, aid_vlm}
        for item in by_id.values():
            assert "mem_group_multi_01" in item["linked_memory_ids"]
            assert "[P0]" not in item["caption"]
            assert "[P1]" not in item["caption"]
            assert "[P2]" not in item["caption"]
            assert len(item["caption"]) <= 200

        # 1. Turn with explicit message text keeps its specific turn caption (no group dump!)
        assert by_id[aid_turn]["caption"] == "今天在咖啡店拍的焦糖布丁"

        # 2. Pure-image turn matched by sender gets ONLY its single short clause (no unrelated topic!)
        assert "周小风" in by_id[aid_clause]["caption"]
        assert "林小雨" not in by_id[aid_clause]["caption"]
        assert "排练曲目" not in by_id[aid_clause]["caption"]

        # 3. Unmatched pure-image turn in multi-topic group batch stays empty (summary only in linked_memory_ids!)
        assert by_id[aid_unmatched]["caption"] == ""

        # 4. Existing rich per-image VLM caption is preserved untouched!
        assert by_id[aid_vlm]["caption"] == "夕阳下的海边灯塔与白色帆船"
    finally:
        service.close()


@pytest.mark.asyncio
async def test_summary_backfill_prefers_matched_key_fact_stripped_of_tags(tmp_path: Path):
    plugin_root = Path(__file__).resolve().parents[1]
    service = MemoryCompanionService(
        context=None,
        config=_live_service_config(embedding_enabled=False),
        plugin_root=plugin_root,
        data_dir=tmp_path,
    )
    try:
        grp_ctx = SessionContext(
            session_id="qq:GroupMessage:g_fact",
            platform="qq",
            scope="group",
            group_id="g_fact",
            user_id="u_fact",
            user_name="阿墨",
            bot_id="bot_1",
            persona_id="kazusa",
        )
        img_bytes = _make_extra_distinct_image(4)
        saved = await service.observe_inbound_images(grp_ctx, image_bytes_list=[img_bytes])
        aid = saved[0]["id"]
        now_iso = utc_now()
        rows = [
            {
                "id": "tl_fact_1",
                "event_type": "user_message",
                "subject_id": "u_fact",
                "content": "看看这个",
                "occurred_at": now_iso,
                "metadata": {"sender_name": "阿墨", "image_asset_ids": [aid]},
            }
        ]
        payload = {
            "canonical_summary": (
                "2026-12-12 下午，群聊中[P1]（小晴）聊了考试安排。"
                "2026-12-12 晚上，[P2]（阿墨）展示了手绘吉他谱照片。"
            ),
            "key_facts": [
                {
                    "fact": "[P2]（阿墨）分享了手绘吉他谱照片",
                    "refs": ["tl_fact_1"],
                }
            ],
        }
        bound = await service._bind_summary_image_assets(grp_ctx, rows, payload, "mem_fact_01")
        assert len(bound) == 1
        assert bound[0]["caption"] == "阿墨分享了手绘吉他谱照片"
        assert "[P2]" not in bound[0]["caption"]
        assert "mem_fact_01" in bound[0]["linked_memory_ids"]
    finally:
        service.close()
