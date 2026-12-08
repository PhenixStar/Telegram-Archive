"""The app's Back guard: a phone's Back closes one view and stays in the archive.

The viewer renders chat list, chat, topics, panels and modals by swapping Vue state, so
without a history entry a phone's Back button leaves the whole document. On a phone the
viewer keeps ONE guard entry while any back-able view is open; Back consumes it, closes
the topmost view, and re-arms if more remain. An in-app close button mutates state as
before, and the watcher drops the guard when the last view closes.

The real guard block and the real chat closers are lifted out of the template and run
under node against a simulated session history.
"""

import json
import re

from frontend_node_harness import INDEX_HTML, block, const_function, run_node, template

GUARD_START = "                // ---- App Back / browser history"
GUARD_END = "                return {"

PRELUDE = r"""
"use strict";
const assert = require('node:assert/strict');
const ref = value => ({ value });
const reactive = value => value;
const computed = getter => ({ get value() { return getter(); } });
const watched = [];
const watch = (source, cb) => watched.push({ source, cb });
const historyCalls = { pushes: 0, backs: 0, states: [] };
// A session history like Chromium's: one list of entries and the one the page
// is on. history.back() is asynchronous, and its target is fixed when it is
// called: a pushState before the popstate arrives does not move it.
const entries = [{ state: null, url: 'http://localhost/' }];
let entryIndex = 0;
const pendingBacks = [];
let leftApp = false;
let popstateHandler = null;
const window = {
    history: {
        get state() { return entries[entryIndex].state; },
        pushState(state, title, url) {
            const next = url ? new URL(url, location.href).href : location.href;
            entries.splice(entryIndex + 1);
            entries.push({ state, url: next });
            entryIndex += 1;
            historyCalls.pushes += 1;
            historyCalls.states.push(state);
        },
        replaceState(state, title, url) {
            const next = url ? new URL(url, location.href).href : location.href;
            entries[entryIndex] = { state, url: next };
        },
        back() {
            historyCalls.backs += 1;
            pendingBacks.push(entryIndex - 1);
        },
    },
    addEventListener(type, fn) {
        if (type === 'popstate') popstateHandler = fn;
    },
};
const location = { get href() { return entries[entryIndex].url; } };
const history = window.history;
const goTo = (target) => {
    if (target < 0) { leftApp = true; return; }
    if (target >= entries.length) return;
    entryIndex = target;
    popstateHandler({ state: entries[entryIndex].state });
};
// The popstate events of the page's own history.back() calls arrive.
const deliverHistory = () => {
    while (pendingBacks.length) goTo(pendingBacks.shift());
};
// The reader presses Back (or Forward) once the page is idle.
const pressBack = () => { deliverHistory(); goTo(entryIndex - 1); deliverHistory(); };
const pressForward = () => { deliverHistory(); goTo(entryIndex + 1); deliverHistory(); };

// The fork's views, with closers that clear their own state.
const windowWidth = ref(375);
const contextMenu = reactive({ visible: false });
const closeContextMenu = () => { contextMenu.visible = false; };
const lightboxOpen = ref(false);
const closeLightbox = () => { lightboxOpen.value = false; };
const voiceSampleDialog = reactive({ show: false });
const showSettingsModal = ref(false);
const showDatePickerModal = ref(false);
const closeDatePicker = () => { showDatePickerModal.value = false; };
const showExportRangeModal = ref(false);
const showExportMenu = ref(false);
const folderDropdownOpen = ref(false);
const profileDropdownOpen = ref(false);
const tagView = ref(null);
const closeTagView = () => { tagView.value = null; };
const versionsMessage = ref(null);
const closeVersionsPanel = () => { versionsMessage.value = null; };
const showChangesFeed = ref(false);
const showProfilePanel = ref(false);
const rightDockOpen = ref(false);
const selectedChat = ref(null);
const messages = ref([]);
const searchBarVisible = ref(false);
const MSG_SEARCH_CLEARS = [];
const clearMsgSearch = () => { MSG_SEARCH_CLEARS.push(selectedChat.value); searchBarVisible.value = false; };
const deletedOnly = ref(false);
const editedOnly = ref(false);
const closeDeletedOnly = async () => { deletedOnly.value = false; };
const closeEditedOnly = async () => { editedOnly.value = false; };
const showPinnedOnly = ref(false);
const closePinnedView = () => { showPinnedOnly.value = false; };
let chatVersion = 0;
let refreshStops = 0;
const stopMessageRefresh = () => { refreshStops += 1; };
const loadChats = () => {};
const navStack = ref([{ type: 'chatList', filter: 'all' }]);
const currentNav = computed(() => navStack.value[navStack.value.length - 1]);
let searchDebounceTimer = null;
const searchQuery = ref('');
const searchActive = computed(() => searchQuery.value.trim().length > 0);
const searchResults = ref([]);
const globalMessageResults = ref([]);
const globalSearchTotal = ref(0);
const searchLoading = ref(false);
// The jump and link state closeChat's view pick touches.
const jumpTarget = ref(null);
let stopHoldingJumpTarget = () => {};
let pendingLink = null;
let linkPicking = false;
// A search walk: its bar sits over the chat.
let walkPicking = false;
const hitWalk = ref(null);
const endHitWalk = () => { hitWalk.value = null; };
const closeHitWalk = () => { hitWalk.value = null; };
const runAppWatch = () => {
    const watcher = watched[0];
    watcher.cb(watcher.source.value);
};
"""


def _guard_script(body: str, history: str = "") -> str:
    """The real closers and guard code between the prelude and ``body``.

    ``history`` runs before the guard code, so it sets the history the page starts on,
    as after a reload.
    """
    html = template()
    return "\n".join(
        [
            PRELUDE,
            # The real link state the guard reads: the URL parser, dropLinkFromUrl and
            # the flag it sets when the link leaves the address bar.
            block(html, "const linkInUrl = () =>", "// Single sign-on returns"),
            const_function(html, "noteViewPick"),
            const_function(html, "navigateBack"),
            const_function(html, "navigateBackToChats"),
            const_function(html, "closeChat"),
            const_function(html, "closeTopic"),
            const_function(html, "onMobileChatHeaderBack"),
            history,
            block(html, GUARD_START, GUARD_END),
            "try {\n" + body + "\n} catch (error) { process.stderr.write(`${error.stack}\\n`); process.exitCode = 1; }",
        ]
    )


def test_lightbox_video_plays_inline_on_a_phone() -> None:
    # Without playsinline a phone can take the video fullscreen on open, and the
    # first Back then only leaves fullscreen.
    html = template()
    video = block(html, "<!-- Video -->", "<!-- Media Info -->")
    assert "controls autoplay playsinline" in video


def test_the_manifest_names_its_scope() -> None:
    manifest = json.loads((INDEX_HTML.parents[1] / "static" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["id"] == "/"
    assert manifest["scope"] == "/"
    assert manifest["start_url"] == "/"


def test_one_guard_covers_a_chat_panel_and_lightbox_in_order() -> None:
    run_node(
        _guard_script(
            """
selectedChat.value = { id: 1 };
runAppWatch();
assert.equal(historyCalls.pushes, 1, 'opening a chat should arm exactly one guard');

showProfilePanel.value = true;
runAppWatch();
assert.equal(historyCalls.pushes, 1, 'a panel must reuse the open guard');

lightboxOpen.value = true;
runAppWatch();
assert.equal(historyCalls.pushes, 1, 'a lightbox must reuse the open guard');

pressBack();  // Back: lightbox
assert.equal(lightboxOpen.value, false);
assert.equal(historyCalls.pushes, 2, 'the guard is re-armed while the chat remains');
assert.equal(showProfilePanel.value, true);

pressBack();  // Back: profile panel
assert.equal(showProfilePanel.value, false);
assert.equal(historyCalls.pushes, 3);

pressBack();  // Back: chat
assert.equal(selectedChat.value, null);
assert.equal(historyCalls.pushes, 3, 'the last view must not re-arm a guard');

pressBack();  // Back at root: no app view to close, so it leaves
assert.equal(leftApp, true);
assert.equal(historyCalls.pushes, 3);
assert.equal(historyCalls.backs, 0);
"""
        )
    )


def test_a_wide_screen_keeps_the_browsers_own_back() -> None:
    run_node(
        _guard_script(
            """
windowWidth.value = 1280;
selectedChat.value = { id: 1 };
lightboxOpen.value = true;
runAppWatch();
assert.equal(hasAppBack.value, false);
assert.equal(historyCalls.pushes, 0, 'a desktop window arms no guard');

// Narrowed to a phone with the chat open: the guard arms. Widened again: it drops.
windowWidth.value = 375;
runAppWatch();
assert.equal(historyCalls.pushes, 1);
windowWidth.value = 1280;
runAppWatch();
assert.equal(historyCalls.backs, 1);
"""
        )
    )


def test_in_app_close_keeps_the_guard_until_the_last_view_closes() -> None:
    run_node(
        _guard_script(
            """
selectedChat.value = { id: 1 };
runAppWatch();
showProfilePanel.value = true;
runAppWatch();
assert.equal(historyCalls.pushes, 1);

// Closing the panel while the chat remains must not pop the guard.
showProfilePanel.value = false;
runAppWatch();
assert.equal(historyCalls.backs, 0);
assert.equal(appGuardActive, true);

// Closing the last view drops the guard with one history.back().
onMobileChatHeaderBack();
runAppWatch();
assert.equal(historyCalls.backs, 1);
assert.equal(appGuardActive, false);
assert.equal(appGuardClosing, true);

deliverHistory();  // the echo from our own history.back()
assert.equal(appGuardClosing, false);
assert.equal(historyCalls.backs, 1, 'the echo must not drop a second entry');
"""
        )
    )


def test_back_closes_a_root_modal_without_rearming() -> None:
    run_node(
        _guard_script(
            """
showSettingsModal.value = true;
runAppWatch();
assert.equal(historyCalls.pushes, 1);

pressBack();
assert.equal(showSettingsModal.value, false);
assert.equal(historyCalls.pushes, 1, 'nothing remained, so no new guard');
assert.equal(historyCalls.backs, 0);
"""
        )
    )


def test_search_and_pinned_views_are_backable() -> None:
    run_node(
        _guard_script(
            """
searchQuery.value = 'holiday';
searchResults.value = [{ id: 1 }];
runAppWatch();
assert.equal(historyCalls.pushes, 1);
pressBack();
assert.equal(searchQuery.value, '', 'Back must clear the chat-list search');
assert.deepEqual(searchResults.value, []);
assert.equal(historyCalls.pushes, 1, 'root has no guard to re-arm');

selectedChat.value = { id: 1 };
showPinnedOnly.value = true;
runAppWatch();
assert.equal(historyCalls.pushes, 2);
pressBack();
assert.equal(showPinnedOnly.value, false);
assert.equal(historyCalls.pushes, 3, 'the chat is still open');
pressBack();
assert.equal(selectedChat.value, null);
assert.equal(historyCalls.pushes, 3);
"""
        )
    )


def test_a_suppressed_guard_waits_for_the_link_to_leave_the_url() -> None:
    run_node(
        _guard_script(
            """
selectedChat.value = { id: 1 };
appGuardSuppressed = true;
ensureAppGuard();
assert.equal(historyCalls.pushes, 0, 'the deep link must be scrubbed before the guard');
appGuardSuppressed = false;
syncAppGuard();
assert.equal(historyCalls.pushes, 1);
"""
        )
    )


def test_every_view_in_the_back_table_arms_the_guard_and_back_closes_it() -> None:
    # hasAppBack and handleAppBack read one table. Each view below, opened on its own
    # (with the chat it lives in), is the top entry of that table, arms the guard, and is
    # gone after one Back. A view added to the table without an opener here fails the
    # length check.
    run_node(
        _guard_script(
            """
const chat = () => { selectedChat.value = { id: 1 }; };
const OPENERS = [
    ['context menu', () => { contextMenu.visible = true; }],
    ['lightbox', () => { lightboxOpen.value = true; }],
    ['voice sample', () => { voiceSampleDialog.show = true; }],
    ['settings', () => { showSettingsModal.value = true; }],
    ['date picker', () => { chat(); showDatePickerModal.value = true; }],
    ['export range', () => { chat(); showExportRangeModal.value = true; }],
    ['export menu', () => { chat(); showExportMenu.value = true; }],
    ['folder dropdown', () => { folderDropdownOpen.value = true; }],
    ['account dropdown', () => { profileDropdownOpen.value = true; }],
    ['tag view', () => { tagView.value = { tag: '#example' }; }],
    ['edit history', () => { chat(); versionsMessage.value = { id: 1 }; }],
    ['what changed', () => { showChangesFeed.value = true; }],
    ['profile panel', () => { chat(); showProfilePanel.value = true; }],
    ['search walk', () => { chat(); hitWalk.value = { query: 'hello' }; }],
    ['chat search', () => { chat(); searchBarVisible.value = true; }],
    ['deleted only', () => { chat(); deletedOnly.value = true; }],
    ['edited only', () => { chat(); editedOnly.value = true; }],
    ['pinned view', () => { chat(); showPinnedOnly.value = true; }],
    ['topic', () => { chat(); navStack.value = [navStack.value[0], { type: 'topics' }, { type: 'chat', topicId: 7 }]; }],
    ['chat', () => { chat(); }],
    ['topic list', () => { navStack.value = [navStack.value[0], { type: 'topics' }]; }],
    ['chat-list search', () => { searchQuery.value = 'holiday'; }],
    ['archived chats', () => { navStack.value = [navStack.value[0], { type: 'chatList', filter: 'archived' }]; }],
];
assert.equal(OPENERS.length, appBackViews.length, 'every table entry needs an opener here');
const reset = () => {
    contextMenu.visible = false; lightboxOpen.value = false; voiceSampleDialog.show = false;
    showSettingsModal.value = false; showDatePickerModal.value = false; showExportRangeModal.value = false;
    showExportMenu.value = false; folderDropdownOpen.value = false; profileDropdownOpen.value = false;
    tagView.value = null; versionsMessage.value = null; showChangesFeed.value = false;
    showProfilePanel.value = false; searchBarVisible.value = false; deletedOnly.value = false;
    editedOnly.value = false; showPinnedOnly.value = false; selectedChat.value = null;
    searchQuery.value = ''; hitWalk.value = null; navStack.value = [{ type: 'chatList', filter: 'all' }];
};
reset();
assert.equal(hasAppBack.value, false, 'nothing is open at the root');
assert.equal(handleAppBack(), false);
OPENERS.forEach(([name, open], index) => {
    reset();
    open();
    assert.equal(hasAppBack.value, true, `${name} must arm the guard`);
    assert.equal(topAppBackView(), appBackViews[index], `${name} must be entry ${index}`);
    assert.equal(handleAppBack(), true, `${name}: Back closes something`);
    assert.notEqual(topAppBackView(), appBackViews[index], `${name} must close on Back`);
});
"""
        )
    )


def test_a_view_that_opens_while_the_guard_drops_gets_a_new_guard() -> None:
    # The last view closes, so dropAppGuard calls history.back(). A new view opens before
    # that popstate arrives. The browser still goes back to the entry under the old guard,
    # so the open view needs a new guard, or the next Back leaves with the view open.
    run_node(
        _guard_script(
            """
selectedChat.value = { id: 1 };
runAppWatch();
selectedChat.value = null;
runAppWatch();
assert.equal(historyCalls.backs, 1, 'closing the last view drops the guard');
selectedChat.value = { id: 2 };
runAppWatch();
deliverHistory();
assert.equal(window.history.state && window.history.state.tgAppGuard, true, 'the open chat needs a guard entry');
assert.equal(appGuardActive, true);

pressBack();
assert.equal(selectedChat.value, null, 'Back closes the chat');
assert.equal(leftApp, false, 'Back must not leave the archive while a chat is open');
"""
        )
    )


def test_a_reload_on_a_guard_entry_steps_off_it() -> None:
    run_node(
        _guard_script(
            """
deliverHistory();
assert.ok(!(window.history.state && window.history.state.tgAppGuard), 'the page steps off the old guard entry');
assert.equal(appGuardActive, false);

selectedChat.value = { id: 1 };
runAppWatch();
pressBack();
assert.equal(selectedChat.value, null);
assert.equal(leftApp, false);
pressBack();
assert.equal(leftApp, true, 'with nothing open, Back leaves the archive at once');
""",
            history="entries.push({ state: { tgAppGuard: true }, url: 'http://localhost/' });\nentryIndex = 1;",
        )
    )


def test_forward_onto_a_guard_entry_steps_off_it() -> None:
    run_node(
        _guard_script(
            """
selectedChat.value = { id: 1 };
runAppWatch();
pressBack();
assert.equal(selectedChat.value, null);
assert.equal(leftApp, false);

pressForward();  // back onto the guard entry, with no view open
assert.ok(!(window.history.state && window.history.state.tgAppGuard), 'the page steps off a guard entry no view owns');
pressBack();
assert.equal(leftApp, true, 'Back leaves the archive at once');
"""
        )
    )


def test_closing_a_chat_closes_its_views_and_stops_its_refresh() -> None:
    run_node(
        _guard_script(
            """
selectedChat.value = { id: 1 };
messages.value = [{ id: 5 }];
rightDockOpen.value = true; showProfilePanel.value = true; showPinnedOnly.value = true;
searchBarVisible.value = true; deletedOnly.value = true;
const version = chatVersion;
closeChat();
assert.equal(selectedChat.value, null);
assert.deepEqual(messages.value, []);
assert.equal(rightDockOpen.value, false);
assert.equal(showProfilePanel.value, false);
assert.equal(showPinnedOnly.value, false);
assert.equal(searchBarVisible.value, false);
assert.equal(deletedOnly.value, false);
assert.deepEqual(MSG_SEARCH_CLEARS, [null], 'the in-chat search clears after the chat is gone, so it does not reload');
assert.equal(refreshStops, 1);
assert.ok(chatVersion > version, 'an in-flight load for the chat is invalidated');
"""
        )
    )


def test_back_from_a_search_hit_returns_to_the_results() -> None:
    run_node(
        _guard_script(
            """
searchQuery.value = 'holiday';
runAppWatch();
selectedChat.value = { id: 1 };
runAppWatch();
assert.equal(historyCalls.pushes, 1);

pressBack();
assert.equal(selectedChat.value, null, 'the first Back closes the chat');
assert.equal(searchQuery.value, 'holiday', 'the results stay for the reader');
assert.equal(leftApp, false);

pressBack();
assert.equal(searchQuery.value, '', 'the next Back clears the search');

pressBack();
assert.equal(leftApp, true);
"""
        )
    )


def test_back_from_a_topic_shows_the_topic_list_then_the_chat_list() -> None:
    run_node(
        _guard_script(
            """
const forum = { id: 9, is_forum: true };
navStack.value.push({ type: 'topics', chatId: 9 });
runAppWatch();
navStack.value.push({ type: 'chat', chatId: 9, topicId: 7 });
selectedChat.value = forum;
runAppWatch();
navStack.value.push({ type: 'chat', chatId: 9, topicId: 8 });
assert.equal(historyCalls.pushes, 1);

pressBack();
assert.equal(selectedChat.value, null, 'the topic pane closes, so the topic list shows');
assert.equal(currentNav.value.type, 'topics', 'the topic list stays');
assert.equal(leftApp, false);

pressBack();
assert.equal(navStack.value.length, 1, 'the next Back shows the chat list');
assert.equal(leftApp, false);

pressBack();
assert.equal(leftApp, true);
"""
        )
    )


def test_the_header_arrow_in_a_topic_shows_the_topic_list() -> None:
    run_node(
        _guard_script(
            """
navStack.value.push({ type: 'topics', chatId: 9 });
navStack.value.push({ type: 'chat', chatId: 9, topicId: 7 });
selectedChat.value = { id: 9, is_forum: true };
runAppWatch();

onMobileChatHeaderBack();
assert.equal(selectedChat.value, null);
assert.equal(currentNav.value.type, 'topics');
runAppWatch();
assert.equal(historyCalls.backs, 0, 'the topic list still holds the guard');
"""
        )
    )


def test_back_leaves_the_deleted_only_list_before_the_chat() -> None:
    run_node(
        _guard_script(
            """
selectedChat.value = { id: 1 };
deletedOnly.value = true;
runAppWatch();
pressBack();
assert.equal(deletedOnly.value, false);
assert.ok(selectedChat.value, 'the chat stays open');
pressBack();
assert.equal(selectedChat.value, null);
"""
        )
    )


def test_one_back_mechanism_and_the_header_uses_it() -> None:
    html = template()
    assert html.count("addEventListener('popstate'") == 1, "only the guard listens to popstate"
    for gone in ("mobileHistoryLayers", "pushMobileHistoryIfNeeded", "pushMobileHistoryLayer", "mobileBackStep"):
        assert gone not in html
    assert '@click="onMobileChatHeaderBack"' in html
    assert re.search(r"^\s+onMobileChatHeaderBack,\s*$", html, re.MULTILINE)
    # A shared link holds the guard while it is still in the URL.
    assert "appGuardSuppressed = true" in html


def test_a_left_link_does_not_come_back_with_the_entry_under_the_guard() -> None:
    # The link failed on the way, so the URL kept it for a retry and the guard entry
    # copied it. The reader then left the link (the address bar drops it), and closing the
    # last view goes back to the entry under the guard. That entry must lose the link too,
    # or a refresh opens the link the reader left.
    run_node(
        _guard_script(
            """
selectedChat.value = { id: 1 };
runAppWatch();
assert.equal(new URL(location.href).searchParams.get('chat'), '-1001', 'the guard copies the retryable link');

dropLinkFromUrl();  // the reader picked another view
selectedChat.value = null;
runAppWatch();
deliverHistory();
assert.ok(!(window.history.state && window.history.state.tgAppGuard));
assert.equal(new URL(location.href).search, '', 'the entry under the guard must lose the link');
""",
            history="entries[0].url = 'http://localhost/?chat=-1001&msg=5';",
        )
    )


def test_a_left_permalink_is_scrubbed_from_the_entry_under_the_guard() -> None:
    # The same with a view still open and the permalink path: Back closes the lightbox,
    # lands on the entry under the guard (it still holds the link) and re-arms the guard
    # for the chat. Neither entry may keep the link.
    run_node(
        _guard_script(
            """
selectedChat.value = { id: 1 };
runAppWatch();
lightboxOpen.value = true;
runAppWatch();
dropLinkFromUrl();
assert.equal(entries[0].url, 'http://localhost/chat/-1001?msg=5&keep=1', 'only the guard entry is clean yet');

pressBack();
assert.equal(lightboxOpen.value, false);
assert.ok(selectedChat.value, 'the chat stays open');
assert.equal(entries[0].url, 'http://localhost/?keep=1', 'the entry under the guard must lose the link');
assert.equal(location.href, 'http://localhost/?keep=1');
""",
            history="entries[0].url = 'http://localhost/chat/-1001?msg=5&keep=1';",
        )
    )


def test_a_retryable_link_stays_when_the_reader_did_not_leave_it() -> None:
    run_node(
        _guard_script(
            """
selectedChat.value = { id: 1 };
runAppWatch();
lightboxOpen.value = true;
runAppWatch();
pressBack();
assert.equal(lightboxOpen.value, false);
assert.equal(new URL(location.href).searchParams.get('chat'), '-1001', 'a refresh still retries the link');
""",
            history="entries[0].url = 'http://localhost/?chat=-1001&msg=5';",
        )
    )


def test_closing_the_chat_abandons_a_link_that_is_still_opening() -> None:
    run_node(
        _guard_script(
            """
selectedChat.value = { id: 1 };
pendingLink = { chatId: 1, messageId: 5 };
appGuardSuppressed = true;
runAppWatch();
assert.equal(historyCalls.pushes, 0, 'the guard waits for the link');
onMobileChatHeaderBack();
assert.equal(pendingLink, null, 'the reader left the link');
assert.equal(location.href, 'http://localhost/', 'and it left the address bar');
assert.equal(appGuardSuppressed, false);
""",
            history="entries[0].url = 'http://localhost/?chat=1&msg=5';",
        )
    )
