"""A wake is still the wake it was once Hermes has summarized its chat, wherever the chat is read back.

Runs on the patched image's Python, like the plugin suite: Hermes's real store and display
projections, on copies and carriers built the way agent/context_compressor.py keeps a message and
folds a summary into the first one it keeps. A developer environment without Hermes skips these.
"""

import importlib.util
import tempfile
import unittest
import warnings
from pathlib import Path

if importlib.util.find_spec("hermes_cli") is not None:
    from agent import compaction_display
    from agent.message_metadata import PERSISTENCE_ONLY_MESSAGE_FIELDS
    from gateway.run import _build_gateway_agent_history
    from persistence.sqlite.conversation._store.messages import archive_and_compact
    from hermes_cli.web_routers.sessions import _project_for_display
    from persistence.conversation.messages import TranscriptRead, TranscriptView
    from session_rules import turns
    from session_rules.turns import (
        COMPRESSED_SUMMARY_METADATA_KEY, SUMMARY_PREFIX, _MERGED_PRIOR_CONTEXT_HEADER, _MERGED_SUMMARY_DELIMITER,
        _SUMMARY_END_MARKER)
else:
    turns = None

REPORT = (
    "[ASYNC DELEGATION BATCH COMPLETE — deleg_1]\n"
    "A background fan-out unit you dispatched earlier — 1 subagent(s) — has finished; its consolidated results are below.\n\n"
    "--- ✓ TASK 1/1: Read the reviews  (status=completed, api_calls=3, 40.0s) ---\n"
    "Mostly glowing."
)
NOTES = {"display_text": "Subagent Task Completed: Read the reviews", "delegation_id": "deleg_1"}
YOURS = {"gateway_input_owner": "o", "submission_id": "hosted:1", "presentation": "user",
         "reactions": [{"emoji": "👍", "author": "user"}]}
LOVED = {"reactions": [{"emoji": "❤️", "author": "user"}]}


def carrier(shown, **extra):
    """The first message kept after a summary, with the summary folded in ahead of it."""
    return {
        "id": 9,
        "role": "user",
        "content": f"{SUMMARY_PREFIX}\n## Goal\nDinner\n\n{_SUMMARY_END_MARKER}\n\n{shown}",
        COMPRESSED_SUMMARY_METADATA_KEY: True,
        **extra,
    }


def fold(kept, leading=True):
    """*kept* with the summary folded in, as agent/context_compressor.py's _merge_summary_into_tail_row does it:
    ahead of it, or after it behind the delimiter."""
    summary = f"{SUMMARY_PREFIX}\n## Goal\nDinner\n\n{_SUMMARY_END_MARKER}"
    words = kept["content"]
    content = (f"{summary}\n\n{words}" if leading
               else f"{_MERGED_PRIOR_CONTEXT_HEADER}\n{words}\n\n{_MERGED_SUMMARY_DELIMITER}\n\n{summary}")
    return {**kept, "content": content, COMPRESSED_SUMMARY_METADATA_KEY: True}


@unittest.skipIf(turns is None, "Requires the Hermes image")
class FoldedWakes(unittest.TestCase):
    def test_both_projections_keep_a_wake_a_wake(self):
        wake = carrier(REPORT, display_kind="async_delegation_complete", display_metadata=NOTES)
        for project in (compaction_display.project_compaction_message_for_display,
                        turns.project_compaction_message_for_display):
            shown = project(wake)
            self.assertEqual(shown["display_kind"], "async_delegation_complete")
            self.assertEqual(shown["content"], REPORT)

    def test_every_kind_hermes_writes_stays(self):
        for kind in ("process_complete", "internal_notification", "auto_continue", "model_switch", "content_refused"):
            shown = compaction_display.project_compaction_message_for_display(carrier("A note", display_kind=kind))
            self.assertEqual(shown["display_kind"], kind)

    def test_the_legacy_hidden_wrapper_still_shows_the_ask_it_carries(self):
        for project in (compaction_display.project_compaction_message_for_display,
                        turns.project_compaction_message_for_display):
            shown = project(carrier("Book it", display_kind="hidden"))
            self.assertEqual(shown["content"], "Book it")
            self.assertNotIn("display_kind", shown)

    def test_the_messages_api_gives_a_wake_back_as_what_it_said(self):
        [row] = _project_for_display([carrier(REPORT, display_kind="async_delegation_complete", display_metadata=NOTES)])
        self.assertEqual(row["display_kind"], "async_delegation_complete")
        self.assertEqual(row["content"], REPORT)
        self.assertEqual(row["display_content"], REPORT)
        self.assertEqual(row["display_metadata"], NOTES)
        # Still marked as where the chat was summarized.
        self.assertIs(row[COMPRESSED_SUMMARY_METADATA_KEY], True)

    def test_the_messages_api_leaves_the_persons_own_words_as_they_were(self):
        # Yours: the whole message kept, shown without the summary.
        yours = carrier("Book it")
        [row] = _project_for_display([yours])
        self.assertEqual((row["content"], row["display_content"]), (yours["content"], "Book it"))
        self.assertNotIn("display_kind", row)
        # Sent mid-reply, or refused: yours too, kept whole and marked as before.
        for kind in ("steer", "content_refused"):
            message = carrier("Book it", display_kind=kind)
            [row] = _project_for_display([message])
            self.assertEqual((row["content"], row.get("display_kind")), (message["content"], kind))
        # The legacy hidden wrapper: the ask it carries, unmarked.
        message = carrier("Book it", display_kind="hidden")
        [row] = _project_for_display([message])
        self.assertEqual((row["content"], row["display_content"]), (message["content"], "Book it"))
        self.assertNotIn("display_kind", row)

    def test_a_wake_without_a_summary_is_untouched(self):
        wake = {"id": 9, "role": "user", "content": REPORT, "display_kind": "async_delegation_complete",
                "display_metadata": NOTES}
        [row] = _project_for_display([wake])
        self.assertEqual((row["display_kind"], row["content"]), ("async_delegation_complete", REPORT))
        self.assertNotIn("display_content", row)


@unittest.skipIf(turns is None, "Requires the Hermes image")
class GatewayPath(unittest.TestCase):
    """A chat run through Hermes's gateway: each turn the agent gets the chat as the gateway replays it from the
    store, and a summary saves the messages it keeps again from those copies."""

    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            from hermes_state import SessionDB
            self.db = SessionDB(db_path=Path(self.home.name) / "state.db")
        self.db.create_session("chat", source="api_server")
        self.db.append_message("chat", "user", "Old ask")
        self.db.append_message("chat", "assistant", "Old answer")
        self.db.append_message("chat", "user", "Hello", display_metadata=YOURS)
        self.db.append_message("chat", "assistant", "Hi", display_metadata=LOVED)

    def tearDown(self):
        self.db.close()
        self.home.cleanup()

    def replayed(self):
        """The chat as the gateway hands it to the agent (gateway/run_turn_runner.py, _load_turn_history)."""
        history, _ = _build_gateway_agent_history(self.db.get_messages_as_conversation("chat", repair_alternation=True))
        return history

    def summarized(self, kept):
        """The chat once Hermes has summarized it in place and kept *kept*, as the messages API gives it back."""
        summary = {"role": "assistant", "content": f"{SUMMARY_PREFIX}\n## Goal\nDinner", COMPRESSED_SUMMARY_METADATA_KEY: True}
        archive_and_compact(self.db._store._store.holder(), "chat", [summary, *kept])
        # As GET /api/sessions/{id}/messages?include_compacted=true reads it (hermes_cli/web_routers/sessions.py).
        page = self.db._store.messages.read_transcript_page(
            "chat", TranscriptRead(view=TranscriptView.DISPLAY, limit=500, include_lineage=True))
        return _project_for_display([row.as_wire_row() for row in page.rows])

    def test_the_agent_gets_the_marks_and_never_sends_them(self):
        self.db.append_message("chat", "user", REPORT, display_kind="async_delegation_complete", display_metadata=NOTES)
        wake = self.replayed()[-1]
        self.assertEqual((wake["display_kind"], wake["display_metadata"]), ("async_delegation_complete", NOTES))
        # Never on the wire: every request strips these (agent/turn_context.py), and the estimate skips them.
        self.assertLessEqual({"display_kind", "display_metadata"}, PERSISTENCE_ONLY_MESSAGE_FIELDS)

    def test_a_wake_kept_by_a_summary_keeps_its_mark(self):
        self.db.append_message("chat", "user", REPORT, display_kind="async_delegation_complete", display_metadata=NOTES)
        self.db.append_message("chat", "assistant", "Noted")
        rows = self.summarized(self.replayed()[2:])
        [wake] = [r for r in rows if r["content"] == REPORT]
        self.assertEqual((wake.get("display_kind"), wake.get("display_metadata")), ("async_delegation_complete", NOTES))

    def test_a_wake_the_summary_was_folded_into_shows_as_the_wake(self):
        self.db.append_message("chat", "user", REPORT, display_kind="async_delegation_complete", display_metadata=NOTES)
        self.db.append_message("chat", "assistant", "Noted")
        wake, noted = self.replayed()[-2:]
        rows = self.summarized([fold(wake), noted])
        [row] = [r for r in rows if r.get(COMPRESSED_SUMMARY_METADATA_KEY) and r["role"] == "user"]
        self.assertEqual((row.get("display_kind"), row["content"], row.get("display_metadata")),
                         ("async_delegation_complete", REPORT, NOTES))

    def test_the_persons_messages_and_the_replies_keep_their_notes(self):
        # Reactions, and the task a message belongs to in a group room (submission_id).
        rows = {r["content"]: r for r in self.summarized(self.replayed()[2:])}
        self.assertEqual((rows["Hello"].get("display_metadata"), rows["Hi"].get("display_metadata")), (YOURS, LOVED))
        self.assertIsNone(rows["Hello"].get("display_kind"))

    def test_the_persons_message_after_an_unanswered_wake_stays_theirs(self):
        # Hermes keeps the two apart (session_rules/user_provenance.py, can_fold_user_sources), so each keeps
        # its own mark, or none: a summary folded into what the person sent must not make it Hermes's.
        self.db.append_message("chat", "user", REPORT, display_kind="async_delegation_complete", display_metadata=NOTES)
        self.db.append_message("chat", "user", "Book it")
        wake, theirs = self.replayed()[-2:]
        self.assertEqual((wake["content"], wake.get("display_kind")), (REPORT, "async_delegation_complete"))
        self.assertEqual((theirs["content"], theirs.get("display_kind")), ("Book it", None))
        for leading in (True, False):
            with self.subTest(leading=leading):
                rows = self.summarized([fold(theirs, leading)])
                [row] = [r for r in rows if r.get(COMPRESSED_SUMMARY_METADATA_KEY) and r["role"] == "user"]
                self.assertIsNone(row.get("display_kind"))
                self.assertEqual(row["display_content"], "Book it")

    def test_what_hermes_adds_to_an_unanswered_message_is_never_the_persons(self):
        # The store gives the two back as one (session_rules/turns.py, _merge_consecutive_users). Hermes tells them
        # apart again, unless a note says the person wrote it all.
        notes = {key: value for key, value in YOURS.items() if key != "presentation"}
        for added, mark in ((f"{turns.TODO_INJECTION_HEADER}\n- [>] 1. Book the train (in_progress)", None),
                            ("[System: The active model for this chat has changed to big. Use it.]", "model_switch")):
            with self.subTest(added=added):
                self.db.append_message("chat", "user", "Book it", display_metadata=YOURS)
                self.db.append_message("chat", "user", added, display_kind=mark)
                self.db.append_message("chat", "assistant", "Booked")
                joined = self.replayed()[-2]
                self.assertEqual(joined["content"], f"Book it\n\n{added}")
                self.assertEqual(turns.extract_human_user_text(joined), "Book it")
                self.assertEqual(joined["display_metadata"], notes)

    def test_a_message_whose_words_changed_stays_as_it_is(self):
        self.db.append_message("chat", "user", REPORT, display_kind="async_delegation_complete", display_metadata=NOTES)
        uid = self.replayed()[-1]["message_uid"]
        rows = self.summarized([{"role": "user", "content": "Something else", "message_uid": uid}])
        [row] = [r for r in rows if r["content"] == "Something else"]
        self.assertIsNone(row.get("display_kind"))


if __name__ == "__main__":
    unittest.main()
