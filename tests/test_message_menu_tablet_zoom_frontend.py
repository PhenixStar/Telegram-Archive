"""The message menu, the tablet layout and lightbox zoom, executed.

The real context-menu, long-press and zoom code is lifted out of the template and run under
node with stubbed browser objects and a hand-driven timer queue; template checks pin the
bindings and the tablet CSS.
"""

import re

from frontend_node_harness import ENGLISH_T, block, const_function, run_node, template

TIMERS = r"""
// A timer queue the test drives by hand.
const TIMERS = [];
const setTimeout = (fn) => { TIMERS.push(fn); return TIMERS.length; };
const clearTimeout = (id) => { if (id) TIMERS[id - 1] = null; };
const runTimers = () => { for (let i = 0; i < TIMERS.length; i++) { const fn = TIMERS[i]; TIMERS[i] = null; if (fn) fn(); } };
"""

MENU_PRELUDE = (
    r"""
"use strict";
const assert = require('node:assert/strict');
const ref = value => ({ value });
const computed = getter => ({ get value() { return getter(); } });
const nextTick = fn => Promise.resolve().then(fn);
"""
    + TIMERS
    + r"""
let SELECTION = { isCollapsed: true, text: '', inside: false };
const RESIZE = [];
const MEDIA_CHANGE = [];
const window = {
    innerWidth: 1280, innerHeight: 800,
    addEventListener: (name, fn) => { if (name === 'resize') RESIZE.push(fn); },
    getSelection: () => ({ isCollapsed: SELECTION.isCollapsed, toString: () => SELECTION.text, containsNode: () => SELECTION.inside }),
    matchMedia: () => ({ addEventListener: (name, fn) => MEDIA_CHANGE.push(fn) }),
    open: () => {},
    location: { origin: 'http://localhost' },
};
const DOC = { click: [], removed: [] };
const document = {
    addEventListener: (name, fn, capture) => { if (name === 'click') DOC.click.push(fn); },
    removeEventListener: (name) => DOC.removed.push(name),
    querySelector: () => null,
    querySelectorAll: () => [],
};
const navigator = {};
const Vue = { reactive: value => value };
const windowWidth = ref(1280);
const contextMenu = Vue.reactive({ visible: false, x: 0, y: 0, items: [], target: null,
    sheet: false, width: 0, height: 0, title: '', subtitle: '', layout: 0 });
const contextMenuEl = ref(null);
const TOASTS = [];
const showToast = (m) => TOASTS.push(m);
const COPIED = [];
const copyToClipboard = (text) => COPIED.push(text);
const withAccount = (url) => url;
let LOADED = new Set();
const scrollToMessage = async (id) => LOADED.has(id);
const selectedChat = ref({ id: 1 });
const navStack = ref([{ type: 'chatList', filter: 'all' }]);
const currentNav = computed(() => navStack.value[navStack.value.length - 1]);
const PICKS = [];
const selectChat = (chat, opts) => PICKS.push([chat.id, opts]);
const openMedia = () => {};
const noDownload = ref(false);
const getMediaUrl = () => '/media/x.jpg';
const editedCount = (msg) => Number(msg?.version_count) || 0;
const VERSIONS = [];
const isVersionsPanelOpenFor = () => false;
const toggleMessageVersions = (msg) => VERSIONS.push(msg.id);
const getSenderName = (msg) => msg.sender_name;
const formatDateFull = () => 'Jan 1, 2026';
const formatTime = () => '10:00';
const event = (extra = {}) => {
    const e = { clientX: 100, clientY: 700, shiftKey: false, prevented: false, currentTarget: {}, ...extra };
    e.preventDefault = () => { e.prevented = true; };
    return e;
};
const touch = (x, y) => ({ touches: [{ clientX: x, clientY: y }], currentTarget: {} });
const fail = e => { process.stderr.write(`${e.stack}\n`); process.exitCode = 1; };
"""
)


def _menu_script(body: str) -> str:
    html = template()
    return "\n".join(
        [
            MENU_PRELUDE,
            ENGLISH_T,
            block(html, "// A popover stays inside the window", "// Link context menu delegation"),
            block(html, "// Mobile long-press support (Phase 2)", "const handleMenuKeydown = (e) =>") + ";",
            "(async () => {\n" + body + "\n})().catch(fail).finally(() => process.exit());",
        ]
    )


def test_a_message_menu_names_its_message_and_offers_the_edit_history() -> None:
    run_node(
        _menu_script(
            """
const msg = { id: 5, chat_id: 1, text: 'hi', sender_name: 'Test User', date: '2026-01-01T10:00:00', version_count: 2 };
openContextMenu(event(), 'message', msg);
assert.equal(contextMenu.visible, true);
assert.equal(contextMenu.title, 'Test User');
assert.equal(contextMenu.subtitle, 'Jan 1, 2026 10:00');
const labels = contextMenu.items.map(i => i.label);
assert.deepEqual(labels, ['Copy Text', 'Copy Link', 'Edit History']);
contextMenu.items[2].action();
assert.deepEqual(VERSIONS, [5]);
assert.equal(contextMenu.visible, false);

openContextMenu(event(), 'message', { id: 6, chat_id: 1 });
assert.ok(!contextMenu.items.some(i => i.label === 'Edit History'), 'an unedited message has no history');
assert.equal(contextMenu.title, 'Message');
"""
        )
    )


def test_selected_text_and_shift_keep_the_browsers_menu() -> None:
    run_node(
        _menu_script(
            """
SELECTION = { isCollapsed: false, text: 'some words', inside: true };
let e = event();
onMessageContextMenu(e, { id: 5, chat_id: 1 });
assert.equal(e.prevented, false);
assert.equal(contextMenu.visible, false, 'copying a selection is the browser menu');

SELECTION = { isCollapsed: true, text: '', inside: false };
e = event({ shiftKey: true });
onMessageContextMenu(e, { id: 5, chat_id: 1 });
assert.equal(e.prevented, false);
assert.equal(contextMenu.visible, false);

e = event();
onMessageContextMenu(e, { id: 5, chat_id: 1 });
assert.equal(e.prevented, true);
assert.equal(contextMenu.visible, true);
"""
        )
    )


def test_the_popover_stays_inside_the_window_by_its_measured_size() -> None:
    run_node(
        _menu_script(
            """
openContextMenu(event({ clientX: 1250, clientY: 780 }), 'message', { id: 5, chat_id: 1, text: 'x' });
assert.equal(contextMenu.sheet, false);
assert.deepEqual(contextMenuStyle.value, { left: `${1280 - 200 - 8}px`, top: `${800 - 250 - 8}px` }, 'estimate before drawing');
contextMenuEl.value = { offsetWidth: 240, offsetHeight: 120 };
await Promise.resolve(); await Promise.resolve();
assert.deepEqual(contextMenuStyle.value, { left: `${1280 - 240 - 8}px`, top: `${800 - 120 - 8}px` }, 'measured');
window.innerHeight = 600;
const tick = contextMenu.layout;
RESIZE.forEach(fn => fn());
assert.ok(contextMenu.layout > tick, 'a resize bumps the tick the cached style reads, even with the same size');
assert.equal(contextMenuStyle.value.top, `${600 - 120 - 8}px`, 'a resize moves it in again');
"""
        )
    )


def test_a_phone_gets_a_bottom_sheet_and_a_width_crossing_closes_it() -> None:
    run_node(
        _menu_script(
            """
windowWidth.value = 375;
openContextMenu(event(), 'message', { id: 5, chat_id: 1 });
assert.equal(contextMenu.sheet, true);
assert.deepEqual(contextMenuStyle.value, {}, 'the sheet is placed by CSS');
MEDIA_CHANGE.forEach(fn => fn({ matches: false }));
assert.equal(contextMenu.visible, false);
"""
        )
    )


def test_a_long_press_opens_the_menu_and_the_lift_does_not_run_an_item() -> None:
    run_node(
        _menu_script(
            """
const msg = { id: 5, chat_id: 1, text: 'hi' };
startLongPress(touch(50, 60), 'message', msg);
runTimers();
assert.equal(contextMenu.visible, true);
assert.equal(contextMenu.x, 50);

// The contextmenu the same hold fires next moves nothing.
onMessageContextMenu(event({ clientX: 400 }), msg);
assert.equal(contextMenu.x, 50);

// The click of the lifting finger is swallowed, once.
endLongPressMenuGesture({ type: 'touchend' });
const click = () => { const e = { stopped: false, preventDefault() {}, stopPropagation() { this.stopped = true; } }; DOC.click.forEach(fn => fn(e)); return e.stopped; };
assert.equal(click(), true, 'the lift is not a choice');
assert.equal(click(), false, 'the next tap is');
"""
        )
    )


def test_a_hold_tolerates_jitter_but_not_a_scroll_or_a_selection() -> None:
    run_node(
        _menu_script(
            """
const msg = { id: 5, chat_id: 1, text: 'hi' };
startLongPress(touch(50, 60), 'message', msg);
moveLongPress(touch(55, 64));
runTimers();
assert.equal(contextMenu.visible, true, 'a few pixels of jitter is still a hold');
closeContextMenu();

startLongPress(touch(50, 60), 'message', msg);
moveLongPress(touch(50, 90));
runTimers();
assert.equal(contextMenu.visible, false, 'a scroll is not a hold');

SELECTION = { isCollapsed: false, text: 'hi', inside: true };
startLongPress(touch(50, 60), 'message', msg);
runTimers();
assert.equal(contextMenu.visible, false, 'a hold that selected text belongs to the system');
"""
        )
    )


def test_a_right_press_beside_the_menu_reaches_what_lies_under_it() -> None:
    run_node(
        _menu_script(
            """
openContextMenu(event(), 'message', { id: 5, chat_id: 1 });
const backdrop = { style: {} };
letPressThroughContextMenuBackdrop({ button: 0, ctrlKey: false, currentTarget: backdrop });
assert.equal(contextMenu.visible, true, 'a plain press waits for its click');
letPressThroughContextMenuBackdrop({ button: 2, ctrlKey: false, currentTarget: backdrop });
assert.equal(contextMenu.visible, false);
assert.equal(backdrop.style.pointerEvents, 'none', 'the next contextmenu lands on the message under it');
"""
        )
    )


def test_jump_to_reply_loads_an_unloaded_message_except_in_a_topic() -> None:
    run_node(
        _menu_script(
            """
LOADED = new Set([7]);
await jumpToReply(7);
assert.deepEqual(PICKS, [], 'on the page: just scroll');
await jumpToReply(3);
assert.deepEqual(PICKS, [[1, { targetMsgId: 3 }]], 'off the page: load around it');
navStack.value = [navStack.value[0], { type: 'topics' }, { type: 'chat', topicId: 9 }];
await jumpToReply(4);
assert.equal(PICKS.length, 1);
assert.equal(TOASTS.length, 1);
"""
        )
    )


ZOOM_PRELUDE = r"""
"use strict";
const assert = require('node:assert/strict');
const ref = value => ({ value });
const computed = getter => ({ get value() { return getter(); } });
const WATCHERS = [];
const watch = (source, cb) => WATCHERS.push({ source, cb });
const lightboxMedia = ref({ id: 1, media: { type: 'photo' } });
const isLightboxImage = (m) => m?.media?.type === 'photo';
const pointer = (id, x, y, extra = {}) => ({ pointerId: id, clientX: x, clientY: y, pointerType: 'touch', button: 0, currentTarget: null, ...extra });
const setMedia = (m) => { lightboxMedia.value = m; WATCHERS.forEach(w => w.source === lightboxMedia && w.cb(m)); };
"""


def _zoom_script(body: str) -> str:
    html = template()
    return "\n".join([ZOOM_PRELUDE, block(html, "// ---- Lightbox zoom", "const lightboxPrev = () =>") + ";", body])


def test_zoom_has_bounds_and_a_zoomed_picture_pans_only_to_its_edges() -> None:
    run_node(
        _zoom_script(
            """
lightboxImage.value = { offsetWidth: 400, offsetHeight: 300 };
lightboxZoomOut();
assert.equal(lightboxZoom.value, 1, 'never below fit');
for (let i = 0; i < 10; i++) lightboxZoomIn();
assert.equal(lightboxZoom.value, 4, 'never above 4x');
assert.equal(lightboxZoomLabel.value, '400%');
resetLightboxZoom();
toggleLightboxZoom();
assert.equal(lightboxZoom.value, 2, 'a double-click zooms in');
onLightboxPointerDown(pointer(1, 100, 100));
onLightboxPointerMove(pointer(1, 1100, -900));
assert.equal(lightboxPanX.value, 200, 'half the scaled overhang: (2 - 1) * 400 / 2');
assert.equal(lightboxPanY.value, -150);
onLightboxPointerUp(pointer(1, 0, 0));
toggleLightboxZoom();
assert.deepEqual([lightboxZoom.value, lightboxPanX.value, lightboxPanY.value], [1, 0, 0], 'and back');
"""
        )
    )


def test_wheel_zoom_follows_the_distance_and_a_pinch_scales_with_the_fingers() -> None:
    run_node(
        _zoom_script(
            """
lightboxImage.value = { offsetWidth: 400, offsetHeight: 300 };
const wheel = (deltaY, deltaMode = 0) => onLightboxWheel({ deltaY, deltaMode, preventDefault() {} });
wheel(-100);
const small = lightboxZoom.value;
assert.ok(small > 1);
resetLightboxZoom();
wheel(-10, 1);  // ten lines: 160 px
assert.ok(lightboxZoom.value > small, 'lines count as 16 px each');

resetLightboxZoom();
onLightboxPointerDown(pointer(1, 100, 100));
onLightboxPointerDown(pointer(2, 200, 100));
onLightboxPointerMove(pointer(2, 300, 100));
assert.equal(lightboxZoom.value, 2, 'fingers twice as far apart: twice the size');
onLightboxPointerCancel(pointer(2, 0, 0));
"""
        )
    )


def test_a_video_does_not_zoom_and_a_new_picture_starts_unzoomed() -> None:
    run_node(
        _zoom_script(
            """
lightboxImage.value = { offsetWidth: 400, offsetHeight: 300 };
lightboxZoomIn();
setMedia({ id: 2, media: { type: 'photo' } });
assert.equal(lightboxZoom.value, 1, 'next picture: fit again');
setMedia({ id: 3, media: { type: 'video' } });
assert.equal(lightboxCanZoom.value, false);
toggleLightboxZoom();
onLightboxWheel({ deltaY: -500, deltaMode: 0, preventDefault() {} });
assert.equal(lightboxZoom.value, 1);
"""
        )
    )


def test_alt_arrows_switch_chats_in_list_order() -> None:
    html = template()
    run_node(
        "\n".join(
            [
                """
"use strict";
const assert = require('node:assert/strict');
const ref = value => ({ value });
const filteredChats = ref([{ id: 1 }, { id: 2 }, { id: 3 }]);
const selectedChat = ref(null);
const PICKS = [];
const selectChat = (chat) => { PICKS.push(chat.id); selectedChat.value = chat; };
""",
                const_function(html, "switchChatByShortcut"),
                """
assert.equal(switchChatByShortcut(1), false, 'no chat open');
selectedChat.value = { id: 2 };
assert.equal(switchChatByShortcut(1), true);
assert.equal(switchChatByShortcut(1), false, 'no chat after the last');
assert.equal(switchChatByShortcut(-1), true);
assert.deepEqual(PICKS, [3, 2]);
""",
            ]
        )
    )
    keys = html[html.index("const handleGlobalKeydown = (e) => {") :][:3000]
    alt = keys.index("e.altKey && !e.ctrlKey && !e.metaKey && !e.shiftKey")
    assert keys.index("if (isInput && !isPassthrough) return") < alt, "typing fields keep Alt+arrows"
    assert keys.index("if (lightboxOpen.value) {") < alt and keys.index("if (contextMenu.visible) return") < alt
    assert "!shortcutOverlayOpen()" in keys[alt : alt + 300]


def test_the_tablet_layout_lays_the_dock_over_the_chat() -> None:
    html = template()
    tablet = html[html.index("@media (min-width: 768px) and (max-width: 1023px) {") :][:600]
    assert re.search(r"\.right-dock \{\s*position: fixed;\s*inset: 0 48px 0 auto;", tablet), "beside the tool strip"
    style = html[html.index("const contextMenuStyle = computed(() => {") :][:400]
    assert "void windowWidth.value" in style and "void contextMenu.layout" in style
    assert re.search(r"and \(pointer: coarse\) \{\s*\.dock-scrim \{\s*display: block;", html), "the scrim is for touch"
    assert (
        '<div v-if="rightDockOpen && selectedChat" class="dock-scrim" aria-hidden="true" @click="rightDockOpen = false">'
        in html
    )
    assert 'class="right-dock flex flex-col shrink-0 border-l overflow-hidden"' in html
    assert '<div class="sidebar-resize-handle hidden lg:block"' in html
    run_node(
        "\n".join(
            [
                """
"use strict";
const assert = require('node:assert/strict');
const ref = value => ({ value });
const computed = getter => ({ get value() { return getter(); } });
const windowWidth = ref(900);
const selectedChat = ref({ id: 1 });
const rightDockOpen = ref(true);
const sidebarWidth = ref(500);
const sidebarRef = ref({ style: {} });
const COMPACT_RAIL_WIDTH = 64;
const window = { get innerWidth() { return windowWidth.value; } };
""",
                block(html, "const isTabletWidth = computed(", "// Profile panel (Phase 6)"),
                const_function(html, "applySidebarWidth"),
                """
applySidebarWidth();
assert.equal(sidebarFocusCompact.value, false, 'a tablet keeps the list: the dock lies over the chat');
assert.equal(sidebarRef.value.style.width, 'clamp(280px, 36vw, 340px)');
windowWidth.value = 1280;
applySidebarWidth();
assert.equal(sidebarFocusCompact.value, true, 'a desktop folds the list to a rail beside the dock column');
assert.equal(sidebarRef.value.style.width, '64px');
rightDockOpen.value = false;
applySidebarWidth();
assert.equal(sidebarRef.value.style.width, '500px');
""",
            ]
        )
    )


def test_the_template_wires_the_menu_and_the_zoom() -> None:
    html = template()
    assert '@contextmenu="onMessageContextMenu($event, msg)"' in html
    assert '@touchmove="cancelLongPress"' not in html, "a hold tolerates jitter everywhere"
    assert html.count('@touchmove="moveLongPress"') == 7
    assert '@click="jumpToReply(msg.reply_to_msg_id)"' in html
    assert ":class=\"{ 'is-sheet': contextMenu.sheet }\"" in html
    assert '@pointerdown="letPressThroughContextMenuBackdrop"' in html
    img = html[html.index('<img v-if="lightboxMedia && isLightboxImage(lightboxMedia)"') :][:900]
    for binding in (
        'ref="lightboxImage"',
        ':style="lightboxImageStyle"',
        '@dblclick.prevent="toggleLightboxZoom"',
        '@wheel.prevent="onLightboxWheel"',
        '@pointerdown="onLightboxPointerDown"',
    ):
        assert binding in img, binding
    assert '<div v-if="lightboxCanZoom" class="lightbox-zoom-control"' in html
    # The context menu is the view the phone's Back closes first.
    table = html[html.index("const appBackViews = [") :][:300]
    assert "[() => contextMenu.visible, () => closeContextMenu()]" in table
