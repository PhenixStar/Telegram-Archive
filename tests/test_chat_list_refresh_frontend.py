"""The chat list's Archived Chats entry, its count and its next-page loader, executed.

The real setup-scope functions are lifted out of the template and run under node with a
stubbed fetch and IntersectionObserver, so these pin behaviour: the Archived Chats row
stays reachable when the main list is empty, follows the archive during a session, and a
search of only spaces (which shows the normal list) still loads the next page.
"""

import json
import re

from frontend_node_harness import block, const_function, run_node, setup_call, template

PRELUDE = """
"use strict";
const assert = require('node:assert/strict');
const ref = value => ({ value });
const computed = getter => ({ get value() { return getter(); } });
const nextTick = fn => Promise.resolve().then(fn);
const WATCHERS = [];
const watch = (source, callback) => { WATCHERS.push({ source, callback }); };
const console = { error: () => {}, log: () => {}, warn: () => {} };
const showToast = () => {};
const isAuthenticated = ref(true);
const chats = ref([]);
const chatsError = ref('');
const chatTotal = ref(0);
const chatOffset = ref(0);
const hasMoreChats = ref(false);
const loadingChats = ref(false);
const loadingMoreChats = ref(false);
const navStack = ref([{ type: 'chatList', filter: 'all' }]);
const currentNav = computed(() => navStack.value[navStack.value.length - 1]);
const searchQuery = ref('');
const archivedCount = ref(0);
let archivedCountSeq = 0;
const infiniteScrollSentinel = ref({ id: 'first sentinel' });
let infiniteScrollObserver = null;
const OBSERVERS = [];
class IntersectionObserver {
    constructor(callback) { this.callback = callback; this.targets = new Set(); OBSERVERS.push(this); }
    observe(element) { this.targets.add(element); }
    unobserve(element) { this.targets.delete(element); }
    disconnect() { this.targets.clear(); }
}
// Vue swaps the template ref when the sentinel's v-if rebuilds it.
const setSentinel = element => {
    const previous = infiniteScrollSentinel.value;
    infiniteScrollSentinel.value = element;
    for (const { source, callback } of WATCHERS) {
        if (source === infiniteScrollSentinel) callback(element, previous);
    }
};
// Test-controlled server. The count answers later than the list, as it may;
// a test can set the next answer's delay, or null for an answer that never comes.
let MAIN = [];
let ARCHIVED = [];
let FOLDER = [];
let MORE = false;
let COUNT_DELAY = 5;
let LIST_DELAY = 0;
const requests = [];
const later = (ms, value) => ms === null ? new Promise(() => {}) : new Promise(resolve => setTimeout(() => resolve(value), ms));
const fetch = async url => {
    requests.push(url);
    if (url === '/api/archived/count') {
        const count = ARCHIVED.length;
        return later(COUNT_DELAY, { ok: true, status: 200, json: async () => ({ count }) });
    }
    const rows = (url.includes('folder_id=') ? FOLDER : url.includes('archived=true') ? ARCHIVED : MAIN).slice();
    // A fresh array per answer: loadChats keeps the first page and pushes later ones into it.
    return later(LIST_DELAY, { ok: true, status: 200, json: async () => ({ chats: rows, total: rows.length, has_more: MORE }) });
};
const settle = () => new Promise(resolve => setTimeout(resolve, 20));
const countRequests = () => requests.filter(url => url === '/api/archived/count').length;
const pageRequests = offset => requests.filter(url => url.startsWith('/api/chats?') && url.includes(`offset=${offset}&`)).length;
const fail = error => { process.stderr.write(`${error.stack}\\n`); process.exitCode = 1; };
"""


def _script(body: str, *, infinite_scroll: bool = False) -> str:
    html = template()
    lifted = [
        # The real computeds; the ';' stops the next line parsing as a call.
        setup_call(html, "const searchActive = computed(") + ";",
        setup_call(html, "const showArchivedEntry = computed(") + ";",
        const_function(html, "loadArchivedCount"),
        const_function(html, "loadChats"),
        const_function(html, "loadMoreChats"),
    ]
    if infinite_scroll:
        lifted.append(block(html, "const setupInfiniteScroll = () =>", "// v6.2.0: Navigation functions") + ";")
    return "\n".join([PRELUDE, *lifted, f"(async () => {{\n{body}\n}})().catch(fail);"])


def test_the_empty_note_yields_to_the_archived_entry() -> None:
    # A viewer restricted to archived chats has an empty main list: the row must show.
    html = template()
    empty = re.search(r'v-else-if="(filteredChats\.length === 0[^"]*)"', html)
    assert empty is not None
    cond = empty.group(1)
    run_node(
        "const assert = require('node:assert/strict');\n"
        "const filteredChats = []; const chatsError = '';\n"
        f"const withRow = (() => {{ const showArchivedEntry = true; return {cond}; }})();\n"
        f"const withoutRow = (() => {{ const showArchivedEntry = false; return {cond}; }})();\n"
        "assert.deepEqual([withRow, withoutRow], [false, true]);\n"
    )
    assert 'v-if="showArchivedEntry"' in html
    assert re.search(r"^\s+showArchivedEntry,\s*$", html, re.MULTILINE)
    assert re.search(r"^\s+searchActive,\s*$", html, re.MULTILINE)


def test_the_entry_shows_only_in_the_all_chats_view_without_a_search() -> None:
    run_node(
        _script(
            """
    assert.equal(showArchivedEntry.value, false, 'no archived chats, no row');
    archivedCount.value = 1;
    assert.equal(showArchivedEntry.value, true);
    navStack.value.push({ type: 'chatList', filter: 'archived' });
    assert.equal(showArchivedEntry.value, false, 'not inside the archived list');
    navStack.value.pop();
    searchQuery.value = 'query';
    assert.equal(showArchivedEntry.value, false, 'a search hides the row');
    searchQuery.value = '   ';
    assert.equal(showArchivedEntry.value, true, 'spaces only is not a search');
"""
        )
    )


def test_an_all_chats_reload_refreshes_the_archived_count_both_ways() -> None:
    run_node(
        _script(
            """
    MAIN = [{ ref: 'Test Chat 1' }]; ARCHIVED = [];
    await loadChats(); await settle();
    assert.equal(archivedCount.value, 0);
    assert.equal(showArchivedEntry.value, false);

    // The last main chat gets archived: the next All Chats reload shows the
    // row beside the empty list, not "No chats yet".
    MAIN = []; ARCHIVED = [{ ref: 'Test Chat 1' }];
    await loadChats(); await settle();
    assert.equal(archivedCount.value, 1, 'count must go up from 0 with the list');
    assert.equal(showArchivedEntry.value, true);

    // Everything is unarchived: the row must go, not lead to an empty list.
    MAIN = [{ ref: 'Test Chat 1' }]; ARCHIVED = [];
    await loadChats(); await settle();
    assert.equal(archivedCount.value, 0, 'count must go back down to 0');
    assert.equal(showArchivedEntry.value, false);
"""
        )
    )


def test_the_archived_view_keeps_its_count_true() -> None:
    run_node(
        _script(
            """
    archivedCount.value = 2; ARCHIVED = [];
    navStack.value.push({ type: 'chatList', filter: 'archived' });
    const before = countRequests();
    await loadChats();
    assert.equal(archivedCount.value, 0, 'the archived list total is the count');
    assert.equal(countRequests(), before, 'the archived list already carries the count');
"""
        )
    )


def test_a_late_count_answer_cannot_overwrite_a_newer_one() -> None:
    run_node(
        _script(
            """
    ARCHIVED = [{ ref: 'Test Chat 1' }];
    await loadChats(); await settle();
    assert.equal(archivedCount.value, 1);

    // Two All Chats reloads overlap and everything is unarchived between
    // them; the older count answer arrives last.
    COUNT_DELAY = 30; loadChats();
    ARCHIVED = []; COUNT_DELAY = 5; loadChats();
    await settle(); await settle();
    assert.equal(archivedCount.value, 0, 'the older count answer must not win');

    // The same with the archived list's total: Archived Chats opens (slow),
    // the viewer goes back, a chat is archived meanwhile, and the stale total lands last.
    LIST_DELAY = 30; navStack.value.push({ type: 'chatList', filter: 'archived' }); loadChats();
    navStack.value.pop(); LIST_DELAY = 0;
    ARCHIVED = [{ ref: 'Test Chat 1' }]; loadChats();
    await settle(); await settle();
    assert.equal(archivedCount.value, 1, 'the stale archived total must not win');
"""
        )
    )


def test_a_hanging_count_does_not_hold_the_chat_list() -> None:
    run_node(
        _script(
            """
    MAIN = [{ ref: 'Test Chat 1' }]; COUNT_DELAY = null;
    const painted = await Promise.race([loadChats().then(() => true), later(100, false)]);
    assert.ok(painted, 'loadChats must not wait for the count');
    assert.equal(loadingChats.value, false);
    assert.deepEqual(chats.value, [{ ref: 'Test Chat 1' }]);
"""
        )
    )


def test_pages_and_folders_do_not_refetch_the_count() -> None:
    run_node(
        _script(
            """
    MAIN = Array.from({ length: 50 }, (_, i) => ({ ref: `Test Chat ${i}` })); MORE = true;
    await loadChats(); await settle();
    assert.equal(countRequests(), 1);

    await loadChats(true); await settle();
    assert.equal(countRequests(), 1, 'a next page is not a reload');

    navStack.value.push({ type: 'chatList', filter: { folderId: 7 } });
    await loadChats(); await settle();
    assert.equal(countRequests(), 1, 'a folder view has no Archived Chats row');
"""
        )
    )


def test_a_search_of_only_spaces_still_loads_the_next_page() -> None:
    run_node(
        _script(
            """
    MAIN = Array.from({ length: 50 }, (_, i) => ({ ref: `Test Chat ${i}` })); MORE = true;
    await loadChats();
    setupInfiniteScroll(); await settle();
    const observer = OBSERVERS[OBSERVERS.length - 1];

    // A real query hides the main list: no next page from either entry.
    searchQuery.value = 'x';
    loadMoreChats(); observer.callback([{ isIntersecting: true }]); await settle();
    assert.equal(pageRequests(50), 0, 'a real search must not page the main list');

    // Spaces only is not a search: the main list shows, so it must page.
    searchQuery.value = '   ';
    observer.callback([{ isIntersecting: true }]); await settle();
    assert.equal(pageRequests(50), 1, 'the observer must load the next page');
    loadMoreChats(); await settle();
    assert.equal(pageRequests(100), 1, 'loadMoreChats must load the next page');
""",
            infinite_scroll=True,
        )
    )


def test_the_observer_follows_a_rebuilt_sentinel() -> None:
    run_node(
        _script(
            """
    // A sentinel swap before the observer exists must not throw.
    setSentinel({ id: 'early sentinel' });
    MAIN = Array.from({ length: 50 }, (_, i) => ({ ref: `Test Chat ${i}` })); MORE = true;
    await loadChats();
    setupInfiniteScroll(); await settle();
    const observer = OBSERVERS[OBSERVERS.length - 1];
    assert.ok(observer.targets.has(infiniteScrollSentinel.value));

    // A reload or a search removes the sentinel and builds a new element.
    const old = infiniteScrollSentinel.value;
    setSentinel(null);
    const rebuilt = { id: 'rebuilt sentinel' };
    setSentinel(rebuilt);
    assert.ok(observer.targets.has(rebuilt), 'the observer must watch the rebuilt sentinel');
    assert.ok(!observer.targets.has(old), 'the removed sentinel is no longer watched');
""",
            infinite_scroll=True,
        )
    )


def test_the_sentinel_follows_the_trimmed_search() -> None:
    html = template()
    match = re.search(r'<div v-if="([^"]*)"\s+ref="infiniteScrollSentinel"', html)
    assert match is not None
    sentinel = match.group(1)
    cases = ["", "   ", "x"]
    run_node(
        "const out = [];\n"
        f"for (const q of {json.dumps(cases)}) {{\n"
        "  const searchQuery = q; const searchActive = q.trim().length > 0; const hasMoreChats = true;\n"
        f"  out.push(Boolean({sentinel}));\n"
        "}\n"
        "require('node:assert/strict').deepEqual(out, [true, true, false]);\n"
    )


def test_page_load_no_longer_awaits_a_separate_count() -> None:
    # loadChats fetches the count itself; the sign-in paths must not await it again.
    html = template()
    assert "await loadArchivedCount()" not in html
