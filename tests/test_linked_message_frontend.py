"""Opening a shared message link: it lands on the message, centered, without blocking the app.

The real link code (URL parsing, the open, the abandon-on-pick rule, the single sign-on
carry) and the real jump helpers are lifted out of the template and run under node with
stubbed browser objects. Template checks pin where they are wired in.
"""

import re

from frontend_node_harness import ENGLISH_T, block, run_node, template

LINK_PRELUDE = (
    r"""
"use strict";
const assert = require('node:assert/strict');
const ref = value => ({ value });
let currentUrl = 'http://localhost/';
const location = { get href() { return currentUrl; } };
const history = {
    state: null,
    replaceState(state, title, url) { currentUrl = new URL(url, currentUrl).href; },
};
const TOASTS = [];
const showToast = (message) => TOASTS.push(message);
"""
    + ENGLISH_T
    + r"""
const console = { log: () => {}, error: () => {}, warn: () => {} };
const chats = ref([]);
const jumpTarget = ref({ chatId: 1, id: 2 });
let holdStops = 0;
let stopHoldingJumpTarget = () => { holdStops += 1; };
let appGuardSuppressed = false;
let guardSyncs = 0;
const syncAppGuard = () => { guardSyncs += 1; };
// The search walk a view pick ends (none here).
let walkPicking = false;
const hitWalk = ref(null);
const endHitWalk = () => { hitWalk.value = null; };
// Test-controlled server and selectChat.
let CHAT_STATUS = 200;
let CHAT_THROWS = false;
// The context answer a forum link reads its topic from.
let CONTEXT_STATUS = 200;
let CONTEXT_ROWS = [];
const fetch = async (url) => {
    if (url.endsWith('/context')) {
        return { ok: CONTEXT_STATUS === 200, status: CONTEXT_STATUS, json: async () => ({ messages: CONTEXT_ROWS }) };
    }
    if (CHAT_THROWS) throw new Error('offline');
    return { ok: CHAT_STATUS === 200, status: CHAT_STATUS, json: async () => ({ id: Number(url.split('/').pop()), title: 'Test Chat 1' }) };
};
const PICKS = [];
let OUTCOME = 'landed';
let PICK_GATE = null;
const selectChat = async (chat, opts = {}) => {
    noteViewPick();
    PICKS.push([chat.id, opts.targetMsgId ?? null]);
    if (PICK_GATE) await PICK_GATE;
    return opts.targetMsgId ? OUTCOME : undefined;
};
const topics = ref([{ id: 1, title: 'General' }, { id: 77, title: 'Releases' }]);
const TOPIC_PICKS = [];
const selectTopic = async (chat, topic, opts = {}) => {
    noteViewPick();
    TOPIC_PICKS.push([chat.id, topic.id, topic.title, opts.targetRow ? opts.targetRow.id : null]);
    return opts.targetRow ? OUTCOME : undefined;
};
"""
)


def _link_script(body: str) -> str:
    html = template()
    return "\n".join(
        [
            LINK_PRELUDE,
            block(html, "const linkInUrl = () =>", "// Single sign-on returns"),
            block(html, "// The shared link being opened", "// Auth check on mount"),
            # The outline and hold timers would keep node alive for seconds: exit when done.
            "(async () => {\n"
            + body
            + "\n})().catch(e => { process.stderr.write(`${e.stack}\\n`); process.exitCode = 1; })"
            ".finally(() => process.exit());",
        ]
    )


def test_the_three_link_forms_are_read_from_the_address_bar() -> None:
    run_node(
        _link_script(
            """
const read = (url) => { currentUrl = url; return linkInUrl(); };
assert.deepEqual(read('http://localhost/?chat=-1001&msg=5'), { chat: '-1001', msg: '5' });
assert.deepEqual(read('http://localhost/chat/-1001?msg=5'), { chat: '-1001', msg: '5' });
assert.deepEqual(read('http://localhost/chat/42'), { chat: '42', msg: null });
assert.deepEqual(read('http://localhost/?redirect=' + encodeURIComponent('/chat/-1001?msg=5')), { chat: '-1001', msg: '5' });
assert.equal(read('http://localhost/?redirect=' + encodeURIComponent('/admin')), null, 'only a chat path is a link');
assert.equal(read('http://localhost/?q=1'), null);

currentUrl = 'http://localhost/chat/-1001?msg=5&keep=1';
dropLinkFromUrl();
assert.equal(currentUrl, 'http://localhost/?keep=1', 'the path and the link fields go, the rest stays');
assert.equal(linkParamsDropped, true);
"""
        )
    )


def test_an_opened_link_lands_and_leaves_the_address_bar() -> None:
    run_node(
        _link_script(
            """
chats.value = [{ id: -1001 }];
currentUrl = 'http://localhost/?chat=-1001&msg=5';
const opening = openLinkedMessage(linkInUrl());
assert.equal(appGuardSuppressed, true, 'the Back guard waits while the link is in the URL');
await opening;
assert.deepEqual(PICKS, [[-1001, 5]]);
assert.equal(currentUrl, 'http://localhost/');
assert.deepEqual(TOASTS, []);
assert.equal(pendingLink, null);
assert.equal(appGuardSuppressed, false);
assert.equal(guardSyncs, 1, 'the guard arms once the URL is clean');
"""
        )
    )


def test_a_message_the_archive_does_not_have_says_so_once() -> None:
    run_node(
        _link_script(
            """
chats.value = [{ id: -1001 }];
OUTCOME = 'missing';
currentUrl = 'http://localhost/?chat=-1001&msg=5';
await openLinkedMessage(linkInUrl());
assert.deepEqual(TOASTS, ['Linked message unavailable']);
assert.equal(currentUrl, 'http://localhost/', 'nothing to retry, so the link goes');
"""
        )
    )


def test_a_failure_on_the_way_keeps_the_link_for_a_refresh() -> None:
    run_node(
        _link_script(
            """
chats.value = [{ id: -1001 }];
OUTCOME = 'failed';
currentUrl = 'http://localhost/?chat=-1001&msg=5';
await openLinkedMessage(linkInUrl());
assert.equal(currentUrl, 'http://localhost/?chat=-1001&msg=5', 'the window failed to load: keep the link');
assert.equal(TOASTS.length, 1);

// A chat outside the loaded list: the server fails, then the network.
chats.value = [];
TOASTS.length = 0;
CHAT_STATUS = 500;
await openLinkedMessage(linkInUrl());
assert.equal(currentUrl, 'http://localhost/?chat=-1001&msg=5');
CHAT_THROWS = true;
await openLinkedMessage(linkInUrl());
assert.equal(currentUrl, 'http://localhost/?chat=-1001&msg=5');
assert.equal(TOASTS.length, 2);
assert.equal(appGuardSuppressed, false, 'a failed link still releases the Back guard');

// The archive answers that the chat is not there for this viewer: the link goes.
CHAT_THROWS = false;
CHAT_STATUS = 404;
TOASTS.length = 0;
await openLinkedMessage(linkInUrl());
assert.deepEqual(TOASTS, ['Chat not found or access denied']);
assert.equal(currentUrl, 'http://localhost/');
"""
        )
    )


def test_a_chat_outside_the_loaded_list_is_fetched_without_waiting_for_the_list() -> None:
    run_node(
        _link_script(
            """
chats.value = [];
currentUrl = 'http://localhost/chat/-1001?msg=5';
await openLinkedMessage(linkInUrl());
assert.deepEqual(PICKS, [[-1001, 5]]);
assert.equal(currentUrl, 'http://localhost/');
"""
        )
    )


def test_unusable_ids_open_the_chat_or_say_so() -> None:
    run_node(
        _link_script(
            """
chats.value = [{ id: 7 }];
currentUrl = 'http://localhost/?chat=7&msg=abc';
await openLinkedMessage(linkInUrl());
assert.deepEqual(PICKS, [[7, null]], 'a message id that cannot match opens the newest page');
assert.equal(currentUrl, 'http://localhost/');

currentUrl = 'http://localhost/?chat=not-a-chat';
await openLinkedMessage(linkInUrl());
assert.equal(PICKS.length, 1, 'no chat to open');
assert.deepEqual(TOASTS, ['Chat not found or access denied']);
assert.equal(currentUrl, 'http://localhost/');
"""
        )
    )


def test_the_reader_picking_another_view_abandons_the_link() -> None:
    run_node(
        _link_script(
            """
chats.value = [{ id: -1001 }];
currentUrl = 'http://localhost/?chat=-1001&msg=5';
let release;
PICK_GATE = new Promise(resolve => { release = resolve; });
const opening = openLinkedMessage(linkInUrl());
await Promise.resolve();
assert.ok(pendingLink, 'the link is opening');
assert.equal(currentUrl, 'http://localhost/?chat=-1001&msg=5', "the link's own pick does not abandon it");

noteViewPick();  // the reader opens another chat
assert.equal(pendingLink, null);
assert.equal(currentUrl, 'http://localhost/', 'a refresh must not reopen a link the reader left');
assert.equal(jumpTarget.value, null, 'a pick ends the outline');
assert.ok(holdStops >= 1, 'and the centering');

OUTCOME = 'missing';
release();
await opening;
assert.deepEqual(TOASTS, [], 'a left link says nothing more');
"""
        )
    )


def test_a_forum_link_lands_inside_the_topic_that_holds_the_message() -> None:
    run_node(
        _link_script(
            """
chats.value = [{ id: -1009, is_forum: true }];
CONTEXT_ROWS = [{ id: 4, reply_to_top_id: 77 }, { id: 5, reply_to_top_id: 77, date: '2026-01-01T10:00:00' }];
currentUrl = 'http://localhost/?chat=-1009&msg=5';
await openLinkedMessage(linkInUrl());
assert.deepEqual(PICKS, [[-1009, null]], 'the topic list opens first');
assert.deepEqual(TOPIC_PICKS, [[-1009, 77, 'Releases', 5]], 'then the topic, on a window around the message');
assert.equal(currentUrl, 'http://localhost/');
assert.deepEqual(TOASTS, []);

// A message from before the chat became a forum lives in General.
CONTEXT_ROWS = [{ id: 6, reply_to_top_id: null }];
currentUrl = 'http://localhost/?chat=-1009&msg=6';
await openLinkedMessage(linkInUrl());
assert.deepEqual(TOPIC_PICKS[1], [-1009, 1, 'General', 6]);
"""
        )
    )


def test_a_forum_link_says_when_the_message_is_missing_and_keeps_a_failed_one() -> None:
    run_node(
        _link_script(
            """
chats.value = [{ id: -1009, is_forum: true }];
CONTEXT_STATUS = 403;
currentUrl = 'http://localhost/?chat=-1009&msg=5';
await openLinkedMessage(linkInUrl());
assert.deepEqual(TOPIC_PICKS, [], 'no topic to open');
assert.deepEqual(TOASTS, ['Linked message unavailable']);
assert.equal(currentUrl, 'http://localhost/');

CONTEXT_STATUS = 500;
TOASTS.length = 0;
currentUrl = 'http://localhost/?chat=-1009&msg=5';
await openLinkedMessage(linkInUrl());
assert.equal(currentUrl, 'http://localhost/?chat=-1009&msg=5', 'a server error keeps the link for a refresh');
assert.equal(TOASTS.length, 1);
"""
        )
    )


def test_a_topic_window_pages_by_the_topics_own_cursors() -> None:
    html = template()
    window = html[html.index("const fetchTopicWindow = async (chatId, topicId, row) => {") :][:900]
    assert "topic_id=${topicId}" in window
    assert "before_date=${date}&before_id=${Number(row.id) + 1}" in window
    assert "after_date=${date}&after_id=${Number(row.id)}" in window
    start = html.index("const selectTopic = async (chat, topic, opts = {}) => {")
    topic = html[start : html.index("const folderFilterLabel", start)]
    assert "await fetchTopicWindow(chat.id, topic.id, row)" in topic
    assert "return found ? 'landed' : 'missing'" in topic
    newer = html[html.index("const loadNewerMessages = async () => {") :][:1500]
    assert "url += `&topic_id=${nav.topicId}`" in newer, "a topic's newer pages stay in the topic"


def test_single_sign_on_carries_the_link_once() -> None:
    html = template()
    sso = block(html, "// Single sign-on returns", "// The shared link being opened")
    prelude = LINK_PRELUDE + "\n" + block(html, "const linkInUrl = () =>", "// Single sign-on returns")
    store = """
const STORE = {};
const sessionStorage = {
    getItem: k => (k in STORE ? STORE[k] : null),
    setItem: (k, v) => { STORE[k] = String(v); },
    removeItem: k => { delete STORE[k]; },
};
"""
    run_node(
        prelude
        + store
        + """
currentUrl = 'http://localhost/chat/-1001?msg=5';
"""
        + sso
        + """
rememberSsoLink();
const saved = JSON.parse(STORE.archive_sso_link);
assert.deepEqual([saved.chat, saved.msg], ['-1001', '5']);
assert.ok(saved.expires > Date.now());
"""
    )
    # The provider returns to the root: the saved link comes back, once.
    run_node(
        prelude
        + store
        + """
STORE.archive_sso_link = JSON.stringify({ chat: '-1001', msg: '5', expires: Date.now() + 60000 });
"""
        + sso
        + """
assert.equal(currentUrl, 'http://localhost/?chat=-1001&msg=5');
assert.equal(STORE.archive_sso_link, undefined, 'consumed on return');
"""
    )
    # Expired or malformed entries are dropped, never written into the URL.
    for saved in (
        "{ chat: '-1001', msg: '5', expires: Date.now() - 1 }",
        "{ chat: 'javascript:alert(1)', msg: null, expires: Date.now() + 60000 }",
        "{ chat: '-1001', msg: '5x', expires: Date.now() + 60000 }",
    ):
        run_node(
            prelude
            + store
            + f"STORE.archive_sso_link = JSON.stringify({saved});\n"
            + sso
            + """
assert.equal(currentUrl, 'http://localhost/');
assert.equal(STORE.archive_sso_link, undefined);
"""
        )


JUMP_PRELUDE = r"""
"use strict";
const assert = require('node:assert/strict');
const ref = value => ({ value });
const nextTick = fn => Promise.resolve().then(fn);
const LISTENERS = [];
const window = { addEventListener: (name, fn, opts) => { LISTENERS.push({ name, fn, opts }); opts.signal.addEventListener('abort', () => { LISTENERS.splice(LISTENERS.findIndex(l => l.fn === fn), 1); }); } };
const OBSERVERS = [];
class ResizeObserver {
    constructor(cb) { this.cb = cb; this.targets = []; this.live = true; OBSERVERS.push(this); }
    observe(el) { this.targets.push(el); }
    disconnect() { this.live = false; }
}
// A pane 400px tall at the top of the page. Elements report their box relative to
// the pane's scroll position, as a browser does.
const element = (id, attr, top, height) => ({ id, attr, top, height,
    getBoundingClientRect() { return { top: this.top - pane.scrollTop, height: this.height }; } });
const ELEMENTS = [];
const SCROLLS = [];
const pane = {
    scrollTop: 0, clientHeight: 400, children: [{}, {}],
    getBoundingClientRect: () => ({ top: 0, height: 400 }),
    querySelector(selector) {
        const m = selector.match(/^\[(data-[a-z-]+)="(-?\d+)"\]$/);
        return ELEMENTS.find(e => e.attr === m[1] && String(e.id) === m[2]) || null;
    },
    scrollTo({ top, behavior }) { SCROLLS.push(behavior); this.scrollTop = top; },
};
const messagesContainer = ref(pane);
const selectedChat = ref({ id: 1 });
const sortedMessages = ref([{ id: 5 }, { id: 6 }, { id: 7, grouped: true }]);
const isDeletedFolded = () => false;
const openDeletedMessages = ref({});
const deletedKey = m => m.id;
let pendingLink = null;
"""


def _jump_script(body: str) -> str:
    html = template()
    return "\n".join(
        [
            JUMP_PRELUDE,
            block(html, "const scrollToMessage = (msgId) => {", "// Local nav topic id, mirroring"),
            # The outline and hold timers would keep node alive for seconds: exit when done.
            "(async () => {\n"
            + body
            + "\n})().catch(e => { process.stderr.write(`${e.stack}\\n`); process.exitCode = 1; })"
            ".finally(() => process.exit());",
        ]
    )


def test_a_shared_link_lands_centered_at_once_and_holds_while_the_page_settles() -> None:
    run_node(
        _jump_script(
            """
const row = element(5, 'data-msg-id', 1000, 100);
ELEMENTS.push(row);
pendingLink = { chatId: 1, messageId: 5 };
assert.equal(await scrollToMessage(5), true);
assert.deepEqual(SCROLLS, [], 'no smooth scroll for a shared link');
assert.equal(pane.scrollTop, 1000 - 150, 'centered: (400 - 100) / 2 above the row');
assert.equal(isJumpTarget(5), true, 'outlined');

// A picture above loads and pushes the row down: the hold centers it again.
row.top = 1300;
OBSERVERS[0].cb();
assert.equal(pane.scrollTop, 1300 - 150);

// The reader's first input ends the hold.
LISTENERS.find(l => l.name === 'wheel').fn();
assert.equal(OBSERVERS[0].live, false);
assert.equal(LISTENERS.length, 0, 'the input listeners go with it');
"""
        )
    )


def test_a_row_taller_than_the_pane_lands_with_its_top_at_the_top() -> None:
    run_node(
        _jump_script(
            """
ELEMENTS.push(element(5, 'data-msg-id', 1000, 900));
pendingLink = { chatId: 1, messageId: 5 };
await scrollToMessage(5);
assert.equal(pane.scrollTop, 1000);
"""
        )
    )


def test_other_jumps_scroll_and_an_album_member_centers_its_picture() -> None:
    run_node(
        _jump_script(
            """
ELEMENTS.push(element(5, 'data-msg-id', 1000, 100));
ELEMENTS.push(element(7, 'data-album-message-id', 2000, 100));
assert.equal(await scrollToMessage(7), true);
assert.equal(SCROLLS.length, 1, 'a reply quote or search hit keeps its scroll');
assert.equal(OBSERVERS.length, 0, 'and does not hold');
assert.equal(pane.scrollTop, 2000 - 200 + 50, 'the picture, not the row, is centered');
assert.equal(isJumpTarget(7), true);
"""
        )
    )


def test_the_outline_belongs_to_one_chat_and_a_missing_row_reports_false() -> None:
    run_node(
        _jump_script(
            """
ELEMENTS.push(element(6, 'data-msg-id', 500, 50));
await scrollToMessage(6);
assert.equal(isJumpTarget(6), true);
selectedChat.value = { id: 2 };
assert.equal(isJumpTarget(6), false, 'message ids repeat across chats');
assert.equal(await scrollToMessage(99), false, 'not on the page');
sortedMessages.value = [{ id: 8 }];
assert.equal(await scrollToMessage(8), false, 'loaded but not drawn');
"""
        )
    )


def test_views_and_the_jump_are_wired_into_the_template() -> None:
    html = template()
    # The loading screen replaces the sign-in flash; the form stays mounted on sign-in.
    assert '<div id="app" v-cloak' in html
    assert "[v-cloak] { display: none !important; }" in html
    assert re.search(r'<div v-if="checkingSession"[\s\S]{0,400}?<div v-else-if="!isAuthenticated"', html)
    assert 'href="/api/oidc/login" @click="rememberSsoLink"' in html
    # Every view pick runs noteViewPick first.
    for head in (
        "const selectChat = async (chat, opts = {}) => {",
        "const selectTopic = async (chat, topic, opts = {}) => {",
        "const closeChat = () => {",
    ):
        start = html.index(head) + len(head)
        assert html[start : start + 80].strip().startswith("noteViewPick()"), head
    # The context window lands before the header figures arrive.
    context_start = html.index("let contextStatus = 0")
    context = html[context_start : html.index("return found ? 'landed' : 'missing'", context_start)]
    assert "await loadChatStats" not in context and "await loadPinnedMessages" not in context
    assert "void loadChatStats(chat.id)" in context
    # Both sign-in paths start the link before the sidebar's chat list.
    assert html.count("const linkOpening = link ? stats.then(() => openLinkedMessage(link)) : null\n") == 2
    for match in re.finditer(r"const linkOpening = link \? stats\.then", html):
        assert html.index("await loadChats()", match.start()) > match.start()
    # The outline is a reactive class on the row, the album picture and the service line.
    assert "isJumpTarget(msg.id) && !isFirstInAlbum(msg, index) ? 'jump-target' : ''" in html
    assert ':data-album-message-id="albumMsg.id"' in html
    assert ":class=\"{ 'jump-target': isJumpTarget(albumMsg.id) }\"" in html
    assert ':data-msg-id="msg.id" :class="{ \'jump-target\': isJumpTarget(msg.id) }"' in html
    assert "loadingAuth, checkingSession, rememberSsoLink, isJumpTarget," in html
