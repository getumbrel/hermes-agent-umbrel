#!/usr/bin/env python3
"""Keep a wake a wake once Hermes has summarized the chat it's in.

A wake is a message Hermes writes in the person's place to start a turn of its own: the one that
brings background helpers back (async_delegation_complete), a finished command (process_complete),
a gateway update. Hermes marks it (display_kind) and notes a few facts with it (display_metadata),
so every client draws it as what it is. Summarizing a long chat lost that mark two ways:

1. Saved again unmarked. Each turn, Hermes's gateway hands the agent the chat as it rebuilds it from
   the store (gateway/run.py, _build_gateway_agent_history), and _build_replay_entry rebuilds every
   message without a tool call from a short list of fields that leaves out display_kind and
   display_metadata. A summary in place then saves the messages it keeps again from those copies
   (archive_and_compact), so every one was saved bare: a wake read as the person's own message, and
   the person's messages and the replies lost their notes too (reactions, a group room's
   submission_id). Hermes's TUI path keeps both fields on the agent's copies already.
2. Folded and shown unmarked. When no standalone summary row can keep the turns alternating,
   Hermes folds the summary into the first message it keeps (agent/context_compressor.py,
   _merge_summary_into_tail_row), and that can be the wake. Every display projection of a summary
   carrier dropped the kind unless it was content_refused:
   - agent/compaction_display.py and session_rules/turns.py, project_compaction_message_for_display
     (session.resume's history, the api_server, timeline previews);
   - hermes_cli/web_routers/sessions.py, _project_for_display (GET /api/sessions/{id}/messages).

Either way a client read the wake as the person's own message: Murmur and the Webapp drew the
helpers' raw report as a message the person sent, and Murmur never saw the helpers come back
("2 helpers working" for days). Upstream's own rule (session_rules/turns.py,
split_user_originated_turn) is that a carrier's kind is synthetic unless it's "hidden", the legacy
compaction wrapper, which must not hide a live ask carried inside it.

Three changes:

1. _build_replay_entry: a message keeps its display_kind and display_metadata. Both are in
   PERSISTENCE_ONLY_MESSAGE_FIELDS (agent/message_metadata.py), which every request strips
   (agent/turn_context.py) and the token estimate skips, so neither reaches the model. The agent
   then reads a wake as Hermes's own, as on the TUI path: a wake no longer anchors the kept tail or
   seeds a summary's focus as if the person had asked it. One note goes: `presentation: "user"`, where
   the store has joined a message of Hermes's own (its task list, a change of model) onto one of the
   person's that got no answer (session_rules/turns.py, _merge_consecutive_users). It says the person
   wrote all of it, so a summary would quote Hermes's part as theirs; without it, Hermes tells the two
   apart (session_rules/user_provenance.py, project_human_constituents).
2. Both project_compaction_message_for_display: drop the kind only when it's "hidden".
3. _project_for_display: the same, and a carrier Hermes wrote itself (any kept kind but steer and
   content_refused, which are the person's own words) is given back as what it said, as
   session.resume already gives it: content is the display view too, so a client reading content
   (the Webapp's report under a "helpers finished" notice, Murmur 0.20 and older) never shows the
   summary. The row keeps `_compressed_summary`, so a client still knows a summary was there.

A message already saved bare by a summary before this stays bare; Murmur still reads a helpers-back
or finished-command wake saved so by its words.

Carried until upstream Hermes ships its own fix; then drop this file, its test, and its COPY and
RUN lines in the Dockerfile. Upstream issue: https://github.com/NousResearch/hermes-agent/issues/162701
for the first way (a fix waits in pull request #177593, which leaves a message's other notes out), and pull
request #150727 for the second.
On a Hermes bump, a failed apply here ("anchor not found", or "_build_replay_entry already keeps
display_kind") is the signal to check whether upstream changed or fixed this. Check its release
notes even when this applies cleanly: a fix made elsewhere could leave these lines as they are.
"""

from pathlib import Path
import os


DISPLAY_PATH = Path(os.environ.get("HERMES_COMPACTION_DISPLAY_PATH", "/opt/hermes/agent/compaction_display.py"))
TURNS_PATH = Path(os.environ.get("HERMES_TURNS_PATH", "/opt/hermes/session_rules/turns.py"))
SESSIONS_PATH = Path(os.environ.get("HERMES_SESSIONS_ROUTER_PATH", "/opt/hermes/hermes_cli/web_routers/sessions.py"))
GATEWAY_PATH = Path(os.environ.get("HERMES_GATEWAY_RUN_PATH", "/opt/hermes/gateway/run.py"))

# 1. The gateway's replay of the chat to the agent, whose copies a summary saves again.
REPLAY_ENTRY = "def _build_replay_entry(\n"
REPLAY_KEEPS = """    entry.update(replay_metadata_fields(msg))  # a proactive prune re-persists this view: keep flags and stamp
"""
REPLAY_KEEPS_MARKS = REPLAY_KEEPS + """    # Umbrel (patch-umbrel-folded-wakes.py): and its mark and notes, which a summary saves again from this copy.
    # Neither is ever sent (PERSISTENCE_ONLY_MESSAGE_FIELDS).
    if msg.get("display_kind"):
        entry["display_kind"] = msg["display_kind"]
    if isinstance(msg.get("display_metadata"), dict) and msg["display_metadata"]:
        entry["display_metadata"] = {**msg["display_metadata"], **entry.get("display_metadata", {})}
        # The store can join one of Hermes's own onto a message of the person's: then not all of it is theirs.
        if msg.get(MERGED_TURN_PREFIX) and entry["display_metadata"].get("presentation") == "user":
            del entry["display_metadata"]["presentation"]
"""

# 2. The shared display projection (two copies: one in agent/, one in session_rules/).
DROPS_KIND = """    if projected.get("display_kind") != CONTENT_REFUSED_DISPLAY_KIND:
        projected.pop("display_kind", None)
    return projected
"""
KEEPS_KIND = """    # Umbrel (patch-umbrel-folded-wakes.py): a carrier Hermes wrote itself (a wake, a finished
    # command) stays what it was, as the same row with no summary folded in; only the legacy
    # hidden wrapper drops its kind, so it can't hide a live ask it carries.
    if projected.get("display_kind") == "hidden":
        projected.pop("display_kind", None)
    return projected
"""

# 3. The messages API.
REST_DROPS_KIND = """            projected["display_content"] = display_view.get("content")
            # A refused ask embedded in a carrier keeps its content_refused tag so the reopened
            # transcript still renders the greyed refused block (#149708 review).
            if projected.get("display_kind") != CONTENT_REFUSED_DISPLAY_KIND:
                projected.pop("display_kind", None)
"""
REST_KEEPS_KIND = """            projected["display_content"] = display_view.get("content")
            # A refused ask embedded in a carrier keeps its content_refused tag so the reopened
            # transcript still renders the greyed refused block (#149708 review).
            # Umbrel (patch-umbrel-folded-wakes.py): so does a carrier Hermes wrote itself (a wake,
            # a finished command), given back as what it said, as session.resume gives it; only
            # the legacy hidden wrapper drops its kind. `_compressed_summary` still marks the row.
            kind = projected.get("display_kind")
            if kind == "hidden":
                projected.pop("display_kind", None)
            elif kind and kind not in (CONTENT_REFUSED_DISPLAY_KIND, STEER_DISPLAY_KIND):
                projected["content"] = display_view.get("content")
"""


def replace_once(text: str, old: str, new: str, what: str) -> str:
    if new in text:
        raise RuntimeError(f"{what} already applied")
    if text.count(old) != 1:
        raise RuntimeError(f"Expected upstream {what} anchor not found exactly once")
    return text.replace(old, new)


def main() -> None:
    text = GATEWAY_PATH.read_text(encoding="utf-8")
    start = text.find(REPLAY_ENTRY)
    replay = text[start:text.find("\ndef ", start + 1)] if start >= 0 else ""
    if REPLAY_KEEPS not in replay:
        raise RuntimeError("Expected upstream gateway replay marks anchor not found in _build_replay_entry")
    if "display_kind" in replay and REPLAY_KEEPS_MARKS not in replay:
        raise RuntimeError("_build_replay_entry already keeps display_kind: check whether upstream fixed this")
    GATEWAY_PATH.write_text(replace_once(text, REPLAY_KEEPS, REPLAY_KEEPS_MARKS, "gateway replay marks"), encoding="utf-8")

    for path, what in ((DISPLAY_PATH, "compaction_display carrier kind"), (TURNS_PATH, "session_rules carrier kind")):
        text = path.read_text(encoding="utf-8")
        path.write_text(replace_once(text, DROPS_KIND, KEEPS_KIND, what), encoding="utf-8")

    text = SESSIONS_PATH.read_text(encoding="utf-8")
    text = replace_once(text, REST_DROPS_KIND, REST_KEEPS_KIND, "messages API carrier kind")
    SESSIONS_PATH.write_text(text, encoding="utf-8")


if __name__ == "__main__":
    main()
