"""Synthetic regressions for deterministic native-chat link labels."""

from dataclasses import replace
from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest

import support  # noqa: F401
from codex_chat_worker.config import Config
from codex_chat_worker.models import WorkerError
from codex_chat_worker.provider_http import ProviderHTTPError
from codex_chat_worker.ringcentral import RingCentralAdapter
from codex_chat_worker.ringcentral_session import (
    NAME_FAILURE_TTL, NAME_LOOKUP_LIMIT, NAME_TTL, RingCentralSessionAdapter,
)
from codex_chat_worker.security import SecretGuard
from codex_chat_worker.session import SessionInbox
from codex_chat_worker.store import Store


def post(pid="source", sender="peer", created=900, **extra):
    return dict(id=pid, chatId="chat", creatorId=sender, text="Synthetic message",
                creationTime=datetime.fromtimestamp(created, timezone.utc).isoformat(), **extra)


class ChatNameTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.now = 1000.0
        self.cfg = Config(own_user_id="own", conversation_ids=("chat",), mode="draft",
                          state_dir=Path(self.temp.name) / "state",
                          session_thread_id="00000000-0000-4000-8000-000000000001")
        self.guard = SecretGuard(["synthetic-private-value"])
        self.store = Store(self.cfg.state_dir)
        self.addCleanup(self.store.close)
        self.metadata = dict(id="chat", type="Team", name="Example Team")
        self.people = {"peer": "Example Peer", "own": "Example Worker"}
        self.history = []
        self.calls = []
        self.adapter = self.make_adapter()
        self.source = self.adapter.normalize(post())

    def make_adapter(self):
        adapter = RingCentralSessionAdapter(RingCentralAdapter(self.cfg, self.guard),
                                            store=self.store, clock=lambda: self.now)
        adapter.chat.api = self.api
        return adapter

    def api(self, method, path):
        self.calls.append((method, path))
        self.assertEqual(method, "GET", "rendering must be read-only")
        if path == "/team-messaging/v1/chats/chat":
            if isinstance(self.metadata, Exception):
                raise self.metadata
            return self.metadata
        if path.startswith("/team-messaging/v1/persons/"):
            identifier = path.rsplit("/", 1)[-1]
            name = self.people.get(identifier, "Member " + identifier)
            if isinstance(name, Exception):
                raise name
            return dict(id=identifier, firstName=name, lastName="")
        if path.startswith("/team-messaging/v1/chats/chat/"):
            return dict(records=self.history, navigation={})
        self.fail("unexpected synthetic API route")

    def cached(self, key):
        return json.loads(self.store.meta(key, "null"))

    def test_passive_receipt_uses_plain_names_and_no_history(self):
        self.metadata["name"] = "Example & Evaluations SDET"
        self.people["peer"] = "Example & [Peer]"
        self.source["text"] = "Hello ![:Person](peer) <img src=x>"
        rendered = self.adapter.render_receipt(self.source)
        self.assertEqual(rendered["chat_name"], "Example & Evaluations SDET")
        self.assertEqual(rendered["sender_name"], "Example & [Peer]")
        self.assertEqual(rendered["text"], "Hello @Example & [Peer] <img src=x>")
        self.assertFalse(any("/posts" in path for _, path in self.calls))

    def persist(self, key, entry):
        with self.store.db:
            self.store.set_meta(key, json.dumps(entry))
        self.adapter.name_cache.clear()

    def unnamed(self, kind="Direct", members=("own", "peer")):
        self.metadata = dict(id="chat", type=kind, name="",
                             members=[{"id": member} for member in members])

    def test_named_team_metadata_shared_by_mentions_context_restart_and_ttl(self):
        warnings = set()
        self.assertEqual(self.adapter._name("Team", "chat", warnings), "Example Team")
        result = self.adapter.context(self.source)
        self.assertEqual(result["chat_link_markdown"], "[Example Team](rcapp://l/messages/chat)")
        self.assertEqual(result["scope"], "chat")
        self.adapter = self.make_adapter()
        self.metadata["name"] = "Updated Team"
        self.assertEqual(self.adapter.context(self.source)["conversation_name"], "Example Team")
        self.assertEqual(sum(path.endswith("/chats/chat") for _, path in self.calls), 1)
        self.now += NAME_TTL + 1
        self.assertEqual(self.adapter.context(self.source)["conversation_name"], "Updated Team")
        self.assertEqual(sum(path.endswith("/chats/chat") for _, path in self.calls), 2)

    def test_unnamed_direct_group_and_personal_use_member_names(self):
        for kind in ("Direct", "Group", "Personal"):
            with self.subTest(kind=kind):
                self.unnamed(kind)
                self.persist("session.name.Team.chat", {})
                result = self.adapter.context(self.source)
                self.assertEqual(result["conversation_name"], "Example Worker — Example Peer")
                self.assertIn("Example Worker — Example Peer", result["context_summary"])
                self.assertEqual(result["scope"], "direct_chat" if kind == "Direct" else "chat")
                self.assertNotIn("conversation_name_incomplete", result["warnings"])

    def test_legacy_title_only_cache_is_refreshed(self):
        self.unnamed()
        self.persist("session.name.Team.chat", dict(name="Stale", failed=False, expires_at=self.now + 60))
        self.assertEqual(self.adapter.context(self.source)["scope"], "direct_chat")
        self.assertEqual(self.cached("session.name.Team.chat")["chat_type"], "direct")

    def test_metadata_failure_does_not_block_history_and_diagnostics_survive_cache(self):
        self.metadata = ProviderHTTPError(403, "get_chat_info", "CHT-012")
        self.history = [post("prior", created=899)]
        for _ in range(2):
            result = self.adapter.context(self.source)
            self.assertEqual(result["returned_messages"], 1)
            self.assertEqual(result["messages"][0]["message_id"], "prior")
            self.assertEqual(result["conversation_name"], "Chat chat")
            self.assertIn("team_lookup_failed", result["warnings"])
            self.assertEqual(result["request_errors"][0]["reason"], "team_membership_required")
            self.adapter = self.make_adapter()
        self.assertEqual(sum(path.endswith("/chats/chat") for _, path in self.calls), 1)
        self.now += NAME_FAILURE_TTL + 1
        self.metadata = dict(id="chat", type="Team", name="Recovered Team")
        self.assertEqual(self.adapter.context(self.source)["conversation_name"], "Recovered Team")

    def test_member_ids_are_deduplicated_validated_and_bounded(self):
        self.unnamed(members=("own", "own", "peer", "../escape", ".", ".."))
        self.metadata["members"].extend([{}, {"id": 7}, None])
        result = self.adapter.context(self.source)
        self.assertEqual(result["conversation_name"], "Example Worker — Example Peer")
        self.assertEqual(self.cached("session.name.Team.chat")["members"], ["own", "peer"])
        self.assertIn("conversation_name_incomplete", result["warnings"])
        self.assertFalse(any("escape" in path for _, path in self.calls))

    def test_missing_members_and_failed_person_have_visible_fallbacks(self):
        self.unnamed(members=())
        result = self.adapter.context(self.source)
        self.assertEqual(result["conversation_name"], "Chat chat")
        self.assertIn("conversation_name_incomplete", result["warnings"])
        self.unnamed()
        self.persist("session.name.Team.chat", {})
        self.persist("session.name.Person.peer", {})
        self.people["peer"] = WorkerError("provider_http_404")
        result = self.adapter.context(self.source)
        self.assertEqual(result["conversation_name"], "Example Worker — Person peer")
        self.assertIn("person_lookup_failed", result["warnings"])
        self.assertIn("conversation_name_incomplete", result["warnings"])

    def test_metadata_identity_mismatch_uses_no_unverified_title(self):
        self.metadata = dict(id="other", type="Direct", name="Wrong chat")
        result = self.adapter.context(self.source)
        self.assertEqual(result["conversation_name"], "Chat chat")
        self.assertEqual(result["scope"], "chat")
        self.assertIn("provider_conversation_mismatch", result["warnings"])

    def test_named_chat_skips_member_lookups(self):
        self.metadata.update(type="Direct", members=[{"id": "extra"}])
        self.adapter.names["peer"] = "Known Peer"
        self.adapter.context(self.source)
        self.assertFalse(any("/persons/" in path for _, path in self.calls))

    def test_configuration_precedence_and_person_overrides_apply_with_cached_metadata(self):
        self.unnamed()
        self.adapter.context(self.source)
        self.adapter.cfg = replace(self.cfg, session_conversation_names={"chat": "Configured Chat"})
        self.assertEqual(self.adapter.context(self.source)["conversation_name"], "Configured Chat")
        self.adapter.cfg = self.cfg
        self.adapter.names["peer"] = "Renamed Peer"
        self.assertEqual(self.adapter.context(self.source)["conversation_name"], "Example Worker — Renamed Peer")
        self.assertEqual(sum(path.endswith("/chats/chat") for _, path in self.calls), 1)

    def test_configured_title_still_loads_scope_without_looking_up_members(self):
        self.unnamed()
        self.adapter.cfg = replace(self.cfg, session_conversation_names={"chat": "Configured Chat"})
        self.adapter.names["peer"] = "Known Peer"
        result = self.adapter.context(self.source)
        self.assertEqual(result["scope"], "direct_chat")
        self.assertFalse(any("/persons/" in path for _, path in self.calls))

    def test_names_are_plain_in_cache_redacted_and_escaped_once(self):
        self.unnamed(members=("peer",))
        self.people["peer"] = "A & B [click](rcapp://evil) <script>\nsynthetic-private-value"
        result = self.adapter.context(self.source)
        self.assertIn("A &amp; B \\[click\\]\\(rcapp://evil\\) &lt;script&gt;", result["conversation_name"])
        self.assertNotIn("&amp;amp;", result["chat_link_markdown"])
        self.assertNotIn("&amp;amp;", result["context_markdown"])
        self.assertNotIn("synthetic-private-value", json.dumps(result))
        self.assertNotIn("\n", result["conversation_name"])
        self.assertIn("A & B [click]", self.cached("session.name.Person.peer")["name"])

    def test_member_source_and_history_metadata_share_total_lookup_budget(self):
        self.unnamed(members=tuple("p" + str(i) for i in range(NAME_LOOKUP_LIMIT + 4)))
        self.history = [dict(post("prior", sender="history-peer", created=899),
                             text="![:Person](mentioned-peer)")]
        result = self.adapter.context(self.source)
        metadata_calls = [path for _, path in self.calls if "/posts" not in path]
        self.assertEqual(len(metadata_calls), NAME_LOOKUP_LIMIT)
        self.assertIn("name_lookup_limit", result["warnings"])
        self.assertIn("conversation_name_incomplete", result["warnings"])
        self.assertIsNone(self.cached("session.name.Person.p31"))
        self.assertIsNone(self.cached("session.name.Person.peer"))
        self.adapter = self.make_adapter()
        result = self.adapter.context(self.source)
        self.assertIsNotNone(self.cached("session.name.Person.p31"))
        self.assertEqual(result["source"]["sender_name"], "Example Peer")

    def test_rate_limit_cooldown_is_shared_across_restarts(self):
        self.metadata = ProviderHTTPError(429, "get_chat_info", retry_at=self.now + 60)
        self.adapter.context(self.source)
        self.adapter = self.make_adapter()
        warnings = set()
        self.assertEqual(self.adapter._person_name("new-peer", warnings), "Person new-peer")
        self.assertIn("name_lookup_rate_limited", warnings)
        self.assertIsNone(self.cached("session.name.Person.new-peer"))
        self.now += NAME_FAILURE_TTL + 1
        self.assertEqual(self.adapter._person_name("new-peer", set()), "Member new-peer")

    def test_unknown_chat_type_keeps_thread_isolation(self):
        self.metadata["type"] = "UnverifiedType"
        self.history = [post("visible", created=899), post("reply", created=898, threadId="other")]
        result = self.adapter.context(self.source)
        self.assertEqual(result["scope"], "chat")
        self.assertEqual([p["message_id"] for p in result["messages"]], ["visible"])
        self.history = [post("visible", created=899, threadId="selected"),
                        post("reply", created=898, threadId="other")]
        source = dict(self.source, thread_id="selected", parent_post_id="source")
        result = self.adapter.context(source)
        self.assertEqual(result["scope"], "thread")
        self.assertEqual([p["message_id"] for p in result["messages"]], ["visible"])

    def test_corrupt_persisted_metadata_is_refreshed(self):
        self.adapter.context(self.source)
        valid = self.cached("session.name.Team.chat")
        corruptions = [dict(chat_type=[]), dict(members=[".."]), dict(members=["peer", "peer"]),
                       dict(members_incomplete="false"), dict(error="private arbitrary text"),
                       dict(request_error={"unexpected": "value"}), dict(expires_at=float("nan"))]
        detail = ProviderHTTPError(403, "get_chat_info", "CHT-012").details()
        for field, value in (("http_status", True), ("request", "get_arbitrary"),
                             ("provider_code", "<invalid>"), ("retry_at", float("inf")),
                             ("reason", []), ("deferred", 1)):
            corruptions.append(dict(request_error={**detail, field: value}))
        for fields in corruptions:
            with self.subTest(fields=fields):
                self.persist("session.name.Team.chat", {**valid, **fields})
                before = len(self.calls)
                self.assertEqual(self.adapter.context(self.source)["conversation_name"], "Example Team")
                self.assertTrue(any(path.endswith("/chats/chat") for _, path in self.calls[before:]))

    def test_rendering_preserves_local_source_and_does_not_create_publication_drafts(self):
        inbox = SessionInbox(self.cfg, self.store, self.guard, ("example-python",), clock=lambda: 100)
        source = self.adapter.normalize(dict(post(), text="Hi ![:Person](peer)"))
        self.assertTrue(inbox.accept(source))
        before = self.store.db.execute("SELECT source FROM session_inbox").fetchone()[0]
        self.adapter.context(source)
        after = self.store.db.execute("SELECT source FROM session_inbox").fetchone()[0]
        self.assertEqual(before, after)
        self.assertIn("![:Person](peer)", after)
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM drafts").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
