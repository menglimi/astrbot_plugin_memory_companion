from __future__ import annotations

import importlib
import itertools
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

try:
    from .package_bootstrap import bootstrap_package
except ImportError:
    from package_bootstrap import bootstrap_package

ROOT = bootstrap_package()

if "quart" not in sys.modules:
    _quart_stub = types.ModuleType("quart")
    _quart_stub.jsonify = lambda payload=None, **kwargs: payload or kwargs
    _quart_stub.request = SimpleNamespace(args={}, method="GET")
    _quart_stub.send_file = AsyncMock()
    sys.modules["quart"] = _quart_stub

from astrbot_plugin_memory_companion.core.acl_explain import (
    build_evaluation_context,
    evaluate_window_access,
)
from astrbot_plugin_memory_companion.core.models import EntityRef, MemoryRecord, SessionContext
from astrbot_plugin_memory_companion.core.retrieval import RetrievalEngine
from astrbot_plugin_memory_companion.core.service import MemoryCompanionService
from astrbot_plugin_memory_companion.core.visibility import VisibilityPolicy

page_api_module = importlib.import_module("astrbot_plugin_memory_companion.page_api")
PluginPageApi = page_api_module.PluginPageApi


class _FakeResponse:
    def __init__(self, payload, status_code=200):
        self.json = payload
        self.status_code = status_code


def _fake_jsonify(payload=None, **kwargs):
    return _FakeResponse(payload if payload is not None else kwargs)


class AclExplainParityAndBatchApiTests(unittest.IsolatedAsyncioTestCase):
    def make_service(
        self,
        *,
        visibility: dict | None = None,
        scope_control: dict | None = None,
    ) -> MemoryCompanionService:
        temp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp_dir.cleanup)
        service = MemoryCompanionService(
            context=None,
            config={
                "retrieval": {"mode": "basic"},
                "visibility": visibility or {},
                "scope_control": scope_control or {},
            },
            plugin_root=ROOT,
            data_dir=Path(temp_dir.name),
        )
        self.addCleanup(service.close)
        return service

    @staticmethod
    def _make_memory(owner_scope: str, owner_id: str) -> MemoryRecord:
        if owner_scope == "group":
            return MemoryRecord(
                id=f"mem-{owner_scope}-{owner_id}",
                memory_type="stable_fact",
                subject=EntityRef(kind="user", id="other_member", name="群友甲"),
                object=EntityRef(kind="group", id=owner_id, name=f"群{owner_id}"),
                scope="group",
                session_id=f"qq:GroupMessage:{owner_id}",
                group_id=owner_id,
                platform="qq",
                visibility="group_public",
                lifecycle="stable_memory",
                sensitivity="internal",
                content="群里讨论了周末活动。",
                occurred_at="2026-10-01T00:00:00+00:00",
                metadata={"owner_bot_id": "b1"},
            )
        return MemoryRecord(
            id=f"mem-{owner_scope}-{owner_id}",
            memory_type="stable_fact",
            subject=EntityRef(kind="user", id=owner_id, name=f"用户{owner_id}"),
            object=EntityRef.bot_self("b1"),
            scope="private",
            session_id=f"qq:FriendMessage:{owner_id}",
            platform="qq",
            visibility="private_pair",
            lifecycle="stable_memory",
            content="私聊里说了喜欢的音乐。",
            occurred_at="2026-10-01T00:00:00+00:00",
            metadata={"owner_bot_id": "b1"},
        )

    @staticmethod
    def _make_ctx(reader_scope: str, reader_id: str) -> SessionContext:
        if reader_scope == "group":
            return SessionContext(
                session_id=f"qq:GroupMessage:{reader_id}",
                scope="group",
                platform="qq",
                user_id="current_speaker",
                group_id=reader_id,
                bot_id="b1",
                message_text="聊聊之前的事",
            )
        return SessionContext(
            session_id=f"qq:FriendMessage:{reader_id}",
            scope="private",
            platform="qq",
            user_id=reader_id,
            bot_id="b1",
            message_text="聊聊之前的事",
        )

    async def test_exhaustive_parity_with_retrieval_engine_visibility(self) -> None:
        """acl_explain.evaluate_window_access must agree 100% with RetrievalEngine._search_visibility_reason."""
        service = self.make_service()
        store = service.store
        combos = list(
            itertools.product(
                ("private", "group"),          # owner_scope
                ("private", "group"),          # reader_scope
                ("whitelist", "blacklist"),    # owner_share_mode
                ("whitelist", "blacklist"),    # reader_read_mode
                ("", "allow", "deny"),         # explicit rule
                (False, True),                 # allow_group_public_in_private
                (True, False),                 # enable_acl_rules
                (True, False),                 # topology enabled on owner
            )
        )
        mismatches: list[str] = []
        for (
            o_scope,
            r_scope,
            o_share,
            r_read,
            rule_effect,
            allow_g2p,
            enable_acl,
            owner_topo_on,
        ) in combos:
            o_id = "owner_1"
            r_id = "reader_2"
            mem = self._make_memory(o_scope, o_id)
            ctx = self._make_ctx(r_scope, r_id)

            rules = []
            if rule_effect:
                rules.append({
                    "id": "r1",
                    "owner_scope": o_scope,
                    "owner_id": o_id,
                    "reader_scope": r_scope,
                    "reader_id": r_id,
                    "effect": rule_effect,
                    "enabled": True,
                })
            policies = [
                {"window_scope": o_scope, "window_id": o_id, "read_mode": o_share, "share_mode": o_share},
                {"window_scope": r_scope, "window_id": r_id, "read_mode": r_read, "share_mode": r_read},
            ]
            priv_topo = owner_topo_on if o_scope == "private" else True
            grp_topo = owner_topo_on if o_scope == "group" else True

            policy = VisibilityPolicy(
                allow_group_public_in_private=allow_g2p,
                enable_acl_rules=enable_acl,
            )
            engine = RetrievalEngine(
                store,
                policy,
                private_topology_enabled=priv_topo,
                group_topology_enabled=grp_topo,
            )
            acl_state = (
                {
                    "allow": {(o_scope, o_id, r_scope, r_id)} if (rule_effect == "allow" and owner_topo_on) else set(),
                    "deny": {(o_scope, o_id, r_scope, r_id)} if (rule_effect == "deny" and owner_topo_on) else set(),
                    "policies": (
                        {
                            **({(o_scope, o_id): {"read_mode": o_share, "share_mode": o_share}} if owner_topo_on else {}),
                            (r_scope, r_id): {"read_mode": r_read, "share_mode": r_read},
                        }
                    ),
                    "disabled_scopes": ({o_scope} if not owner_topo_on else set()),
                }
                if enable_acl
                else engine._empty_acl_state()
            )
            vis_reason, blocked_reason = engine._search_visibility_reason(mem, ctx, acl_state)
            engine_allowed = bool(vis_reason and not blocked_reason)

            eval_ctx = build_evaluation_context(
                scope_control={
                    "private_topology_enabled": priv_topo,
                    "group_topology_enabled": grp_topo,
                },
                visibility={
                    "allow_group_public_in_private": allow_g2p,
                    "enable_acl_rules": enable_acl,
                },
                rules=rules,
                policies=policies,
            )
            verdict = evaluate_window_access(
                o_scope,
                o_id,
                r_scope,
                r_id,
                eval_ctx,
                speaker_id=ctx.user_id,
                actors=VisibilityPolicy.public_group_participants(mem),
                sensitive=VisibilityPolicy.is_cross_window_sensitive(
                    mem,
                    strict_group_private=(mem.visibility == "group_public"),
                ),
                bot_ids=("b1",),
            )
            if verdict.effective_allowed != engine_allowed:
                mismatches.append(
                    f"({o_scope}->{r_scope}, share={o_share}, read={r_read}, rule={rule_effect}, "
                    f"g2p={allow_g2p}, acl={enable_acl}, topo={owner_topo_on}): "
                    f"engine={engine_allowed} ({vis_reason or blocked_reason}) vs "
                    f"explain={verdict.effective_allowed} ({verdict.reason_code})"
                )
        self.assertEqual([], mismatches, "Parity drift detected:\n" + "\n".join(mismatches[:10]))

    async def test_acl_matrix_diagnostics_detects_redundant_rules_and_open_group(self) -> None:
        service = self.make_service(
            visibility={"allow_group_public_in_private": True, "enable_acl_rules": True}
        )
        store = service.store
        for gid, gname in (("g1", "测试主群"), ("g2", "读书交流群"), ("g3", "项目协作群")):
            await store.insert_memory(
                MemoryRecord(
                    id=f"m-{gid}",
                    memory_type="stable_fact",
                    subject=EntityRef.bot_self("b1"),
                    object=EntityRef(kind="group", id=gid, name=gname),
                    scope="group",
                    session_id=f"qq:GroupMessage:{gid}",
                    group_id=gid,
                    visibility="group_public",
                    lifecycle="stable_memory",
                    content=f"{gname}记忆",
                    occurred_at="2026-10-01T00:00:00+00:00",
                )
            )
        await store.insert_memory(
            MemoryRecord(
                id="m-u1",
                memory_type="user_preference",
                subject=EntityRef(kind="user", id="u1", name="测试用户甲"),
                object=EntityRef.bot_self("b1"),
                scope="private",
                session_id="qq:FriendMessage:u1",
                visibility="private_pair",
                lifecycle="stable_memory",
                content="私聊记忆",
                occurred_at="2026-10-01T00:00:00+00:00",
            )
        )
        r_g1_g2 = await store.upsert_acl_rule(
            owner_scope="group", owner_id="g1", reader_scope="group", reader_id="g2", effect="allow"
        )
        r_g1_u1 = await store.upsert_acl_rule(
            owner_scope="group", owner_id="g1", reader_scope="private", reader_id="u1", effect="allow"
        )

        api = PluginPageApi(SimpleNamespace(service=service))
        with patch.object(page_api_module, "jsonify", _fake_jsonify):
            resp = await api.acl_matrix()
        self.assertEqual(200, resp.status_code)
        payload = resp.json
        self.assertTrue(payload["visibility_defaults"]["allow_group_public_in_private"])
        diag = payload["diagnostics"]
        # group -> group explicit ALLOW unlocks full cross-group summaries/peers (NOT redundant);
        # group -> private ALLOW remains redundant when allow_group_public_in_private=True.
        self.assertEqual(set(diag["redundant_rule_ids"]), {r_g1_u1["id"]})
        self.assertNotIn(r_g1_g2["id"], diag["redundant_rule_ids"])
        open_ids = [w["id"] for w in diag["open_group_warnings"]]
        self.assertIn("g3", open_ids)
        self.assertEqual("high", diag["open_group_warnings"][0]["priority"])

    async def test_acl_explain_and_policy_delete_and_batch_dry_run_apply(self) -> None:
        service = self.make_service(
            visibility={"allow_group_public_in_private": True, "enable_acl_rules": True}
        )
        store = service.store
        for gid, gname in (("g1", "测试主群"), ("g3", "项目协作群")):
            await store.insert_memory(
                MemoryRecord(
                    id=f"m-{gid}",
                    memory_type="stable_fact",
                    subject=EntityRef.bot_self("b1"),
                    object=EntityRef(kind="group", id=gid, name=gname),
                    scope="group",
                    session_id=f"qq:GroupMessage:{gid}",
                    group_id=gid,
                    visibility="group_public",
                    lifecycle="stable_memory",
                    content=f"{gname}记忆",
                    occurred_at="2026-10-01T00:00:00+00:00",
                )
            )
        await store.insert_memory(
            MemoryRecord(
                id="m-u1",
                memory_type="user_preference",
                subject=EntityRef(kind="user", id="u1", name="测试用户甲"),
                object=EntityRef.bot_self("b1"),
                scope="private",
                session_id="qq:FriendMessage:u1",
                visibility="private_pair",
                lifecycle="stable_memory",
                content="私聊记忆",
                occurred_at="2026-10-01T00:00:00+00:00",
            )
        )
        api = PluginPageApi(SimpleNamespace(service=service))

        # 1. Explain before isolating g3: g3 -> g1 is implicit_allow via blacklist default
        fake_req = SimpleNamespace(
            args={"owner_scope": "group", "owner_id": "g3", "reader_scope": "group", "reader_id": "g1"}
        )
        with patch.object(page_api_module, "request", fake_req), patch.object(
            page_api_module, "jsonify", _fake_jsonify
        ):
            exp = await api.acl_explain()
        self.assertEqual(200, exp.status_code)
        self.assertTrue(exp.json["effective_allowed"])
        self.assertEqual("implicit_allow", exp.json["effective_state"])
        self.assertEqual("acl_blacklist_default", exp.json["reason_code"])
        self.assertEqual(4, len(exp.json["steps"]))
        suggested_acts = [a["action"] for a in exp.json.get("suggested_actions", [])]
        self.assertIn("allow", suggested_acts)
        self.assertIn("deny", suggested_acts)

        # 2. Dry-run batch: isolate g3 (whitelist/whitelist + deny g3->u1)
        batch_payload = {
            "dry_run": True,
            "upsert_policies": [
                {
                    "window_scope": "group",
                    "window_id": "g3",
                    "read_mode": "whitelist",
                    "share_mode": "whitelist",
                    "capture_enabled": None,
                    "recall_enabled": None,
                }
            ],
            "upsert_rules": [
                {
                    "owner_scope": "group",
                    "owner_id": "g3",
                    "reader_scope": "private",
                    "reader_id": "u1",
                    "effect": "deny",
                }
            ],
        }
        with patch.object(api, "_json", AsyncMock(return_value=batch_payload)), patch.object(
            page_api_module, "jsonify", _fake_jsonify
        ):
            dry = await api.acl_batch()
        self.assertEqual(200, dry.status_code)
        self.assertTrue(dry.json["dry_run"])
        self.assertFalse(dry.json["applied"])
        self.assertGreaterEqual(dry.json["summary"]["effective_access_changes"], 3)
        # DB untouched by dry_run
        self.assertEqual([], await store.list_acl_policies())
        self.assertEqual([], await store.list_acl_rules(enabled_only=False))

        # 3. Apply batch atomically
        apply_payload = {**batch_payload, "dry_run": False}
        with patch.object(api, "_json", AsyncMock(return_value=apply_payload)), patch.object(
            page_api_module, "jsonify", _fake_jsonify
        ):
            applied = await api.acl_batch()
        self.assertEqual(200, applied.status_code)
        self.assertTrue(applied.json["applied"])
        self.assertEqual(1, len(await store.list_acl_policies()))
        self.assertEqual(1, len(await store.list_acl_rules(enabled_only=False)))
        # Tri-state null preserved!
        pol = await store.get_acl_policy("group", "g3")
        self.assertIsNone(pol["capture_enabled"])
        self.assertIsNone(pol["recall_enabled"])

        # 4. Explain after isolate: g3 -> g1 is now blocked
        with patch.object(page_api_module, "request", fake_req), patch.object(
            page_api_module, "jsonify", _fake_jsonify
        ):
            exp2 = await api.acl_explain()
        self.assertFalse(exp2.json["effective_allowed"])
        self.assertEqual("implicit_deny", exp2.json["effective_state"])

        # 5. Override capture_enabled=False, then delete policy & verify projection immediately resets to None
        await store.upsert_acl_policy(window_scope="group", window_id="g3", capture_enabled=False)
        self.assertFalse(store.get_scope_feature_override_sync("group", "g3")["capture_enabled"])

        del_payload = {"window_scope": "group", "window_id": "g3"}
        with patch.object(api, "_json", AsyncMock(return_value=del_payload)), patch.object(
            page_api_module, "jsonify", _fake_jsonify
        ):
            deleted = await api.acl_policy_delete()
        self.assertEqual(200, deleted.status_code)
        self.assertTrue(deleted.json["deleted"])
        self.assertEqual([], await store.list_acl_policies())
        self.assertIsNone(store.get_scope_feature_override_sync("group", "g3")["capture_enabled"])

    def test_private_to_private_allow_includes_summary_only_conditional_note(self) -> None:
        eval_ctx = build_evaluation_context(
            visibility={"enable_acl_rules": True},
            rules=[
                {
                    "id": "r-p2p",
                    "owner_scope": "private",
                    "owner_id": "u_owner",
                    "reader_scope": "private",
                    "reader_id": "u_reader",
                    "effect": "allow",
                    "enabled": True,
                }
            ],
        )
        verdict = evaluate_window_access("private", "u_owner", "private", "u_reader", eval_ctx)
        self.assertTrue(verdict.effective_allowed)
        self.assertEqual("explicit_allow", verdict.effective_state)
        self.assertIn("长期记忆摘要", verdict.conditional_note)
        self.assertIn("timeline", verdict.conditional_note)
        self.assertIn("召回串味", verdict.conditional_note)
        self.assertIn("timeline", verdict.steps[-1].detail_zh)


if __name__ == "__main__":
    unittest.main()
