"""The search walk: every hit of a chat, tag or sidebar search, one at a time, in its chat.

The real walk block is lifted out of the template and run under node with a stubbed
server and chat pane; template checks pin the bar, the entry points and the list modes.
"""

import re

from frontend_node_harness import block, const_function, run_node, template

PRELUDE = r"""
"use strict";
const assert = require('node:assert/strict');
const ref = value => ({ value });
const computed = getter => ({ get value() { return getter(); } });
const nextTick = (fn) => Promise.resolve().then(fn);
const console = { warn: () => {}, error: () => {}, log: () => {} };
const TOASTS = [];
const showToast = (m) => TOASTS.push(m);
const windowWidth = ref(1280);
const selectedChat = ref({ id: 9 });
const navStack = ref([{ type: 'chatList', filter: 'all' }]);
const currentNav = computed(() => navStack.value[navStack.value.length - 1]);
const chats = ref([{ id: 9, title: 'Test Chat 1' }, { id: 4, title: 'Test Chat 2' }, { id: 6, title: 'Test Forum', is_forum: true }]);
const messages = ref([]);
const sortedMessages = computed(() => [...messages.value].sort((a, b) => b.id - a.id));
const hasMore = ref(true), hasMoreNewer = ref(false), contextMode = ref(false), page = ref(0), loading = ref(false);
let chatVersion = 0;
const CALLS = [];
const stopMessageRefresh = () => CALLS.push('stop');
const startMessageRefresh = () => CALLS.push('refresh');
const setupMessagesScrollObserver = () => {};
const setupNewerMessagesObserver = () => CALLS.push('newer');
const SCROLLS = [];
const scrollToMessage = async (id) => { SCROLLS.push(id); return true; };
const PICKS = [];
let walkPickingSeen = [];
const selectChat = async (chat, opts = {}) => { PICKS.push([chat.id, opts.targetMsgId]); walkPickingSeen.push(walkPicking); selectedChat.value = chat; };
const messageSearchQuery = ref('');
const lastSearchedQuery = ref('');
const searchMatchIndex = ref(-1);
const searchMatchCount = ref(0);
const searchDateFrom = ref(''), searchDateTo = ref(''), deletedOnly = ref(false), editedOnly = ref(false);
const searchQuery = ref('');
const searchResults = ref([]);
const globalMessageResults = ref([]);
const globalSearchTotal = ref(0);
let searchDebounceTimer = null;
const tagView = ref(null);
const closeTagView = () => { tagView.value = null; };
const OPENED_TAGS = [];
const openTagView = (tag) => { OPENED_TAGS.push(tag); tagView.value = { tag, tab: 'chat' }; };
const setTagTab = (tab) => { tagView.value.tab = tab; };
let LIST_RUNS = [];
const reloadMessageList = async () => { contextMode.value = false; hasMoreNewer.value = false; LIST_RUNS.push('header'); lastSearchedQuery.value = messageSearchQuery.value; };
const showOverlayHitList = async (q) => { LIST_RUNS.push('overlay:' + q); };
const navigateSearchMatch = (dir) => LIST_RUNS.push('step:' + dir);
const clearHeaderSearch = () => { CALLS.push('clearHeader'); endHitWalk(); };
const loadMessages = async () => { CALLS.push('load'); messages.value = [row(900), row(899)]; };
const scrollToBottom = () => CALLS.push('bottom');
const topics = ref([{ id: 1, title: 'General' }, { id: 7, title: 'Releases' }]);
const TOPIC_PICKS = [];
const selectTopic = async (chat, topic, opts) => { TOPIC_PICKS.push([chat.id, topic.id, opts.targetRow.id]); walkPickingSeen.push(walkPicking); navStack.value = [navStack.value[0], { type: 'chat', chatId: chat.id, topicId: topic.id }]; };
const clearMsgSearch = () => { CALLS.push('clearOverlay'); endHitWalk(); };
const closeChat = () => { selectedChat.value = null; };
const onSearchInput = () => CALLS.push('sidebarSearch:' + searchQuery.value);
// The server. Chat hits newest first; the count; tag and global pages.
let CHAT_HITS = [];
let COUNT = null;
let FAIL_NEXT = 0;
const URLS = [];
const row = (id, extra = {}) => ({ id, chat_id: 9, date: `2026-01-01T10:00:${String(id % 60).padStart(2, '0')}`, ...extra });
const fetch = async (url) => {
    URLS.push(url);
    if (FAIL_NEXT > 0) { FAIL_NEXT -= 1; return { ok: false, status: 500 }; }
    const u = new URL(url, 'http://localhost');
    const offset = Number(u.searchParams.get('offset') || 0);
    const limit = Number(u.searchParams.get('limit') || 50);
    if (u.pathname.endsWith('/search-count')) {
        return COUNT === null ? { ok: false, status: 500 } : { ok: true, json: async () => ({ count: COUNT }) };
    }
    if (u.pathname.endsWith('/context')) {
        const id = Number(u.pathname.split('/')[5]);
        return { ok: true, json: async () => ({ messages: [row(id + 1), row(id), row(id - 1)], has_more_older: true, has_more_newer: true }) };
    }
    if (u.pathname.startsWith('/api/tags/')) {
        const rows = [row(30, { chat_id: 4 }), row(29, { chat_id: 9 })].slice(offset, offset + limit);
        return { ok: true, json: async () => ({ results: rows, has_more: false, total: offset ? null : 2, total_capped: offset ? null : false }) };
    }
    if (u.pathname === '/api/search') {
        const all = Array.from({ length: 12 }, (_, i) => row(100 - i, { chat_id: i % 2 ? 4 : 9 }));
        return { ok: true, json: async () => ({ results: all.slice(offset, offset + limit), total: all.length, has_more: offset + limit < all.length }) };
    }
    const rows = CHAT_HITS.slice(offset, offset + limit).map(id => row(id));
    return { ok: true, json: async () => rows };
};
const fail = e => { process.stderr.write(`${e.stack}\n`); process.exitCode = 1; };
"""


def _script(body: str) -> str:
    html = template()
    return "\n".join(
        [
            PRELUDE,
            const_function(html, "fetchTopicWindow"),
            const_function(html, "fetchContextWindow"),
            block(html, "// ---- Hit walk: every hit of a search", "// ---- What-changed feed") + ";",
            "(async () => {\n" + body + "\n})().catch(fail).finally(() => process.exit());",
        ]
    )


def test_a_chat_search_walks_every_hit_in_its_context() -> None:
    run_node(
        _script(
            """
CHAT_HITS = Array.from({ length: 60 }, (_, i) => 500 - i);
COUNT = 60;
messageSearchQuery.value = 'hello';
await startChatWalk('hello', 'header');
assert.equal(hitWalkLabel.value, '1 of 60');
assert.deepEqual(SCROLLS, [500], 'the newest hit, in its window');
assert.ok(URLS.some(u => u.endsWith('/messages/500/context')), 'the chat around the hit, not a filtered list');
assert.equal(listSearchText(), '', 'older pages of the chat are not filtered by the query');
assert.ok(messages.value.length > 1, 'the context stays on screen');

// Hit 2 (499) is already in that window: a scroll, no reload.
const loads = URLS.length;
await stepHitWalk(1);
assert.deepEqual(SCROLLS.slice(-1), [499]);
assert.equal(URLS.length, loads, 'no request for a hit on screen');

// Steps past the first page load the next one.
await goToWalkHit(55);
assert.equal(hitWalkLabel.value, '56 of 60');
assert.ok(URLS.some(u => /offset=50/.test(u)), 'the next page of hits');
assert.equal(canStepHitWalk(1), true);
await goToWalkHit(59);
assert.equal(canStepHitWalk(1), false, 'the oldest hit is the last');
assert.equal(canStepHitWalk(-1), true);
"""
        )
    )


def test_without_a_count_the_loaded_hits_set_the_total() -> None:
    run_node(
        _script(
            """
CHAT_HITS = Array.from({ length: 60 }, (_, i) => 500 - i);
COUNT = null;
await startChatWalk('hello', 'overlay');
assert.equal(hitWalkLabel.value, '1 of 50+');
await goToWalkHit(59);
assert.equal(hitWalkLabel.value, '60 of 60');
"""
        )
    )


def test_a_failed_page_can_be_asked_for_again() -> None:
    run_node(
        _script(
            """
CHAT_HITS = Array.from({ length: 60 }, (_, i) => 500 - i);
COUNT = 60;
await startChatWalk('hello', 'header');
FAIL_NEXT = 1;
await goToWalkHit(50);
assert.equal(hitWalk.value.index, 49, 'it stays on the last loaded hit');
assert.equal(hitWalk.value.error, true);
assert.equal(canStepHitWalk(1), true, 'the step past it is still offered');
await stepHitWalk(1);
assert.equal(hitWalk.value.index, 50, 'and the page loads this time');
"""
        )
    )


def test_a_tag_walk_counts_its_scope_and_opens_each_hit_in_its_chat() -> None:
    run_node(
        _script(
            """
const view = { tag: '#tag', tab: 'all', results: [row(30, { chat_id: 4 }), row(29)], offset: 2, has_more: false, total: 2, total_capped: false };
tagView.value = view;
await startTagWalk(view, 0);
assert.equal(tagView.value, null, 'the list makes way for the chat');
assert.deepEqual(PICKS, [[4, 30]], 'another chat opens on the hit');
assert.deepEqual(walkPickingSeen, [true], 'a pick the walk makes itself');
assert.equal(hitWalkLabel.value, '1 of 2');
await stepHitWalk(1);
assert.deepEqual(PICKS[1], [9, 29]);
await showHitWalkList();
assert.deepEqual(OPENED_TAGS, ['#tag'], 'Show as List is the tag view again');
assert.equal(tagView.value.tab, 'all', 'in the same scope');
assert.equal(hitWalk.value, null);
"""
        )
    )


def test_the_sidebar_messages_walk_steps_past_its_first_ten() -> None:
    run_node(
        _script(
            """
searchQuery.value = 'hello';
const all = Array.from({ length: 12 }, (_, i) => row(100 - i, { chat_id: i % 2 ? 4 : 9 }));
globalMessageResults.value = all.slice(0, 10);
globalSearchTotal.value = 12;
await startGlobalWalk(globalMessageResults.value[3]);
assert.equal(searchQuery.value, '', 'the sidebar search makes way for the chat, as a click always did');
assert.equal(hitWalkLabel.value, '4 of 12');
assert.deepEqual(PICKS[0], [4, 97]);
await goToWalkHit(11);
assert.equal(hitWalkLabel.value, '12 of 12');
assert.ok(URLS.some(u => u.startsWith('/api/search?') && /offset=10/.test(u)), 'the next page of the same query');
assert.ok(URLS.every(u => !u.startsWith('/api/search?') || /q=hello/.test(u)));

windowWidth.value = 375;
await showHitWalkList();
assert.equal(selectedChat.value, null, 'a phone shows the sidebar again');
assert.equal(searchQuery.value, 'hello');
assert.deepEqual(CALLS.slice(-1), ['sidebarSearch:hello']);
"""
        )
    )


def test_show_as_list_and_show_in_chat_switch_the_chat_search() -> None:
    run_node(
        _script(
            """
CHAT_HITS = Array.from({ length: 60 }, (_, i) => 500 - i);
COUNT = 60;
messageSearchQuery.value = 'hello';
await startChatWalk('hello', 'header');
await showHitWalkList();
assert.deepEqual(LIST_RUNS, ['header'], 'the fork\\'s hit list, filtered by the query');
assert.equal(hitWalk.value.listMode, true);
assert.equal(listSearchText(), 'hello', 'the list pages the hits');

// The list's current hit (index 7) opens in its context.
searchMatchIndex.value = 7;
await showHitWalkInChat();
assert.equal(hitWalk.value.listMode, false);
assert.equal(hitWalk.value.index, 7);
assert.deepEqual(SCROLLS.slice(-1), [493]);
assert.equal(lastSearchedQuery.value, '');

// The Ctrl+F walk shows its own list.
await startChatWalk('bye', 'overlay');
await showHitWalkList();
assert.deepEqual(LIST_RUNS.slice(-1), ['overlay:bye']);
"""
        )
    )


def test_enter_starts_a_walk_or_keeps_a_filtered_list() -> None:
    run_node(
        _script(
            """
CHAT_HITS = [5, 4, 3];
COUNT = 3;
messageSearchQuery.value = 'hello';
await onHeaderSearchEnter({ shiftKey: false });
await new Promise(r => setTimeout(r, 0));
assert.equal(hitWalk.value.source, 'header');
assert.equal(LIST_RUNS.length, 0);
onHeaderSearchEnter({ shiftKey: false });
await new Promise(r => setTimeout(r, 0));
assert.equal(hitWalk.value.index, 1, 'Enter again steps to the older hit');

// A date range or a Deleted/Edited filter makes the filtered list the result.
deletedOnly.value = true;
messageSearchQuery.value = 'other';
onHeaderSearchEnter({ shiftKey: false });
assert.deepEqual(LIST_RUNS, ['header']);
assert.equal(hitWalk.value, null);
"""
        )
    )


def test_closing_the_bar_ends_the_search_it_came_from() -> None:
    run_node(
        _script(
            """
const view = { tag: '#tag', tab: 'all', results: [row(30, { chat_id: 4 })], offset: 1, has_more: false, total: 1, total_capped: false };
await startTagWalk(view, 0);
closeHitWalk();
assert.equal(hitWalk.value, null);
assert.ok(!CALLS.includes('clearHeader'), 'a tag walk leaves the chat search alone');
CHAT_HITS = [5]; COUNT = 1;
await startChatWalk('x', 'header');
closeHitWalk();
assert.ok(CALLS.includes('clearHeader'), 'a header walk ends with its query');
"""
        )
    )


def test_the_template_wires_the_walk() -> None:
    html = template()
    assert '<div v-if="hitWalk" role="group" :aria-label="t(\'Search results\')"' in html
    assert html.count('@click="showHitWalkList"') == 1 and '@click="showHitWalkInChat"' in html
    assert '@click="startGlobalWalk(result)"' in html
    assert '@click="openTagResult(r, i)"' in html
    assert '@keydown.enter.prevent="onHeaderSearchEnter($event)"' in html
    assert '@keydown.enter.prevent="onOverlaySearchEnter($event)"' in html
    pick = html[html.index("const noteViewPick = () => {") :][:400]
    assert "if (!walkPicking && hitWalk.value) endHitWalk()" in pick, "the reader's own pick ends a walk"
    table = html[html.index("const appBackViews = [") :][:2500]
    assert table.index("[() => hitWalk.value && selectedChat.value, () => closeHitWalk()]") < table.index(
        "[() => selectedChat.value, () => closeChat()]"
    )
    assert re.search(r"^\s+hitWalk, hitWalkInContext, hitWalkLabel,", html, re.MULTILINE)
    # Loading pages of the chat reads the list's text, never the walk's query.
    load = html[html.index("const loadMessages = async () => {") :][:3500]
    assert "const listQuery = listSearchText()" in load
    assert "messageSearchQuery.value" not in load


def test_a_forum_hit_lands_inside_its_topic() -> None:
    run_node(
        _script(
            """
const view = { tag: '#tag', tab: 'all', results: [row(30, { chat_id: 6, reply_to_top_id: 7 }), row(29, { chat_id: 6 })], offset: 2, has_more: false, total: 2, total_capped: false };
await startTagWalk(view, 0);
assert.deepEqual(PICKS, [[6, undefined]], 'the forum opens on its topic list');
assert.deepEqual(TOPIC_PICKS, [[6, 7, 30]], 'then the topic that holds the hit, around it');
assert.deepEqual(walkPickingSeen, [true, true], 'both picks are made by the walk itself');
// A sidebar row carries no topic: the context endpoint names it (General here).
await stepHitWalk(1);
assert.equal(TOPIC_PICKS[1][1], 1);
"""
        )
    )


def test_closing_a_walk_shown_in_context_brings_the_live_chat_back() -> None:
    run_node(
        _script(
            """
CHAT_HITS = [500, 499]; COUNT = 2;
await startChatWalk('hello', 'overlay');
assert.equal(contextMode.value, true, 'the hit window is a context window');
CALLS.length = 0;
await backToLiveChat();
assert.equal(contextMode.value, false);
assert.equal(hasMoreNewer.value, false);
assert.deepEqual(CALLS, ['load', 'refresh', 'bottom'], 'the newest page, live, at the bottom');
"""
        )
    )


def test_a_new_walk_over_a_hit_list_loads_its_own_window() -> None:
    run_node(
        _script(
            """
CHAT_HITS = [500, 499]; COUNT = 2;
messages.value = [row(500), row(499)];
lastSearchedQuery.value = 'hello';
await startChatWalk('hello', 'header');
assert.ok(URLS.some(u => u.endsWith('/messages/500/context')), 'the list was not the chat: the hit loads its window');
assert.equal(lastSearchedQuery.value, '');
"""
        )
    )


def test_loading_pages_reads_the_list_query_in_both_modes() -> None:
    html = template()
    run_node(
        "\n".join(
            [
                """
"use strict";
const assert = require('node:assert/strict');
const ref = value => ({ value });
const nextTick = (fn) => Promise.resolve().then(fn);
const console = { error: (...a) => { throw new Error('loadMessages logged an error: ' + a.join(' ')); } };
const selectedChat = ref({ id: 9 });
const currentNav = ref({ type: 'chat', chatId: 9 });
const searchDateFrom = ref(''), searchDateTo = ref(''), deletedOnly = ref(false), editedOnly = ref(false);
const messages = ref([]); const page = ref(0); const hasMore = ref(true); const loading = ref(false);
let chatVersion = 0;
let messagesScrollObserver = null; const loadMoreSentinel = ref(null);
let COUNTS = 0; const updateSearchHighlightCount = () => { COUNTS += 1; };
let LIST_TEXT = '';
const listSearchText = () => LIST_TEXT;
const URLS = [];
const fetch = async (url) => { URLS.push(url); return { json: async () => [{ id: 1, date: '2026-01-01T10:00:00' }] }; };
""",
                const_function(html, "loadMessages"),
                """
(async () => {
await loadMessages();
assert.equal(loading.value, false, 'the load finished (no error in its finally block)');
assert.ok(!URLS[0].includes('search='), 'a plain page');
assert.equal(COUNTS, 0);
LIST_TEXT = 'hello'; hasMore.value = true; messages.value = [];
await loadMessages();
assert.match(URLS[1], /search=hello/);
assert.equal(COUNTS, 1, 'a list page counts its hits');
})().catch(e => { process.stderr.write(`${e.stack}\\n`); process.exitCode = 1; }).finally(() => process.exit());
""",
            ]
        )
    )


def test_the_walk_query_marks_the_words_in_context() -> None:
    html = template()
    term = html[html.index("const searchHighlightTerm = computed(() => {") :][:400]
    assert "walk && walk.kind === 'chat' ? walk.query : ''" in term
