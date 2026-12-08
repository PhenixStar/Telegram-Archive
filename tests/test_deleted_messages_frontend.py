"""Deleted messages in the viewer: the folded pill, the opened head, the "Deleted only" list,
and the chat name that opens the profile panel.

The template checks pin where each piece is drawn; the node check runs the real helper block
lifted out of the template, so it pins the fold logic and the time the pill shows.
"""

import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from frontend_node_harness import ENGLISH_T

from src.web import dependencies as deps
from src.web.dependencies import UserContext
from src.web.routes_chat import get_messages

INDEX_HTML = Path(__file__).resolve().parents[1] / "src" / "web" / "templates" / "index.html"
HTML = INDEX_HTML.read_text(encoding="utf-8")
NODE = shutil.which("node")

BLOCK_START = "                // ---- Deleted messages: fold, open, and the \"Deleted only\" list ----"
BLOCK_END = "                const scrollToMessage = (msgId) => {"


def _block() -> str:
    start = HTML.index(BLOCK_START)
    return HTML[start : HTML.index(BLOCK_END, start)]


def _run(program: str) -> None:
    if not NODE:
        pytest.skip("node is required to run the viewer helpers")
    prelude = """
"use strict";
const assert = require('node:assert/strict');
const ref = v => ({ value: v });
const computed = fn => ({ get value() { return fn(); } });
const nextTick = async fn => { if (fn) fn(); };
const moment = { utc: d => { const m = new Date(d.endsWith('Z') ? d : d + 'Z'); return { tz: () => ({
    isValid: () => !isNaN(m), isSame: (o, unit) => m.toISOString().slice(0, unit === 'day' ? 10 : 4) === o.d.toISOString().slice(0, unit === 'day' ? 10 : 4),
    format: f => f === 'HH:mm' ? m.toISOString().slice(11, 16) : f, d: m }) }; } };
const viewerTimezone = ref('UTC');
const selectedChat = ref({ id: 7 });
const messageSearchQuery = ref('');
const deletedOnly = ref(false);
const editedOnly = ref(false);
const openDeletedMessages = ref({});
const chatStats = ref(null);
const messages = ref([]);
const messagesContainer = ref(null);
const getAlbumForMessage = msg => messages.value.filter(m => m.raw_data?.grouped_id && m.raw_data.grouped_id === msg.raw_data?.grouped_id);
const formatDateFull = d => d;
const formatTime = d => d;
let reloads = 0, versionBumps = 0;
"""
    source = prelude + ENGLISH_T + _block() + "\n(async () => {\n" + program + "\n})().catch(e => { console.error(e); process.exit(1) });"
    with tempfile.TemporaryDirectory() as tmp:
        script = Path(tmp) / "deleted.js"
        script.write_text(source, encoding="utf-8")
        result = subprocess.run([NODE, str(script)], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr


def test_a_deleted_message_folds_until_opened_and_a_search_opens_it():
    _run(
        """
const gone = { id: 5, chat_id: 7, date: '2026-09-30T10:00:00', is_deleted: 1, deleted_at: '2026-09-30T10:38:00', media: { type: 'photo' } };
const live = { id: 6, chat_id: 7, date: '2026-09-30T10:01:00', is_deleted: 0 };
assert.equal(isDeletedFolded(gone), true, 'a deleted message folds');
assert.equal(isDeletedFolded(live), false, 'a live one never does');
assert.equal(deletedKindLabel(gone), 'Deleted photo');
assert.equal(deletedKindLabel({ ...gone, media: null }), 'Deleted message');
assert.equal(deletedStamp(gone), '10:38', 'the day it was sent shows the time only');
assert.equal(deletedHeadText(gone), 'Deleted \u00b7 10:38');
assert.match(deletedNoticedTitle(gone), /archive noticed/);

openDeletedMessage(gone);
assert.equal(isDeletedFolded(gone), false, 'Show opens it');
foldDeletedMessage(gone);
assert.equal(isDeletedFolded(gone), true, 'Hide folds it again');

messageSearchQuery.value = 'hello';
assert.equal(isDeletedFolded(gone), false, 'a search hit shows open');
messageSearchQuery.value = '';
deletedOnly.value = true;
assert.equal(isDeletedFolded(gone), false, 'the Deleted only list shows every row open');

assert.equal(deletedStamp({ ...gone, deleted_at: null }), '', 'no time, no stamp');
assert.equal(deletedHeadText({ ...gone, deleted_at: null }), 'Deleted');
assert.match(deletedNoticedTitle({ ...gone, deleted_at: null }), /archive kept it/);
        """
    )


def test_an_album_folds_only_when_every_item_was_deleted():
    _run(
        """
const a = { id: 1, chat_id: 7, date: '2026-09-30T10:00:00', is_deleted: 1, deleted_at: null, raw_data: { grouped_id: 9 } };
const b = { id: 2, chat_id: 7, date: '2026-09-30T10:00:00', is_deleted: 1, deleted_at: '2026-09-30T11:15:00', raw_data: { grouped_id: 9 } };
messages.value = [a, b];
assert.equal(deletedFoldable(a), true);
assert.equal(deletedKindLabel(a), 'Deleted album');
assert.equal(deletedStamp(a), '11:15', 'the time comes from the first item that has one');
b.is_deleted = 0;
assert.equal(deletedFoldable(a), false, 'one live picture keeps the album in view');
assert.equal(deletedHeadText(a), 'Album item deleted');
        """
    )


def test_chat_deleted_count_follows_the_stats():
    _run(
        """
assert.equal(chatDeletedCount.value, null, 'no stats yet, no count');
chatStats.value = { deleted_messages: 3 };
assert.equal(chatDeletedCount.value, 3);
chatStats.value = { messages: 3 };
assert.equal(chatDeletedCount.value, null, 'a server without the figure shows none');
        """
    )


def test_the_template_draws_the_pill_the_head_and_the_filter():
    assert 'v-if="isDeletedFolded(msg)" type="button" class="deleted-pill"' in HTML
    assert '<div v-else class="message-bubble group relative' in HTML
    assert "msg.is_deleted ? 'is-deleted' : ''" in HTML
    assert 'class="deleted-head-row"' in HTML
    assert '@click.stop="foldDeletedMessage(msg)">{{ t(\'Hide\') }}</button>' in HTML
    assert '@click.stop="showDeletedInChat(msg)">{{ t(\'Show in chat\') }}</button>' in HTML
    # The time is the send time again: the old "deleted" word beside it is gone.
    assert """:title="formatMetadataTimestampTitle('Deleted', msg.deleted_at)">deleted</span>""" not in HTML
    assert 'v-if="deletedOnly" class="flex items-center gap-2.5' in HTML
    assert HTML.count('@click="openDeletedOnlyFromProfile"') == 2, "both profile panels offer the list"
    assert "url += '&deleted_only=true'" in HTML


def test_the_deleted_only_list_is_not_the_live_tail():
    refresh = HTML[HTML.index("const checkForNewMessages = async () => {") :][:400]
    assert "deletedOnly.value" in refresh
    ws = HTML[HTML.index("case 'new_message':") :][:400]
    assert "!deletedOnly.value" in ws
    assert HTML.count("deletedOnly.value = false\n") >= 2, "opening another chat or topic leaves the mode"


def test_a_jump_opens_a_folded_deleted_target():
    scroll = HTML[HTML.index("const scrollToMessage = (msgId) => {") :][:700]
    assert "isDeletedFolded(target)" in scroll
    assert "openDeletedMessages.value" in scroll


def test_header_name_is_one_button_that_opens_the_profile_panel():
    header = HTML[HTML.index("<!-- Chat Header -->") : HTML.index("<!-- Per-Chat Stats")]
    start = header.index('<button type="button" @click="openProfile"')
    button = header[start : header.index("</button>", start)]
    assert re.search(r'<h2 class="[^"]*">\s*$', header[:start]), "the open chat's name stays a heading"
    assert re.search(r"</button>\s*</h2>", header[start:])
    assert ":aria-expanded=\"profileOpen ? 'true' : 'false'\"" in button
    assert ':title="profileButtonTitle"' in button
    assert "focus-visible:ring-2" in button
    assert "text-start" in button and "text-left" not in button
    assert re.findall(r"<(?:h[1-6]|p|div)[\s>]", button) == [], "a button holds phrasing content only"
    assert 'div @click="openProfile"' not in HTML, "the photo is no longer a separate click target"


def test_opening_the_profile_from_the_name_never_closes_the_dock_tool():
    body = HTML[HTML.index("const openProfile = async () => {") :][:800]
    assert "!(rightDockOpen.value && rightDockMode.value === 'profile')" in body


@pytest.mark.asyncio
async def test_messages_route_passes_deleted_only_to_the_adapter():
    db = AsyncMock()
    db.get_messages_paginated = AsyncMock(return_value=[])
    viewer = UserContext(username="v", role="viewer", allowed_chat_ids={1})
    with patch.object(deps, "db", db), patch.object(deps, "config", SimpleNamespace(display_chat_ids=None)):
        await get_messages(chat_id=1, user=viewer)
        await get_messages(chat_id=1, user=viewer, deleted_only=True)
        await get_messages(chat_id=1, user=viewer, search="north", deleted_only=True)
    calls = [c.kwargs for c in db.get_messages_paginated.call_args_list]
    assert [c["deleted_only"] for c in calls] == [False, True, True]
    assert calls[1]["search"] is None and calls[2]["search"] == "north"


@pytest.mark.asyncio
async def test_deleted_only_keeps_the_chat_access_check():
    from fastapi import HTTPException

    db = AsyncMock()
    viewer = UserContext(username="v", role="viewer", allowed_chat_ids={1})
    with (
        patch.object(deps, "db", db),
        patch.object(deps, "config", SimpleNamespace(display_chat_ids=None)),
        pytest.raises(HTTPException) as err,
    ):
        await get_messages(chat_id=2, user=viewer, deleted_only=True)
    assert err.value.status_code == 403
    db.get_messages_paginated.assert_not_called()
