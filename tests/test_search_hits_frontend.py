"""In-chat search counts every hit and steps through all of them, executed.

The real search-hit block is lifted out of the template and run under node with a stubbed
server; template checks pin the counters, the step buttons and the highlight guard.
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
const navStack = ref([{ type: 'chatList', filter: 'all' }, { type: 'chat', topicId: 7 }]);
const currentNav = computed(() => navStack.value[navStack.value.length - 1]);
const messageSearchQuery = ref('');
const msgSearchQuery = ref('');
const deletedOnly = ref(false);
const editedOnly = ref(false);
const searchDateFrom = ref('');
const searchDateTo = ref('');
const selectedChat = ref({ id: 9 });
const hasMore = ref(false);
const messages = ref([]);
// Newest first, as the list is drawn.
const sortedMessages = computed(() => [...messages.value].sort((a, b) => b.id - a.id));
const searchMatchCount = ref(0);
const searchMatchIndex = ref(-1);
const messagesContainer = ref({ querySelectorAll: () => [] });
const SCROLLS = [];
const scrollToMessage = (id) => { SCROLLS.push(id); return Promise.resolve(true); };
const applySearchHighlights = () => {};
// The server: every hit id of the search, newest first, and its count.
let HITS = [];
let COUNT = null;
let COUNT_DELAY = 0;
const URLS = [];
const fetch = async (url) => {
    URLS.push(url);
    if (url.includes('/search-count?')) {
        const count = COUNT;
        await new Promise(r => setTimeout(r, COUNT_DELAY));
        return count === null ? { ok: false, status: 500 } : { ok: true, json: async () => ({ count }) };
    }
    const params = new URL(url, 'http://localhost').searchParams;
    const limit = Number(params.get('limit')); const offset = Number(params.get('offset') || 0);
    return { ok: true, json: async () => HITS.slice(offset, offset + limit).map(id => ({ id })) };
};
// The header search pages through loadMessages (offset paging), 3 hits a page here.
let headerOffset = 0;
const loadMessages = async () => {
    const page = HITS.slice(headerOffset, headerOffset + 3).map(id => ({ id }));
    headerOffset += page.length;
    messages.value = messages.value.concat(page);
    hasMore.value = headerOffset < HITS.length;
};
const fail = e => { process.stderr.write(`${e.stack}\n`); process.exitCode = 1; };
"""


def _script(body: str) -> str:
    html = template()
    return "\n".join(
        [
            PRELUDE,
            block(html, "// ---- Search hits: a total for every search", "const clearMsgSearch = () =>") + ";",
            "(async () => {\n" + body + "\n})().catch(fail).finally(() => process.exit());",
        ]
    )


def test_the_header_search_counts_with_its_own_filters() -> None:
    run_node(
        _script(
            """
messageSearchQuery.value = 'hello';
deletedOnly.value = true;
searchDateFrom.value = '2026-01-01';
const params = new URLSearchParams(headerSearchCountParams());
assert.equal(params.get('search'), 'hello');
assert.equal(params.get('deleted_only'), 'true');
assert.equal(params.get('date_from'), '2026-01-01T00:00:00', 'the same day bound loadMessages sends');
assert.equal(params.get('topic_id'), '7', 'inside a topic, the topic only');
assert.equal(params.get('edited_only'), null);
"""
        )
    )


def test_stepping_walks_every_hit_and_loads_the_next_page_on_the_way() -> None:
    run_node(
        _script(
            """
HITS = [10, 9, 8, 7, 6, 5, 4];
COUNT = 7;
messageSearchQuery.value = 'hello';
await loadMessages();
await loadSearchHitTotal(headerSearchCountParams());
searchMatchCount.value = sortedMessages.value.length;
searchMatchIndex.value = 0;
assert.equal(searchHitLabel.value, '1 of 7', 'the server counts hits the page has not loaded');
assert.equal(canStepSearchHit(-1), false, 'nothing newer than the newest hit');
for (let i = 1; i < 7; i++) await navigateSearchMatch(1);
assert.equal(searchHitLabel.value, '7 of 7');
assert.deepEqual(SCROLLS, [9, 8, 7, 6, 5, 4], 'each step lands on the next older hit');
assert.equal(canStepSearchHit(1), false, 'the oldest hit is the last');
await navigateSearchMatch(1);
assert.equal(searchMatchIndex.value, 6);
await navigateSearchMatch(-1);
assert.equal(SCROLLS[SCROLLS.length - 1], 5, 'and back down');
"""
        )
    )


def test_without_a_count_the_loaded_hits_set_the_total() -> None:
    run_node(
        _script(
            """
HITS = [10, 9, 8, 7, 6];
COUNT = null;
messageSearchQuery.value = 'hello';
await loadMessages();
await loadSearchHitTotal(headerSearchCountParams());
searchMatchCount.value = sortedMessages.value.length;
searchMatchIndex.value = 0;
assert.equal(searchHitLabel.value, '1 of 3+', 'more pages remain');
await navigateSearchMatch(1); await navigateSearchMatch(1); await navigateSearchMatch(1);
assert.equal(searchHitLabel.value, '4 of 5', 'the last page is in: no "+"');

// Newer hits arrived after the count: the page wins over a smaller total.
COUNT = 2;
await loadSearchHitTotal(headerSearchCountParams());
assert.equal(searchHitLabel.value, '4 of 5');
"""
        )
    )


def test_a_late_count_cannot_overwrite_a_newer_search() -> None:
    run_node(
        _script(
            """
COUNT = 50; COUNT_DELAY = 30;
const first = loadSearchHitTotal('search=old');
COUNT = 3; COUNT_DELAY = 0;
await loadSearchHitTotal('search=new');
await first;
assert.equal(searchHitTotal.value, 3);
resetSearchHitTotal();
assert.equal(searchHitTotal.value, null);
"""
        )
    )


def test_the_ctrl_f_search_pages_its_own_hits_in_the_topic() -> None:
    run_node(
        _script(
            """
HITS = Array.from({ length: 450 }, (_, i) => 1000 - i);
COUNT = 450;
msgSearchQuery.value = 'hello';
messages.value = HITS.slice(0, OVERLAY_SEARCH_PAGE).map(id => ({ id }));
overlayHasMore.value = true;
searchMatchCount.value = OVERLAY_SEARCH_PAGE;
searchMatchIndex.value = OVERLAY_SEARCH_PAGE - 1;
await navigateSearchMatch(1);
assert.equal(searchMatchIndex.value, OVERLAY_SEARCH_PAGE);
const page = URLS.find(u => u.includes('offset=200'));
assert.ok(page, 'the next page starts after the loaded hits');
assert.match(page, /search=hello/);
assert.match(page, /topic_id=7/);
assert.equal(overlayHasMore.value, true);
assert.equal(SCROLLS[SCROLLS.length - 1], 1000 - OVERLAY_SEARCH_PAGE);
"""
        )
    )


def test_the_counters_and_buttons_use_the_hit_navigator() -> None:
    html = template()
    assert html.count("searchMatchCount > 0 ? searchHitLabel :") == 2
    assert html.count(':disabled="!canStepSearchHit(1)"') == 2
    assert html.count(':disabled="!canStepSearchHit(-1)"') == 2
    assert re.search(r"^\s+searchHitLabel, canStepSearchHit,\s*$", html, re.MULTILINE)
    # Highlights never land inside tag markup (smart badges, links).
    assert "new RegExp(`(${escapedQ})(?![^<]*>)`, 'gi')" in html
    # The header search starts its count beside its first page.
    search = html[html.index("const searchMessages = async () => {") :][:1400]
    counting = search.index("loadSearchHitTotal(headerSearchCountParams())")
    assert search.index("if (!lastSearchedQuery.value) {") < counting
    assert counting < search.index("await loadMessages()", counting)


def test_a_filter_only_reload_is_not_a_search() -> None:
    # The Deleted only and Edited only lists reload through searchMessages with no search
    # text: no count request, and no "hit" outlined and scrolled to.
    html = template()
    run_node(
        "\n".join(
            [
                PRELUDE,
                "const Vue = { nextTick };\nconst page = ref(0);\nconst lastSearchedQuery = ref('');",
                block(html, "// ---- Search hits: a total for every search", "const clearMsgSearch = () =>") + ";",
                const_function(html, "searchMessages"),
                """
(async () => {
HITS = [10, 9, 8];
deletedOnly.value = true;
await searchMessages();
assert.equal(URLS.filter(u => u.includes('search-count')).length, 0, 'no count without search text');
assert.deepEqual(SCROLLS, [], 'no hit to land on');
assert.equal(messages.value.length, 3, 'the list still reloads');

messageSearchQuery.value = 'hello';
COUNT = 3;
headerOffset = 0;
await searchMessages();
assert.equal(URLS.filter(u => u.includes('search-count')).length, 1);
assert.deepEqual(SCROLLS, [10], 'a search lands on its newest hit');
})().catch(fail).finally(() => process.exit());
""",
            ]
        )
    )


def test_search_hits_keep_non_hits_out_of_the_list() -> None:
    html = template()
    overlay = html[html.index("const handleSearchInput = () => {") :][:3500]
    takeover = overlay.index("messages.value = data")
    assert "hasMore.value = false" in overlay[takeover : takeover + 400], "Ctrl+F hits stop the chat's own paging"
    assert "hasMoreNewer.value = false" in overlay[takeover : takeover + 400]
    refresh = html[html.index("const checkForNewMessages = async () => {") :][:400]
    assert "searchHitsListed()" in refresh, "the 3-second refresh stays out of a hit list"
    push = html[html.index("case 'new_message':") :][:400]
    assert "!searchHitsListed()" in push, "and so does the live push"
