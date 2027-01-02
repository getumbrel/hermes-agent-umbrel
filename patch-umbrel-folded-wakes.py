#!/usr/bin/env python3
"""Keep a wake a wake once Hermes has folded a summary of its chat into it.

A wake is a message Hermes writes in the person's place to start a turn of its own: the one that
brings background helpers back (async_delegation_complete), a finished command (process_complete),
a gateway update. Hermes marks it (display_kind) and notes a few facts with it (display_metadata),
so every client draws it as what it is.

When no standalone summary row can keep the turns alternating, Hermes folds the summary of a long
chat into the first message it keeps (agent/compaction/context_compressor.py,
_merge_summary_into_tail_row), and that can be the wake. Every display projection of a summary
carrier then drops the kind unless it is content_refused:
- session_rules/turns.py, project_compaction_message_for_display (session.resume's history, the
  api_server, timeline previews);
- hermes_cli/web_routers/sessions.py, _project_for_display (GET /api/sessions/{id}/messages).

A client then reads the wake as the person's own message: Murmur and the Webapp drew the helpers'
raw report as a message the person sent, and Murmur never saw the helpers come back ("2 helpers
working" for days). Upstream's own rule (session_rules/turns.py, split_user_originated_turn) is that
a carrier's kind is synthetic unless it's "hidden", the legacy compaction wrapper, which must not
hide a live ask carried inside it.

Three changes:

1. project_compaction_message_for_display: drop the kind only when it's "hidden".
2. _project_for_display: the same, and a carrier Hermes wrote itself (any kept kind but steer and
   content_refused, which are the person's own words) is given back as what it said, as
   session.resume already gives it: content is the display view too, so a client reading content
   (the Webapp's report under a "helpers finished" notice, Murmur 0.20 and older) never shows the
   summary. The row keeps `_compressed_summary`, so a client still knows a summary was there.
3. gateway/run.py, _build_replay_entry, which rebuilds each message for the agent: since Hermes
   1.1.3 it keeps a message's mark and notes, and a summary saves them again from there (this patch
   did that before). One of them goes: `presentation: "user"`, where the store has joined a message
   of Hermes's own (its task list, a change of model) onto one of the person's that got no answer
   (session_rules/turns.py, _merge_consecutive_users). It says the person wrote all of it, so a
   summary would quote Hermes's part as theirs; without it, Hermes tells the two apart
   (session_rules/user_provenance.py, project_human_constituents).

Carried until upstream Hermes ships its own fix; then drop this file, its test, and its COPY and
RUN lines in the Dockerfile. Upstream pull request: https://github.com/NousResearch/hermes-agent/pull/150727
On a Hermes bump, a failed apply here ("anchor not found") is the signal to check whether upstream
changed or fixed this. Check its release notes even when this applies cleanly: a fix made elsewhere
could leave these lines as they are.
"""

from pathlib import Path
import os


TURNS_PATH = Path(os.environ.get("HERMES_TURNS_PATH", "/opt/hermes/session_rules/turns.py"))
SESSIONS_PATH = Path(os.environ.get("HERMES_SESSIONS_ROUTER_PATH", "/opt/hermes/hermes_cli/web_routers/sessions.py"))
GATEWAY_PATH = Path(os.environ.get("HERMES_GATEWAY_RUN_PATH", "/opt/hermes/gateway/run.py"))

# 1. The shared display projection (agent/compaction/ui/display.py has it from here).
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

# 2. The messages API.
REST_DROPS_KIND = """            projected["display_content"] = (sent or display_view).get("content")
            # A refused ask embedded in a carrier keeps its content_refused tag so the reopened
            # transcript still renders the greyed refused block (#149708 review).
            if projected.get("display_kind") != CONTENT_REFUSED_DISPLAY_KIND:
                projected.pop("display_kind", None)
"""
REST_KEEPS_KIND = """            projected["display_content"] = (sent or display_view).get("content")
            # A refused ask embedded in a carrier keeps its content_refused tag so the reopened
            # transcript still renders the greyed refused block (#149708 review).
            # Umbrel (patch-umbrel-folded-wakes.py): so does a carrier Hermes wrote itself (a wake,
            # a finished command), given back as what it said, as session.resume gives it; only
            # the legacy hidden wrapper drops its kind. `_compressed_summary` still marks the row.
            kind = projected.get("display_kind")
            if kind == "hidden":
                projected.pop("display_kind", None)
            elif kind and kind not in (CONTENT_REFUSED_DISPLAY_KIND, STEER_DISPLAY_KIND):
                projected["content"] = projected["display_content"]
"""

# 3. The gateway's replay of the chat to the agent, whose copies a summary saves again.
REPLAYS_MARKS = """    entry.update(replayed_display_fields(msg))  # a prune or compaction re-persists this view: keep flags and stamp
"""
REPLAYS_JOINED_MARKS = REPLAYS_MARKS + """    # Umbrel (patch-umbrel-folded-wakes.py): the store can join a message of Hermes's own onto one of the
    # person's: then not all of it is theirs.
    if msg.get(MERGED_TURN_PREFIX) and (entry.get("display_metadata") or {}).get("presentation") == "user":
        entry["display_metadata"] = {k: v for k, v in entry["display_metadata"].items() if k != "presentation"}
"""


def replace_once(path: Path, old: str, new: str, what: str) -> None:
    text = path.read_text(encoding="utf-8")
    if new in text:
        raise RuntimeError(f"{what} already applied")
    if text.count(old) != 1:
        raise RuntimeError(f"Expected upstream {what} anchor not found exactly once")
    path.write_text(text.replace(old, new), encoding="utf-8")


def main() -> None:
    replace_once(TURNS_PATH, DROPS_KIND, KEEPS_KIND, "carrier kind")
    replace_once(SESSIONS_PATH, REST_DROPS_KIND, REST_KEEPS_KIND, "messages API carrier kind")
    replace_once(GATEWAY_PATH, REPLAYS_MARKS, REPLAYS_JOINED_MARKS, "gateway replay marks")


if __name__ == "__main__":
    main()
