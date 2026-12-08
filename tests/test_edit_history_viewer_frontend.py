"""The viewer's side of edit, reaction and snapshot history, in the fork's index.html.

Port of the viewer halves of upstream #511 (the pencil with its count, the peek,
the history timeline, "Edited only"), #521/#527 (each version with its own
formatting and the media an edit replaced; a hidden reaction-only edit shows no
pencil), #519/#533 (reactions taken back, partial drops and returns) and #536
(a poll's later votes and a link preview's later card).

The node checks run the real helper blocks lifted out of the template; the
template checks pin where each piece is drawn.
"""

import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest
from frontend_node_harness import ENGLISH_T

INDEX_HTML = Path(__file__).resolve().parents[1] / "src" / "web" / "templates" / "index.html"
HTML = INDEX_HTML.read_text(encoding="utf-8")
NODE = shutil.which("node")

HELPERS_START = '                // ---- "Edited only": the chat\'s edited messages, the "Deleted only" way ----'
HELPERS_END = "                const toggleMessageVersions = async (msg) => {"
TIMELINE_START = "                // ---- The edit history as a timeline ----"
TIMELINE_END = (
    "                // Another chat: the history and the peek belong to a message of the chat that was left."
)

PRELUDE = r"""
"use strict";
const assert = require('node:assert/strict');
const ref = v => ({ value: v });
const computed = fn => ({ get value() { return fn(); } });
const nextTick = async fn => { if (fn) fn(); };
const pad = n => String(n).padStart(2, '0');
const MONTHS = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
const wrap = m => ({
    isValid: () => !isNaN(m), valueOf: () => m.getTime(), d: m,
    isSame: (o, unit) => m.toISOString().slice(0, unit === 'day' ? 10 : 4) === o.d.toISOString().slice(0, unit === 'day' ? 10 : 4),
    format: f => {
        const hm = `${pad(m.getUTCHours())}:${pad(m.getUTCMinutes())}`;
        const md = `${MONTHS[m.getUTCMonth()]} ${m.getUTCDate()}`;
        return f.replace('MMM D, YYYY', `${md}, ${m.getUTCFullYear()}`).replace('MMM D', md).replace('HH:mm', hm);
    },
});
const moment = { utc: d => { const m = new Date(String(d).endsWith('Z') ? d : d + 'Z'); return { ...wrap(m), tz: () => wrap(m) }; } };
const viewerTimezone = ref('UTC');
const selectedChat = ref({ id: 7 });
const chatStats = ref(null);
const editedOnly = ref(false);
const deletedOnly = ref(false);
const showPinnedOnly = ref(false);
const showProfilePanel = ref(true);
const messageSearchQuery = ref('');
const openRemovedReactions = ref({});
const versionsMessage = ref(null);
let versionsByMessage = {};
const getMessageVersions = msg => versionsByMessage[msg.id] || [];
const getRawData = msg => (msg && typeof msg.raw_data === 'object' ? msg.raw_data : null);
const getMediaUrl = msg => (msg.media?.file_path ? '/media/7/' + msg.media.file_path.split('/').pop() : '');
const escapeHtml = t => String(t).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
const linkifyText = t => escapeHtml(t || '');
const renderEntityHtml = (text, list) => {
    let out = '', at = 0;
    for (const e of [...list].sort((a, b) => a.offset - b.offset)) {
        out += escapeHtml(text.slice(at, e.offset)) + `<${e.type}>` + escapeHtml(text.slice(e.offset, e.offset + e.length)) + `</${e.type}>`;
        at = e.offset + e.length;
    }
    return out + escapeHtml(text.slice(at));
};
const formatDateFull = d => d.slice(0, 10);
const formatTime = d => d.slice(11, 16);
const formatReactionEmoji = e => e || '?';
let reloads = 0, pinnedClosed = 0;
const reloadMessageList = async () => { reloads++; };
const closePinnedView = () => { pinnedClosed++; };
const scrollToBottom = () => {};
"""


def _between(start: str, end: str) -> str:
    begin = HTML.index(start)
    return HTML[begin : HTML.index(end, begin)]


def _run(program: str, *, timeline: bool = False) -> None:
    if not NODE:
        pytest.skip("node is required to run the viewer helpers")
    source = PRELUDE + ENGLISH_T + _between(HELPERS_START, HELPERS_END)
    if timeline:
        source += _between(TIMELINE_START, TIMELINE_END)
    source += "\n;(async () => {\n" + program + "\n})().catch(e => { console.error(e); process.exit(1) });"
    with tempfile.TemporaryDirectory() as tmp:
        script = Path(tmp) / "history.js"
        script.write_text(source, encoding="utf-8")
        result = subprocess.run([NODE, str(script)], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr


def test_the_pencil_follows_the_servers_rule_and_skips_a_hidden_edit():
    _run(
        r"""
const sent = '2026-09-30T08:52:00';
assert.equal(isEditedMessage({ date: sent, edit_date: '2026-09-30T08:57:00' }), true, 'marked by Telegram');
assert.equal(isEditedMessage({ date: sent, edit_date: '2026-09-30T08:57:00', edit_hide: 1 }), false, 'a reaction-only edit shows no pencil');
assert.equal(isEditedMessage({ date: sent, edit_date: '2026-09-30T08:57:00', edit_hide: 1, version_count: 1 }), true, 'a kept version still counts');
assert.equal(isEditedMessage({ date: sent, version_count: 2 }), true);
assert.equal(isEditedMessage({ date: sent }), false);
assert.equal(editedLabel({ date: sent, edit_date: '2026-09-30T08:57:00', version_count: 2 }), 'Edited at 08:57, 2 earlier versions kept');
assert.equal(editedLabel({ date: sent, edit_date: '2026-10-02T09:00:00' }), 'Edited on Oct 2 at 09:00. The archive did not see the earlier text');
assert.equal(editedHeadText({ date: sent, edit_date: '2026-09-30T08:57:00' }), 'Edited · 08:57');
assert.equal(editedHeadText({ date: sent, edit_date: '2026-09-30T08:57:00', edit_hide: 1, version_count: 1 }), 'Edited', 'a hidden edit time is not named');
        """
    )


def test_edited_only_opens_and_closes_like_deleted_only():
    _run(
        r"""
assert.equal(chatEditedCount.value, null);
chatStats.value = { edited_messages: 4 };
assert.equal(chatEditedCount.value, 4);
deletedOnly.value = true;
showPinnedOnly.value = true;
await openEditedOnlyFromProfile();
assert.equal(showProfilePanel.value, false);
assert.equal(editedOnly.value, true);
assert.equal(deletedOnly.value, false, 'the two modes never hold at once');
assert.equal(pinnedClosed, 1);
assert.equal(reloads, 1);
await openEditedOnly();
assert.equal(reloads, 1, 'opening it again is a no-op');
await closeEditedOnly();
assert.equal(editedOnly.value, false);
assert.equal(reloads, 2);
        """
    )


def test_reactions_taken_back_partial_drops_and_returns():
    _run(
        r"""
const msg = { id: 3, chat_id: 7, date: '2026-09-30T10:00:00', reactions: [], removed_reactions: [
    { emoji: 'A', count: 2, count_before: 7, removed_at: '2026-09-30T11:14:00', back_at: null },
    { emoji: 'B', count: 1, count_before: 1, removed_at: '2026-09-30T11:10:00', back_at: '2026-09-30T11:12:00' },
] };
assert.equal(hasReactionRow(msg), true, 'only taken-back reactions still draw the row');
assert.equal(hasReactionRow({ reactions: [] }), false);
assert.equal(removedReactionCount(msg), 3);
assert.equal(removedReactionsLabel(msg), '3 reactions taken back');
assert.equal(removedReactionText(msg, msg.removed_reactions[0]), '2 of 7 · 11:14');
assert.equal(removedReactionText(msg, msg.removed_reactions[1]), '1 · 11:10, back 11:12');
assert.match(removedReactionTitle(msg.removed_reactions[0]), /^A 2 of 7, taken back\. The archive noticed on/);
assert.match(removedReactionTitle(msg.removed_reactions[1]), /It came back on/);
assert.equal(isRemovedReactionsOpen(msg), false);
toggleRemovedReactions(msg);
assert.equal(isRemovedReactionsOpen(msg), true);
toggleRemovedReactions(msg);
assert.equal(isRemovedReactionsOpen(msg), false);
        """
    )


def test_a_poll_and_a_preview_show_their_newest_kept_state():
    _run(
        r"""
const first = { question: 'Q?', answers: [{ option: 'a', text: 'A' }], results: { total_voters: 2 } };
const msg = { date: '2026-09-30T10:00:00', raw_data: { poll: first, webpage: { title: 'old card' } }, snapshots: {
    poll: { payload: { results: { total_voters: 9 }, closed: true }, observed_at: '2026-09-30T12:05:00', differs_from_first: true },
    preview: { payload: { title: 'new card' }, observed_at: '2026-10-01T09:00:00', differs_from_first: true },
} };
const poll = currentPoll(msg);
assert.equal(poll.question, 'Q?', 'the first capture fills what the state leaves out');
assert.equal(poll.results.total_voters, 9);
assert.equal(pollKindLabel(poll), 'Final results');
assert.equal(snapshotNote(msg, 'poll'), 'updated 12:05');
assert.equal(snapshotNote(msg, 'preview'), 'updated Oct 1, 09:00');
assert.match(snapshotTitle(msg, 'poll'), /^These results as the archive saw it on .*The first capture is kept and differs\.$/);
assert.equal(currentPreviewData(msg).title, 'new card');
const plain = { raw_data: { poll: first } };
assert.equal(currentPoll(plain), first);
assert.equal(snapshotNote(plain, 'poll'), '');
assert.equal(currentPreviewData(plain), null);
assert.equal(pollKindLabel({ quiz: true }), 'Quiz');
        """
    )


def test_the_timeline_diffs_each_version_and_keeps_its_formatting():
    _run(
        r"""
const msg = { id: 5, chat_id: 7, date: '2026-09-30T08:52:00', edit_date: '2026-09-30T08:57:00', version_count: 2,
    text: 'hello big world', raw_data: { raw_text: 'hello big world', entities: [{ type: 'b', offset: 0, length: 5 }] } };
versionsByMessage = { 5: [
    { text: 'hello world', date: '2026-09-30T08:54:00', source: 'listener', entities: [{ type: 'i', offset: 6, length: 5 }] },
    { text: 'hello', date: '2026-09-30T08:52:00', source: 'listener', entities: [{ type: 'i', offset: 3, length: 40 }] },
] };
versionsMessage.value = msg;
const entries = versionEntries.value;
assert.deepEqual(entries.map(e => e.what), ['Sent', 'Edit 1', 'Edit 2, current']);
assert.deepEqual(entries.map(e => e.when), ['08:52', '08:54', '08:57']);
assert.equal(entries[1].gap, '2 min later');
assert.equal(entries[0].entities, null, 'formatting that does not fit its text is dropped');
assert.equal(entries[0].html, 'hello');
assert.match(entries[1].html, /<span class="diff-ins">.*<i>world<\/i>/);
assert.match(entries[2].html, /^<b>hello<\/b>/, 'the current text keeps its formatting');
assert.match(entries[2].html, /<span class="diff-ins">big <\/span>/);
assert.equal(versionsHaveDiff.value, true);
assert.equal(versionsSubtitle.value, 'Sent 2026-09-30 at 08:52 · 2 earlier versions');
        """,
        timeline=True,
    )


def test_a_sync_version_and_a_late_first_capture_make_the_count_a_lower_bound():
    _run(
        r"""
const msg = { id: 6, date: '2026-09-30T08:00:00', edit_date: '2026-09-30T10:00:00', text: 'b', version_count: 1 };
versionsByMessage = { 6: [{ text: 'a', date: '2026-09-30T09:00:00', source: 'sync' }] };
versionsMessage.value = msg;
const entries = versionEntries.value;
assert.deepEqual(entries.map(e => e.what), ['First seen, already edited', 'Current']);
assert.equal(versionsSubtitle.value, 'Sent 2026-09-30 at 08:00 · at least 2 edits');
        """,
        timeline=True,
    )


def test_a_formatting_only_edit_and_replaced_media_are_shown():
    _run(
        r"""
const msg = { id: 8, date: '2026-09-30T08:00:00', edit_date: '2026-09-30T09:00:00', text: 'same', version_count: 1,
    raw_data: { raw_text: 'same', entities: [{ type: 'b', offset: 0, length: 4 }] }, media: { type: 'photo', file_path: '/data/7/new.jpg' } };
versionsByMessage = { 8: [{ text: 'same', date: '2026-09-30T08:00:00', source: 'listener', entities: null,
    media: [{ type: 'photo', url: '/api/chats/7/messages/8/media-versions/1' }, { type: 'document', file_name: 'a.pdf', url: null }] }] };
versionsMessage.value = msg;
const [sent, current] = versionEntries.value;
assert.equal(current.formattingOnly, true);
assert.equal(sent.media[0].isPhoto, true);
assert.equal(sent.media[0].downloadUrl, '/api/chats/7/messages/8/media-versions/1?download=1');
assert.equal(sent.media[0].label, 'Earlier photo');
assert.equal(sent.media[1].label, 'Earlier file · a.pdf · not downloaded');
assert.equal(current.media[0].url, '/media/7/new.jpg', 'the current media shows beside the earlier one');
        """,
        timeline=True,
    )


def test_a_media_only_version_is_listed_and_skipped_by_the_diff():
    _run(
        r"""
const msg = { id: 9, date: '2026-09-30T08:00:00', edit_date: '2026-09-30T09:00:00', text: 'say two', version_count: 2 };
versionsByMessage = { 9: [
    { text: null, media_only: true, date: '2026-09-30T08:30:00', media: [{ type: 'photo', url: null }] },
    { text: 'say one', date: '2026-09-30T08:00:00', source: 'listener' },
] };
versionsMessage.value = msg;
const entries = versionEntries.value;
assert.deepEqual(entries.map(e => e.what), ['Sent', 'Earlier media', 'Edit 2, current']);
assert.equal(entries[1].html, '');
assert.match(entries[2].html, /^say <span class="diff-del">one<\/span><span class="diff-ins">two<\/span>$/, 'the diff runs between the text versions');
        """,
        timeline=True,
    )


def test_the_word_diff_splits_scripts_without_spaces_by_character():
    _run(
        r"""
assert.deepEqual(diffWords('a b', 'a c'), [{ kind: 'same', text: 'a ' }, { kind: 'del', text: 'b' }, { kind: 'ins', text: 'c' }]);
assert.deepEqual(diffWords('日本', '日米').map(p => p.kind), ['same', 'del', 'ins']);
assert.equal(diffWords('x '.repeat(300), 'y '.repeat(300)), null, 'a very long text is not marked');
        """,
        timeline=True,
    )


def test_the_template_draws_the_pencil_the_peek_and_the_filter():
    assert "edited({{ msg.version_count }})" not in HTML, "the old word-and-count mark is gone"
    assert '<button v-if="isEditedMessage(msg)"' in HTML
    assert '@click.stop="onEditMarkClick(msg)"' in HTML
    assert '@pointerdown="onEditMarkPointerDown(msg, $event)"' in HTML
    assert 'class="edit-peek" role="tooltip"' in HTML
    assert "{{ t('See all {count} versions', { count: editPeekVersionCount ?? '' }) }}" in HTML
    assert 'v-for="entry in versionEntries"' in HTML
    assert 'v-html="entry.html"' in HTML
    assert 'v-if="editedOnly" class="flex items-center gap-2.5' in HTML
    assert HTML.count('@click="openEditedOnlyFromProfile"') == 2, "both profile panels offer the list"
    assert "url += '&edited_only=true'" in HTML
    assert 'v-else-if="editedOnly" class="deleted-head-row"' in HTML


def test_the_template_draws_reactions_taken_back_and_the_newest_poll():
    assert '<div v-if="hasReactionRow(msg)"' in HTML
    assert 'class="reaction-removed-toggle"' in HTML
    assert "removedReactionText(msg, removed)" in HTML
    assert '<div v-if="currentPoll(msg)"' in HTML
    assert "msg.raw_data.poll.question" not in HTML
    assert "snapshotNote(msg, 'poll')" in HTML and "snapshotNote(msg, 'preview')" in HTML
    assert "currentPreviewData(msg) || raw?.web_page" in HTML


def test_the_edited_only_list_is_not_the_live_tail():
    refresh = HTML[HTML.index("const checkForNewMessages = async () => {") :][:500]
    assert "editedOnly.value" in refresh
    ws = HTML[HTML.index("case 'new_message':") :][:400]
    assert "!editedOnly.value" in ws
    assert HTML.count("editedOnly.value = false\n") >= 4, (
        "another chat, a topic, Show in chat and Deleted only leave the mode"
    )


def test_a_live_edit_frame_takes_the_new_formatting_media_and_hide_flag():
    edit = HTML[HTML.index("case 'edit':") :][:3000]
    assert "editMsg.edit_hide = data.edit_hide ? 1 : 0" in edit
    assert "nextRaw.raw_text = data.new_text" in edit
    assert "editMsg.media = { ...data.media }" in edit
    assert "isEditPeekFor(editMsg)" in edit
