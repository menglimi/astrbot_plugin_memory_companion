"""Unit tests for group_missing UMO fallback recovery and live-provider catalog pre-checks."""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

bootstrap_package()

from astrbot_plugin_memory_companion.core.config import ConfigView
from astrbot_plugin_memory_companion.core.models import SessionContext
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService


def _bare_service(context: object | None = None, config: dict | None = None) -> MemoryCompanionService:
    svc = object.__new__(MemoryCompanionService)
    svc.context = context
    svc.config = ConfigView(config or {})
    svc._embedding_provider_warned = set()
    svc._rerank_provider_warned = set()
    svc._summary_provider_warned = set()
    return svc


class GroupIdFallbackRecoveryTests(unittest.TestCase):
    def test_recovers_group_id_from_umo_session_when_metadata_omits_it(self) -> None:
        svc = _bare_service()
        session_id = "onebot_qq:GroupMessage:100000001"
        events = [
            {
                "session_id": session_id,
                "scope": "group",
                "event_type": "user_message",
                "subject_id": "u1",
                "object_id": "100000001",
                "bot_id": "b1",
                "metadata": {
                    "platform": "qq",
                    "owner_bot_id": "b1",
                    "persona_id": "role-a",
                },
            }
        ]

        ctx, reason = svc._summary_context_from_sources(session_id, "group", {}, events)

        self.assertEqual("", reason)
        self.assertIsNotNone(ctx)
        self.assertEqual("100000001", ctx.group_id)
        self.assertEqual("group", ctx.scope)
        self.assertEqual("", ctx.user_id)

    def test_recovers_group_id_from_event_field_when_umo_unstructured(self) -> None:
        svc = _bare_service()
        session_id = "custom_group_session"
        events = [
            {
                "session_id": session_id,
                "scope": "group",
                "event_type": "user_message",
                "subject_id": "u2",
                "object_id": "998877",
                "group_id": "998877",
                "bot_id": "b1",
                "metadata": {
                    "platform": "qq",
                    "owner_bot_id": "b1",
                    "persona_id": "role-a",
                },
            }
        ]

        ctx, reason = svc._summary_context_from_sources(session_id, "group", {}, events)

        self.assertEqual("", reason)
        self.assertIsNotNone(ctx)
        self.assertEqual("998877", ctx.group_id)

    def test_rejects_conflicting_event_and_umo_group_ids_or_missing_all(self) -> None:
        svc = _bare_service()
        base_meta = {"platform": "qq", "owner_bot_id": "b1", "persona_id": "role-a"}

        with self.subTest("conflict_between_event_group_and_umo"):
            ctx, reason = svc._summary_context_from_sources(
                "onebot_qq:GroupMessage:100000001",
                "group",
                {},
                [
                    {
                        "session_id": "onebot_qq:GroupMessage:100000001",
                        "scope": "group",
                        "event_type": "user_message",
                        "subject_id": "u1",
                        "object_id": "100000001",
                        "group_id": "777777",
                        "bot_id": "b1",
                        "metadata": base_meta,
                    }
                ],
            )
            self.assertIsNone(ctx)
            self.assertEqual("group_conflict", reason)

        with self.subTest("conflict_across_multiple_event_rows"):
            ctx, reason = svc._summary_context_from_sources(
                "custom_group_session",
                "group",
                {},
                [
                    {
                        "session_id": "custom_group_session",
                        "scope": "group",
                        "event_type": "user_message",
                        "subject_id": "u1",
                        "object_id": "111111",
                        "group_id": "111111",
                        "bot_id": "b1",
                        "metadata": base_meta,
                    },
                    {
                        "session_id": "custom_group_session",
                        "scope": "group",
                        "event_type": "user_message",
                        "subject_id": "u2",
                        "object_id": "222222",
                        "group_id": "222222",
                        "bot_id": "b1",
                        "metadata": base_meta,
                    },
                ],
            )
            self.assertIsNone(ctx)
            self.assertEqual("group_conflict", reason)

        with self.subTest("target_object_mismatch_still_rejected"):
            ctx, reason = svc._summary_context_from_sources(
                "onebot_qq:GroupMessage:100000001",
                "group",
                {},
                [
                    {
                        "session_id": "onebot_qq:GroupMessage:100000001",
                        "scope": "group",
                        "event_type": "user_message",
                        "subject_id": "u1",
                        "object_id": "other-group",
                        "bot_id": "b1",
                        "metadata": base_meta,
                    }
                ],
            )
            self.assertIsNone(ctx)
            self.assertEqual("group_target_mismatch", reason)

        with self.subTest("missing_everywhere_stays_group_missing"):
            ctx, reason = svc._summary_context_from_sources(
                "unstructured_session",
                "group",
                {},
                [
                    {
                        "session_id": "unstructured_session",
                        "scope": "group",
                        "event_type": "user_message",
                        "subject_id": "u1",
                        "object_id": "100000001",
                        "bot_id": "b1",
                        "metadata": base_meta,
                    }
                ],
            )
            self.assertIsNone(ctx)
            self.assertEqual("group_missing", reason)


class LiveProviderPreCheckTests(unittest.IsolatedAsyncioTestCase):
    async def test_deleted_provider_skips_get_provider_by_id_to_prevent_core_warn_spam(self) -> None:
        live_chat = SimpleNamespace(meta=lambda: SimpleNamespace(id="live_chat"))
        live_embed = SimpleNamespace(
            meta=lambda: SimpleNamespace(id="live_embed"),
            get_embedding=lambda _text: [0.1, 0.2],
        )
        live_rerank = SimpleNamespace(
            meta=lambda: SimpleNamespace(id="live_rerank"),
            rerank=lambda **_kw: {"results": []},
        )
        get_by_id = Mock(side_effect=AssertionError("must not call get_provider_by_id for deleted provider"))
        get_embed_by_id = Mock(side_effect=AssertionError("must not call get_embedding_provider_by_id"))
        get_rerank_by_id = Mock(side_effect=AssertionError("must not call get_rerank_provider_by_id"))

        context = SimpleNamespace(
            get_all_providers=lambda: [live_chat],
            get_all_embedding_providers=lambda: [live_embed],
            get_all_rerank_providers=lambda: [live_rerank],
            get_provider_by_id=get_by_id,
            get_embedding_provider_by_id=get_embed_by_id,
            get_rerank_provider_by_id=get_rerank_by_id,
        )
        svc = _bare_service(context=context)
        ctx = SessionContext(session_id="qq:FriendMessage:u1", scope="private", platform="qq", user_id="u1")

        # Deleted IDs return None cleanly without touching get_*_by_id
        self.assertIsNone(await svc._provider_by_id("deleted_chat", ctx, "primary"))
        self.assertIsNone(await svc._embedding_provider_by_id("deleted_embed"))
        self.assertIsNone(await svc._rerank_provider_by_id("deleted_rerank"))
        get_by_id.assert_not_called()
        get_embed_by_id.assert_not_called()
        get_rerank_by_id.assert_not_called()

        # Live IDs resolve directly from the live catalog
        self.assertIs(live_chat, await svc._provider_by_id("live_chat", ctx, "primary"))
        self.assertIs(live_embed, await svc._embedding_provider_by_id("live_embed"))
        self.assertIs(live_rerank, await svc._rerank_provider_by_id("live_rerank"))
        get_by_id.assert_not_called()

    async def test_summary_provider_unavailable_warning_is_deduplicated(self) -> None:
        live_chat = SimpleNamespace(meta=lambda: SimpleNamespace(id="live_chat"))
        context = SimpleNamespace(get_all_providers=lambda: [live_chat])
        svc = _bare_service(context=context)
        ctx = SessionContext(session_id="qq:FriendMessage:u1", scope="private", platform="qq", user_id="u1")

        with patch("astrbot_plugin_memory_companion.core.service.logger.warning") as warn_mock:
            self.assertIsNone(await svc._provider_by_id("missing_chat", ctx, "primary"))
            self.assertIsNone(await svc._provider_by_id("missing_chat", ctx, "primary"))
            self.assertIsNone(await svc._provider_by_id("missing_chat", ctx, "fallback"))

        self.assertEqual(2, warn_mock.call_count)

    async def test_minimal_context_without_list_getters_falls_back_to_id_getter(self) -> None:
        fake_chat = SimpleNamespace(id="chat_1")
        fake_embed = SimpleNamespace(id="embed_1", get_embedding=lambda _t: [1.0])
        context = SimpleNamespace(
            get_provider_by_id=lambda pid: fake_chat if pid == "chat_1" else None,
            get_embedding_provider_by_id=lambda pid: fake_embed if pid == "embed_1" else None,
        )
        svc = _bare_service(context=context)
        ctx = SessionContext(session_id="qq:FriendMessage:u1", scope="private", platform="qq", user_id="u1")

        self.assertIs(fake_chat, await svc._provider_by_id("chat_1", ctx, "primary"))
        self.assertIs(fake_embed, await svc._embedding_provider_by_id("embed_1"))

    async def test_failing_list_getter_falls_back_to_id_getter_without_blocking(self) -> None:
        fake_chat = SimpleNamespace(id="chat_2")
        get_by_id = Mock(side_effect=lambda pid: fake_chat if pid == "chat_2" else None)

        def broken_list():
            raise RuntimeError("temporary catalog error")

        context = SimpleNamespace(
            get_all_providers=broken_list,
            get_provider_by_id=get_by_id,
        )
        svc = _bare_service(context=context)
        ctx = SessionContext(session_id="qq:FriendMessage:u1", scope="private", platform="qq", user_id="u1")

        self.assertIs(fake_chat, await svc._provider_by_id("chat_2", ctx, "primary"))
        get_by_id.assert_called_once_with("chat_2")

    async def test_astrbot_v429_context_resolves_rerank_from_provider_manager_without_get_all_rerank(
        self,
    ) -> None:
        """Real AstrBot v4.29.4/v4.30 Context has no get_all_rerank_providers()."""
        live_chat = SimpleNamespace(meta=lambda: SimpleNamespace(id="chat_main"))
        live_embed = SimpleNamespace(
            meta=lambda: SimpleNamespace(id="siliconflow_embed"),
            get_embedding=lambda _text: [0.1, 0.2],
        )
        live_rerank = SimpleNamespace(
            meta=lambda: SimpleNamespace(id="siliconflow_rerank"),
            rerank=lambda **_kw: {"results": []},
        )
        get_by_id = Mock(
            side_effect=AssertionError("must not invoke get_provider_by_id when provider_manager catalog exists")
        )
        provider_manager = SimpleNamespace(
            provider_insts=[live_chat],
            embedding_provider_insts=[live_embed],
            rerank_provider_insts=[live_rerank],
            inst_map={
                "chat_main": live_chat,
                "siliconflow_embed": live_embed,
                "siliconflow_rerank": live_rerank,
            },
        )
        # Exact AstrBot v4.29.4 Context surface: NO get_all_rerank_providers!
        context = SimpleNamespace(
            provider_manager=provider_manager,
            get_all_providers=lambda: [live_chat],
            get_all_embedding_providers=lambda: [live_embed],
            get_provider_by_id=get_by_id,
        )
        svc = _bare_service(context=context)

        self.assertIs(live_rerank, await svc._rerank_provider_by_id("siliconflow_rerank"))
        detected, detected_id = await svc._first_rerank_provider()
        self.assertIs(live_rerank, detected)
        self.assertEqual("siliconflow_rerank", detected_id)

        # Deleted rerank ID and non-rerank chat ID return None without WARN spam
        self.assertIsNone(await svc._rerank_provider_by_id("deleted_rerank"))
        self.assertIsNone(await svc._rerank_provider_by_id("chat_main"))
        get_by_id.assert_not_called()

    async def test_rerank_and_embedding_resolve_from_provider_manager_insts_or_inst_map_alone(
        self,
    ) -> None:
        bare_rerank = SimpleNamespace(rerank=lambda **_kw: {"results": []})
        bare_embed = SimpleNamespace(get_embedding=lambda _text: [0.5])
        ctx_inst_map = SimpleNamespace(
            provider_manager=SimpleNamespace(
                rerank_provider_insts=[],
                embedding_provider_insts=[],
                inst_map={"sf_rerank": bare_rerank, "sf_embed": bare_embed},
            ),
            get_all_providers=lambda: [],
            get_provider_by_id=Mock(side_effect=AssertionError("should resolve from inst_map")),
        )
        svc_map = _bare_service(context=ctx_inst_map)
        self.assertIs(bare_rerank, await svc_map._rerank_provider_by_id("sf_rerank"))
        self.assertEqual((bare_rerank, "sf_rerank"), await svc_map._first_rerank_provider())
        self.assertIs(bare_embed, await svc_map._embedding_provider_by_id("sf_embed"))
        self.assertEqual((bare_embed, "sf_embed"), await svc_map._first_embedding_provider())

        insts_rerank = SimpleNamespace(
            provider_config={"id": "insts_rerank"},
            rerank=lambda **_kw: {"results": []},
        )
        insts_embed = SimpleNamespace(
            provider_config={"id": "insts_embed"},
            get_embeddings=lambda _texts: [[0.5]],
        )
        ctx_insts = SimpleNamespace(
            provider_manager=SimpleNamespace(
                rerank_provider_insts=[insts_rerank],
                embedding_provider_insts=[insts_embed],
                inst_map={},
            ),
            get_all_providers=lambda: [],
            get_provider_by_id=Mock(side_effect=AssertionError("should resolve from *_provider_insts")),
        )
        svc_insts = _bare_service(context=ctx_insts)
        self.assertIs(insts_rerank, await svc_insts._rerank_provider_by_id("insts_rerank"))
        self.assertEqual((insts_rerank, "insts_rerank"), await svc_insts._first_rerank_provider())
        self.assertIs(insts_embed, await svc_insts._embedding_provider_by_id("insts_embed"))
        self.assertEqual((insts_embed, "insts_embed"), await svc_insts._first_embedding_provider())

    async def test_chat_only_get_all_providers_never_blocks_rerank_or_embedding_id_fallback(
        self,
    ) -> None:
        chat_only = SimpleNamespace(meta=lambda: SimpleNamespace(id="chat_1"))
        rerank_inst = SimpleNamespace(
            meta=lambda: SimpleNamespace(id="siliconflow_rerank"),
            rerank=lambda **_kw: {"results": []},
        )
        embed_inst = SimpleNamespace(
            meta=lambda: SimpleNamespace(id="siliconflow_embed"),
            get_embedding=lambda _text: [0.2],
        )
        by_id_map = {
            "siliconflow_rerank": rerank_inst,
            "siliconflow_embed": embed_inst,
        }
        get_by_id = Mock(side_effect=lambda pid: by_id_map.get(pid))
        # Context exposes chat-only get_all_providers() and get_provider_by_id(),
        # with NO get_all_rerank_providers, NO get_all_embedding_providers, NO provider_manager.
        context = SimpleNamespace(
            get_all_providers=lambda: [chat_only],
            get_provider_by_id=get_by_id,
        )
        svc = _bare_service(context=context)

        self.assertIs(rerank_inst, await svc._rerank_provider_by_id("siliconflow_rerank"))
        self.assertIs(embed_inst, await svc._embedding_provider_by_id("siliconflow_embed"))
        self.assertEqual(2, get_by_id.call_count)


if __name__ == "__main__":
    unittest.main()
