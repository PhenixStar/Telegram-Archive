"""The What changed panel pages with the row cursor, narrows to one chat, and
draws the media_replaced and reaction kinds (static checks of index.html)."""

import re
from pathlib import Path

INDEX_HTML = Path(__file__).resolve().parents[1] / "src" / "web" / "templates" / "index.html"


def _fetch_changes_body() -> str:
    html = INDEX_HTML.read_text()
    start = html.index("const fetchChanges = async (before) => {")
    return html[start : html.index("const openChangesFeed", start)]


def test_load_older_sends_the_row_cursor_not_the_date():
    body = _fetch_changes_body()
    assert "params.set('cursor', before)" in body
    assert "params.set('before'" not in body
    assert "data.next_cursor" in body


def test_the_feed_forwards_the_chat_and_the_reactions_opt_in():
    body = _fetch_changes_body()
    assert "params.set('chat_id', String(changesChat.value.chat_id))" in body
    assert "params.set('reactions', 'true')" in body


def test_a_superseded_response_is_dropped():
    body = _fetch_changes_body()
    assert body.count("seq !== changesRequestSeq") >= 2


def test_the_panel_has_the_chat_chip_and_every_kind():
    html = INDEX_HTML.read_text()
    panel = html[html.index("<!-- What Changed feed") : html.index("<!-- Export with date range modal -->")]
    assert '@click="toggleChangesChat"' in panel
    assert 'v-model="changesReactions"' in panel
    assert "change.kind === 'media_replaced'" in panel
    assert "change.kind === 'reaction'" in panel
    # Cards are keyed by their cursor, unique per row even at one timestamp.
    assert re.search(r':key="change\.cursor \|\|', panel)
