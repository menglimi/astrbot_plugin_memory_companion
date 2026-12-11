from __future__ import annotations

import time
from pathlib import Path
import tempfile
from types import SimpleNamespace

import pytest

from core.companion_linkage import (
    CompanionMemoryLinkage,
    LINKED_MEMORY_SCOPE_SCHEMA,
    PROVIDER_ID,
    REGISTRY_ATTRIBUTE,
    get_cached_linked_scope_lease,
    pull_foreground_linked_memories,
)
from core.models import EntityRef, MemoryRecord, SessionContext, utc_now
from core.service import MemoryCompanionService


ROOT = Path(__file__).resolve().parents[1]


def _make_private_memory(
    memory_id: str,
    content: str,
    *,
    session_id: str,
    user_id: str,
    bot_id: str,
    persona_id: str,
    memory_type: str = "fact",
    occurred_at: str = "",
) -> MemoryRecord:
    ts = occurred_at or utc_now()
    return MemoryRecord(
        id=memory_id,
        memory_type=memory_type,
        scope="private",
        session_id=session_id,
        subject=EntityRef(kind="user", id=user_id, name="Alice"),
        object=EntityRef(kind="bot", id=bot_id, name="Bot"),
        content=content,
        importance=0.8,
        confidence=0.85,
        occurred_at=ts,
        created_at=ts,
        updated_at=ts,
        visibility="private_pair",
        review_status="auto",
        lifecycle="stable_memory",
        owner_bot_id=bot_id,
        metadata={
            "persona_id": persona_id,
            "owner_bot_id": bot_id,
            "user_id": user_id,
            **({"core_enabled": True} if memory_type == "core_memory" else {}),
        },
    )


def _linked_scope_payload(
    *,
    session_a: str,
    session_b: str,
    user_a: str,
    user_b: str,
    bot_a: str,
    bot_b: str,
    persona_id: str,
    reader_user_id: str,
    since_a: str | None = None,
    lease_id: str = "lease_001",
    expires_at: float | None = None,
    acl_revision: str = "rev_1",
) -> dict:
    return {
        "schema": LINKED_MEMORY_SCOPE_SCHEMA,
        "group_id": "grp_link_1",
        "revision": 1,
        "acl_revision": acl_revision,
        "persona_id": persona_id,
        "reader_user_id": reader_user_id,
        "lease_id": lease_id,
        "expires_at": (time.time() + 30.0) if expires_at is None else expires_at,
        "members": [
            {
                "session_id": session_a,
                "platform": "qq",
                "native_account_id": user_a,
                "bot_id": bot_a,
                "account_id": bot_a,
                "since": since_a,
                "memory_identity": {"owner_bot_id": bot_a},
            },
            {
                "session_id": session_b,
                "platform": "qq",
                "native_account_id": user_b,
                "bot_id": bot_b,
                "account_id": bot_b,
                "since": None,
                "memory_identity": {"owner_bot_id": bot_b},
            },
        ],
    }


class _FakeLinkedScopeHost:
    def __init__(self, scope: dict | None):
        self.scope = scope
        self.acquire_calls: list[tuple[str, str]] = []
        self.validate_calls: list[str] = []
        self.revoke_on_validate = False
        self.revoke_after_validate_calls: int | None = None
        self.mutate_acl_on_validate = False

    def register(self, provider_id, **kwargs):
        self.registered_kwargs = kwargs
        return "reg_1"

    def unregister(self, reg_id):
        pass

    def acquire_linked_memory_scope(self, session_id: str, *, purpose: str = "recall"):
        self.acquire_calls.append((session_id, purpose))
        return dict(self.scope) if isinstance(self.scope, dict) else None

    def validate_linked_memory_scope(self, lease_id: str):
        self.validate_calls.append(lease_id)
        if self.revoke_on_validate:
            return None
        if (
            self.revoke_after_validate_calls is not None
            and len(self.validate_calls) > self.revoke_after_validate_calls
        ):
            return None
        if not isinstance(self.scope, dict):
            return None
        copy_scope = dict(self.scope)
        if self.mutate_acl_on_validate:
            copy_scope["acl_revision"] = "rev_changed"
        return copy_scope


@pytest.mark.asyncio
async def test_foreground_inject_memories_pulls_sibling_account_memories_when_handles_model_memory_true():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        session_a = "qq:FriendMessage:u_a"
        session_b = "qq:FriendMessage:u_b"
        scope_doc = _linked_scope_payload(
            session_a=session_a,
            session_b=session_b,
            user_a="u_a",
            user_b="u_b",
            bot_a="bot_a",
            bot_b="bot_b",
            persona_id="persona_shared",
            reader_user_id="u_b",
        )
        host = _FakeLinkedScopeHost(scope_doc)
        context = SimpleNamespace(**{REGISTRY_ATTRIBUTE: host})
        service = MemoryCompanionService(
            context=context,
            config={
                "private_companion_bridge": {
                    "enabled": True,
                    "dedupe_prompt_context": True,
                    "prefer_memory_companion_memory": True,
                },
                "memory_injection": {"enabled": True},
                "recall_gate": {"enabled": False},
            },
            plugin_root=ROOT,
            data_dir=Path(tmp),
        )
        try:
            assert await service.initialize_database()
            plugin = SimpleNamespace(context=context, service=service)
            linkage = CompanionMemoryLinkage(plugin)
            assert linkage.register() is True
            assert host.registered_kwargs["handles_model_memory"] is True

            # Insert stable + core memory strictly on Account A
            await service.store.insert_memory(
                _make_private_memory(
                    "mem_a_coffee",
                    "Alice 非常喜欢喝无糖冰美式和抹茶拿铁",
                    session_id=session_a,
                    user_id="u_a",
                    bot_id="bot_a",
                    persona_id="persona_shared",
                    memory_type="fact",
                )
            )
            await service.store.insert_memory(
                _make_private_memory(
                    "mem_a_core",
                    "Alice 对花生严重过敏",
                    session_id=session_a,
                    user_id="u_a",
                    bot_id="bot_a",
                    persona_id="persona_shared",
                    memory_type="core_memory",
                )
            )

            # Foreground on_llm_request on Account B!
            ctx_b = SessionContext(
                session_id=session_b,
                scope="private",
                platform="qq",
                user_id="u_b",
                user_name="Alice",
                bot_id="bot_b",
                persona_id="persona_shared",
                message_text="你还记得我平时喜欢喝什么咖啡以及对什么过敏吗？",
            )
            req = SimpleNamespace(system_prompt="BASE_SYS", prompt=ctx_b.message_text, contexts=[], extra_user_content_parts=[])
            event = SimpleNamespace()
            await service.inject_memories(ctx_b, req, event=event)

            rendered = str(req.prompt) + "".join(str(getattr(p, "text", p)) for p in req.extra_user_content_parts)
            assert "无糖冰美式" in rendered
            assert "花生严重过敏" in rendered
            # Layer-1/2 system_prompt must NOT cache sibling memories (instant revocation + KV stability)
            assert "花生严重过敏" not in req.system_prompt
            assert host.acquire_calls == [(session_b, "recall")]
            assert len(host.validate_calls) >= 2
            assert set(host.validate_calls) == {"lease_001"}

            # 0ms instant revocation: disable sharing -> next turn immediately stops recalling Account A!
            host.scope = None
            req2 = SimpleNamespace(system_prompt="BASE_SYS", prompt=ctx_b.message_text, contexts=[], extra_user_content_parts=[])
            await service.inject_memories(ctx_b, req2, event=SimpleNamespace())
            rendered2 = str(req2.prompt) + "".join(str(getattr(p, "text", p)) for p in req2.extra_user_content_parts)
            assert "无糖冰美式" not in rendered2
            assert "花生严重过敏" not in rendered2

            # Publish-time revocation: pull succeeds (1st validate passes), then lease is revoked
            # right before _publish_reply_memory_context validates refs -> fail-closed zero leakage!
            host.scope = scope_doc
            host.validate_calls.clear()
            host.revoke_after_validate_calls = 1
            req3 = SimpleNamespace(system_prompt="BASE_SYS", prompt=ctx_b.message_text, contexts=[], extra_user_content_parts=[])
            await service.inject_memories(ctx_b, req3, event=SimpleNamespace())
            rendered3 = str(req3.prompt) + "".join(str(getattr(p, "text", p)) for p in req3.extra_user_content_parts)
            assert "无糖冰美式" not in rendered3
            assert "花生严重过敏" not in rendered3
            assert len(host.validate_calls) >= 2
        finally:
            await service.aclose()


@pytest.mark.asyncio
async def test_foreground_linked_scope_discovery_via_extension_api_revocation_expiry_and_boundaries():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        session_a = "qq:FriendMessage:u_a"
        session_b = "qq:FriendMessage:u_b"
        scope_doc = _linked_scope_payload(
            session_a=session_a,
            session_b=session_b,
            user_a="u_a",
            user_b="u_b",
            bot_a="bot_a",
            bot_b="bot_b",
            persona_id="persona_shared",
            reader_user_id="u_b",
            since_a="2026-12-05T00:00:00+00:00",
        )
        ext_host = _FakeLinkedScopeHost(scope_doc)
        # Discover via star.star_cls.extension_api (no registry attribute set!)
        fake_star = SimpleNamespace(star_cls=SimpleNamespace(extension_api=ext_host))
        context = SimpleNamespace(get_all_stars=lambda: [fake_star])
        service = MemoryCompanionService(
            context=context,
            config={"private_companion_bridge": {"enabled": True}, "memory_injection": {"enabled": True}},
            plugin_root=ROOT,
            data_dir=Path(tmp),
        )
        try:
            assert await service.initialize_database()
            # Before `since_a` -> must NOT be recalled
            await service.store.insert_memory(
                _make_private_memory(
                    "mem_old",
                    "很久以前的老记忆不应跨时间线边界召回",
                    session_id=session_a,
                    user_id="u_a",
                    bot_id="bot_a",
                    persona_id="persona_shared",
                    occurred_at="2026-12-01T10:00:00+00:00",
                )
            )
            # After `since_a` -> MUST be recalled
            await service.store.insert_memory(
                _make_private_memory(
                    "mem_new",
                    "十二月之后在账号A约好一起去京都看红叶",
                    session_id=session_a,
                    user_id="u_a",
                    bot_id="bot_a",
                    persona_id="persona_shared",
                    occurred_at="2026-12-08T10:00:00+00:00",
                )
            )
            ctx_b = SessionContext(
                session_id=session_b,
                scope="private",
                platform="qq",
                user_id="u_b",
                bot_id="bot_b",
                persona_id="persona_shared",
                message_text="京都红叶",
            )

            # 1) Normal pull via extension_api honors `since` cutoff
            results, meta = await pull_foreground_linked_memories(service, ctx_b, query="京都红叶", limit=4)
            ids = [r.memory.id for r in results]
            assert ids == ["mem_new"]
            assert meta["state"] == "active"

            # 2) Mid-query revocation discards all results!
            ext_host.revoke_on_validate = True
            revoked_results, revoked_meta = await pull_foreground_linked_memories(service, ctx_b, query="京都红叶", limit=4)
            assert revoked_results == []
            assert revoked_meta["state"] == "revoked_or_changed"

            # 3) Mid-query acl_revision change discards all results!
            ext_host.revoke_on_validate = False
            ext_host.mutate_acl_on_validate = True
            mutated_results, mutated_meta = await pull_foreground_linked_memories(service, ctx_b, query="京都红叶", limit=4)
            assert mutated_results == []
            assert mutated_meta["state"] == "revoked_or_changed"

            # 4) Expired lease is rejected immediately without DB read!
            ext_host.mutate_acl_on_validate = False
            ext_host.scope = {**scope_doc, "expires_at": time.time() - 5.0}
            expired_results, _ = await pull_foreground_linked_memories(service, ctx_b, query="京都红叶", limit=4)
            assert expired_results == []

            # 5) Group chat NEVER pulls linked private memories!
            ext_host.scope = scope_doc
            group_ctx = SessionContext(
                session_id="qq:GroupMessage:g1",
                scope="group",
                platform="qq",
                group_id="g1",
                user_id="u_b",
                bot_id="bot_b",
                persona_id="persona_shared",
                message_text="京都红叶",
            )
            group_results, group_meta = await pull_foreground_linked_memories(service, group_ctx, query="京都红叶", limit=4)
            assert group_results == [] and group_meta == {}
        finally:
            await service.aclose()


class _StrictCallerBoundHost:
    """Host requiring exact registered (caller_provider_id, registration_id) on acquire & validate."""

    def __init__(self, scope: dict | None):
        self.scope = scope
        self.registered: dict[str, tuple[str, bool]] = {}
        self.acquire_calls: list[tuple[str, str, str, str]] = []
        self.validate_calls: list[tuple[str, str, str]] = []
        self.acquire_denial: dict | None = None
        self.validate_denial: dict | None = None
        self.mutate_persona_on_validate: str = ""

    def register(self, provider_id, **kwargs):
        reg_id = f"reg-secret-{provider_id}"
        self.registered[provider_id] = (reg_id, bool(kwargs.get("linked_memory_read", False)))
        self.registered_kwargs = kwargs
        return reg_id

    def unregister(self, reg_id):
        for pid, (stored_reg, _perm) in list(self.registered.items()):
            if stored_reg == reg_id:
                del self.registered[pid]

    def _authorized(self, caller_provider_id: str, registration_id: str) -> str:
        entry = self.registered.get(caller_provider_id)
        if entry is None:
            return "unregistered_provider"
        stored_reg, has_perm = entry
        if not registration_id or stored_reg != registration_id:
            return "caller_credential_mismatch"
        if not has_perm:
            return "provider_permission_denied"
        return ""

    def acquire_linked_memory_scope(
        self,
        session_id: str,
        *,
        purpose: str = "recall",
        caller_provider_id: str = "",
        registration_id: str = "",
    ):
        self.acquire_calls.append((session_id, purpose, caller_provider_id, registration_id))
        denial = self._authorized(caller_provider_id, registration_id)
        if denial:
            return {"ok": False, "reason": denial}
        if self.acquire_denial is not None:
            return dict(self.acquire_denial)
        return dict(self.scope) if isinstance(self.scope, dict) else None

    def validate_linked_memory_scope(
        self,
        lease_id: str,
        *,
        caller_provider_id: str = "",
        registration_id: str = "",
    ):
        self.validate_calls.append((lease_id, caller_provider_id, registration_id))
        denial = self._authorized(caller_provider_id, registration_id)
        if denial:
            return {"ok": False, "reason": denial}
        if self.validate_denial is not None:
            return dict(self.validate_denial)
        if not isinstance(self.scope, dict):
            return None
        copy_scope = dict(self.scope)
        if self.mutate_persona_on_validate:
            copy_scope["persona_id"] = self.mutate_persona_on_validate
        return copy_scope


@pytest.mark.asyncio
async def test_caller_provider_id_and_registration_id_passed_and_fail_closed_clears_cached_lease():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        session_a = "qq:FriendMessage:u_a"
        session_b = "qq:FriendMessage:u_b"
        scope_doc = _linked_scope_payload(
            session_a=session_a,
            session_b=session_b,
            user_a="u_a",
            user_b="u_b",
            bot_a="bot_a",
            bot_b="bot_b",
            persona_id="persona_shared",
            reader_user_id="u_b",
            lease_id="lease_strict_1",
        )
        host = _StrictCallerBoundHost(scope_doc)
        context = SimpleNamespace(**{REGISTRY_ATTRIBUTE: host})
        service = MemoryCompanionService(
            context=context,
            config={
                "private_companion_bridge": {
                    "enabled": True,
                    "dedupe_prompt_context": True,
                    "prefer_memory_companion_memory": True,
                },
                "memory_injection": {"enabled": True},
                "recall_gate": {"enabled": False},
            },
            plugin_root=ROOT,
            data_dir=Path(tmp),
        )
        try:
            assert await service.initialize_database()
            plugin = SimpleNamespace(context=context, service=service)
            linkage = CompanionMemoryLinkage(plugin)
            assert linkage.register() is True
            expected_reg = linkage.registration_id
            assert expected_reg == f"reg-secret-{PROVIDER_ID}"

            # Local Account B memory + sibling Account A memory
            await service.store.insert_memory(
                _make_private_memory(
                    "mem_b_local",
                    "Alice 在账号B平时喜欢喝热洋甘菊茶",
                    session_id=session_b,
                    user_id="u_b",
                    bot_id="bot_b",
                    persona_id="persona_shared",
                )
            )
            await service.store.insert_memory(
                _make_private_memory(
                    "mem_a_sibling",
                    "Alice 在账号A说过下周去大阪看海游馆",
                    session_id=session_a,
                    user_id="u_a",
                    bot_id="bot_a",
                    persona_id="persona_shared",
                )
            )
            ctx_b = SessionContext(
                session_id=session_b,
                scope="private",
                platform="qq",
                user_id="u_b",
                user_name="Alice",
                bot_id="bot_b",
                persona_id="persona_shared",
                message_text="你还记得我平时喜欢喝什么茶，以及下周去大阪看什么吗？",
            )

            # 1) Authorized registered caller passes caller_provider_id + registration_id on acquire & validate.
            req1 = SimpleNamespace(system_prompt="SYS", prompt=ctx_b.message_text, contexts=[], extra_user_content_parts=[])
            await service.inject_memories(ctx_b, req1, event=SimpleNamespace())
            rendered1 = str(req1.prompt) + "".join(str(getattr(p, "text", p)) for p in req1.extra_user_content_parts)
            assert "热洋甘菊茶" in rendered1
            assert "大阪看海游馆" in rendered1
            assert host.acquire_calls == [(session_b, "recall", PROVIDER_ID, expected_reg)]
            assert len(host.validate_calls) >= 2
            assert all(call == ("lease_strict_1", PROVIDER_ID, expected_reg) for call in host.validate_calls)
            cached = get_cached_linked_scope_lease(service, session_b)
            assert cached is not None and cached["lease_id"] == "lease_strict_1"

            # 2) Host rejects with provider_permission_denied -> falls back cleanly to single-account B, clears cached lease!
            host.registered[PROVIDER_ID] = (expected_reg, False)
            req2 = SimpleNamespace(system_prompt="SYS", prompt=ctx_b.message_text, contexts=[], extra_user_content_parts=[])
            await service.inject_memories(ctx_b, req2, event=SimpleNamespace())
            rendered2 = str(req2.prompt) + "".join(str(getattr(p, "text", p)) for p in req2.extra_user_content_parts)
            assert "热洋甘菊茶" in rendered2
            assert "大阪看海游馆" not in rendered2
            assert get_cached_linked_scope_lease(service, session_b) is None
            assert service._last_retrieval_path_info.get("linked_scope", {}).get("state") == "provider_permission_denied"

            # Restore permission and re-populate cached lease
            host.registered[PROVIDER_ID] = (expected_reg, True)
            results_ok, meta_ok = await pull_foreground_linked_memories(service, ctx_b, query="大阪海游馆", limit=4)
            assert [r.memory.id for r in results_ok] == ["mem_a_sibling"]
            assert meta_ok["state"] == "active"
            assert get_cached_linked_scope_lease(service, session_b) is not None

            # 3) Host rejects due to persona_switched -> 0 sibling memories leaked, cached lease cleared!
            host.validate_denial = {"ok": False, "reason": "persona_switched"}
            req3 = SimpleNamespace(system_prompt="SYS", prompt=ctx_b.message_text, contexts=[], extra_user_content_parts=[])
            await service.inject_memories(ctx_b, req3, event=SimpleNamespace())
            rendered3 = str(req3.prompt) + "".join(str(getattr(p, "text", p)) for p in req3.extra_user_content_parts)
            assert "热洋甘菊茶" in rendered3
            assert "大阪看海游馆" not in rendered3
            assert get_cached_linked_scope_lease(service, session_b) is None
            assert service._last_retrieval_path_info.get("linked_scope", {}).get("state") == "persona_switched"

            # 4) Persona mutation detected directly on validate payload -> persona_switched & lease cleared!
            host.validate_denial = None
            host.mutate_persona_on_validate = "persona_other"
            res_mut, meta_mut = await pull_foreground_linked_memories(service, ctx_b, query="大阪海游馆", limit=4)
            assert res_mut == []
            assert meta_mut["state"] == "persona_switched"
            assert get_cached_linked_scope_lease(service, session_b) is None

            # 5) Revocation (link_revoked / unregister) -> falls back to local single-account, clears cached lease!
            host.mutate_persona_on_validate = ""
            res_ok2, _ = await pull_foreground_linked_memories(service, ctx_b, query="大阪海游馆", limit=4)
            assert [r.memory.id for r in res_ok2] == ["mem_a_sibling"]
            assert get_cached_linked_scope_lease(service, session_b) is not None

            linkage.unregister()
            assert get_cached_linked_scope_lease(service, session_b) is None
            req4 = SimpleNamespace(system_prompt="SYS", prompt=ctx_b.message_text, contexts=[], extra_user_content_parts=[])
            await service.inject_memories(ctx_b, req4, event=SimpleNamespace())
            rendered4 = str(req4.prompt) + "".join(str(getattr(p, "text", p)) for p in req4.extra_user_content_parts)
            assert "热洋甘菊茶" in rendered4
            assert "大阪看海游馆" not in rendered4
            assert get_cached_linked_scope_lease(service, session_b) is None
            assert service._last_retrieval_path_info.get("linked_scope", {}).get("state") == "unregistered_provider"
        finally:
            await service.aclose()


@pytest.mark.asyncio
async def test_backward_compatible_caller_provider_id_only_host_signature():
    """Host accepting caller_provider_id (without registration_id) receives exact registered provider ID."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        session_a = "qq:FriendMessage:u_a"
        session_b = "qq:FriendMessage:u_b"
        scope_doc = _linked_scope_payload(
            session_a=session_a,
            session_b=session_b,
            user_a="u_a",
            user_b="u_b",
            bot_a="bot_a",
            bot_b="bot_b",
            persona_id="persona_shared",
            reader_user_id="u_b",
            lease_id="lease_compat_1",
        )
        seen_acquire: list[tuple[str, str, str]] = []
        seen_validate: list[tuple[str, str]] = []

        class _CallerIdOnlyHost:
            def acquire_linked_memory_scope(self, session_id: str, *, purpose: str = "recall", caller_provider_id: str = ""):
                seen_acquire.append((session_id, purpose, caller_provider_id))
                return dict(scope_doc)

            def validate_linked_memory_scope(self, lease_id: str, *, caller_provider_id: str = ""):
                seen_validate.append((lease_id, caller_provider_id))
                return dict(scope_doc)

        host = _CallerIdOnlyHost()
        context = SimpleNamespace(**{REGISTRY_ATTRIBUTE: host})
        service = MemoryCompanionService(
            context=context,
            config={"private_companion_bridge": {"enabled": True}, "memory_injection": {"enabled": True}},
            plugin_root=ROOT,
            data_dir=Path(tmp),
        )
        try:
            assert await service.initialize_database()
            await service.store.insert_memory(
                _make_private_memory(
                    "mem_compat_a",
                    "账号A的兼容租约记忆",
                    session_id=session_a,
                    user_id="u_a",
                    bot_id="bot_a",
                    persona_id="persona_shared",
                )
            )
            ctx_b = SessionContext(
                session_id=session_b,
                scope="private",
                platform="qq",
                user_id="u_b",
                bot_id="bot_b",
                persona_id="persona_shared",
                message_text="兼容租约",
            )
            results, meta = await pull_foreground_linked_memories(service, ctx_b, query="兼容租约", limit=4)
            assert [r.memory.id for r in results] == ["mem_compat_a"]
            assert meta["state"] == "active"
            assert seen_acquire == [(session_b, "recall", PROVIDER_ID)]
            assert seen_validate == [("lease_compat_1", PROVIDER_ID)]
        finally:
            await service.aclose()


@pytest.mark.asyncio
async def test_session_account_instance_and_role_bound_lease_forwarding_and_mismatch_denial():
    """Forward account_id on acquire and (session_id, account_id, role_id) on validate; reject mismatched scope."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        session_a = "qq:FriendMessage:u_a"
        session_b = "qq:FriendMessage:u_b"
        scope_doc = {
            **_linked_scope_payload(
                session_a=session_a,
                session_b=session_b,
                user_a="u_a",
                user_b="u_b",
                bot_a="bot_a",
                bot_b="bot_b",
                persona_id="persona_shared",
                reader_user_id="u_b",
                lease_id="lease_scoped_1",
            ),
            "session_id": session_b,
            "account_id": "bot_b",
            "bot_id": "bot_b",
            "owner_bot_id": "bot_b",
            "role_id": "role_shared",
        }
        acquire_log: list[dict] = []
        validate_log: list[dict] = []
        mutate_account_on_validate = {"value": ""}
        override_acquire_payload = {"value": None}

        class _ScopedHost:
            def register(self, provider_id, **kwargs):
                return "reg_scoped_secret"

            def unregister(self, reg_id):
                pass

            def acquire_linked_memory_scope(
                self,
                session_id: str,
                *,
                purpose: str = "recall",
                caller_provider_id: str = "",
                registration_id: str = "",
                account_id: str = "",
                role_id: str = "",
            ):
                acquire_log.append({
                    "session_id": session_id,
                    "purpose": purpose,
                    "caller_provider_id": caller_provider_id,
                    "registration_id": registration_id,
                    "account_id": account_id,
                    "role_id": role_id,
                })
                if override_acquire_payload["value"] is not None:
                    return dict(override_acquire_payload["value"])
                return dict(scope_doc)

            def validate_linked_memory_scope(
                self,
                lease_id: str,
                *,
                caller_provider_id: str = "",
                registration_id: str = "",
                session_id: str = "",
                account_id: str = "",
                role_id: str = "",
            ):
                validate_log.append({
                    "lease_id": lease_id,
                    "caller_provider_id": caller_provider_id,
                    "registration_id": registration_id,
                    "session_id": session_id,
                    "account_id": account_id,
                    "role_id": role_id,
                })
                doc = dict(scope_doc)
                if mutate_account_on_validate["value"]:
                    doc["account_id"] = mutate_account_on_validate["value"]
                    doc["owner_bot_id"] = mutate_account_on_validate["value"]
                return doc

        host = _ScopedHost()
        context = SimpleNamespace(**{REGISTRY_ATTRIBUTE: host})
        service = MemoryCompanionService(
            context=context,
            config={"private_companion_bridge": {"enabled": True}, "memory_injection": {"enabled": True}},
            plugin_root=ROOT,
            data_dir=Path(tmp),
        )
        try:
            assert await service.initialize_database()
            plugin = SimpleNamespace(context=context, service=service)
            linkage = CompanionMemoryLinkage(plugin)
            assert linkage.register() is True

            await service.store.insert_memory(
                _make_private_memory(
                    "mem_scoped_a",
                    "账号A的宿主绑定作用域记忆",
                    session_id=session_a,
                    user_id="u_a",
                    bot_id="bot_a",
                    persona_id="persona_shared",
                )
            )
            ctx_b = SessionContext(
                session_id=session_b,
                scope="private",
                platform="qq",
                user_id="u_b",
                bot_id="bot_b",
                persona_id="persona_shared",
                message_text="宿主绑定作用域",
            )
            results, meta = await pull_foreground_linked_memories(service, ctx_b, query="宿主绑定作用域", limit=4)
            assert [r.memory.id for r in results] == ["mem_scoped_a"]
            assert meta["state"] == "active"
            assert acquire_log[-1]["account_id"] == "bot_b"
            assert acquire_log[-1]["caller_provider_id"] == PROVIDER_ID
            assert acquire_log[-1]["registration_id"] == "reg_scoped_secret"
            assert validate_log[-1]["session_id"] == session_b
            assert validate_log[-1]["account_id"] == "bot_b"
            assert validate_log[-1]["role_id"] == "role_shared"
            cached = get_cached_linked_scope_lease(service, session_b)
            assert cached is not None and cached["account_id"] == "bot_b" and cached["role_id"] == "role_shared"

            # Host returning a scope for a different account instance is rejected fail-closed!
            override_acquire_payload["value"] = {**scope_doc, "account_id": "bot_other", "owner_bot_id": "bot_other"}
            bad_res, _ = await pull_foreground_linked_memories(service, ctx_b, query="宿主绑定作用域", limit=4)
            assert bad_res == []
            assert get_cached_linked_scope_lease(service, session_b) is None
            override_acquire_payload["value"] = None

            # Account instance changing during validate fails closed and clears cached lease!
            mutate_account_on_validate["value"] = "bot_rotated"
            rot_res, _ = await pull_foreground_linked_memories(service, ctx_b, query="宿主绑定作用域", limit=4)
            assert rot_res == []
            assert get_cached_linked_scope_lease(service, session_b) is None
        finally:
            await service.aclose()
