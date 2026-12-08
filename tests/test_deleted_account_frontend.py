"""The viewer's deleted-account rule, executed under node.

A chat is a deleted account when the archive recorded the deletion (``account_deleted_at``)
or, for a row an older snapshot already erased, when no name is left. A deleted account
whose name the archive kept shows that name with a "Deleted account" tag in the chat list,
"deleted account" in the header's status line, and a tag beside a deleted sender's name in
a group and in the sidebar's message search hits.
"""

import re

from frontend_node_harness import const_function, run_node, template

HELPERS = ("getChatName", "isDeletedChat", "isKeptDeletedAccount", "isDeletedSender", "chatStatusLabel")

PRELUDE = """
"use strict";
const assert = require('node:assert/strict');
"""


def _script(body: str) -> str:
    html = template()
    return "\n".join([PRELUDE, *(const_function(html, name) for name in HELPERS), body])


def test_recorded_deletion_marks_a_chat_that_kept_its_name() -> None:
    run_node(
        _script(
            """
const kept = { type: 'private', first_name: 'Sample', last_name: 'Person', account_deleted_at: '2026-01-02T03:04:05' };
assert.equal(getChatName(kept), 'Sample Person');
assert.equal(isDeletedChat(kept), true);
assert.equal(isKeptDeletedAccount(kept), true);
assert.equal(chatStatusLabel(kept), 'deleted account');

// A row an older snapshot erased still reads as deleted, with no tag: its name says it.
const erased = { type: 'private', first_name: null, last_name: null, username: null };
assert.equal(getChatName(erased), 'Deleted Account');
assert.equal(isDeletedChat(erased), true);
assert.equal(isKeptDeletedAccount(erased), false);
assert.equal(chatStatusLabel(erased), 'deleted account');
const erasedFlagged = { ...erased, account_deleted_at: '2026-01-02T03:04:05' };
assert.equal(isDeletedChat(erasedFlagged), true);
assert.equal(isKeptDeletedAccount(erasedFlagged), false);

const live = { type: 'private', first_name: 'Sample' };
assert.equal(isDeletedChat(live), false);
assert.equal(isKeptDeletedAccount(live), false);
assert.equal(chatStatusLabel(live), 'private');
assert.equal(chatStatusLabel({ type: 'group', title: 'Test Chat 1' }), 'group');
assert.equal(isDeletedChat(null), false);
assert.equal(isKeptDeletedAccount(null), false);
"""
        )
    )


def test_deleted_sender_reads_the_recorded_field() -> None:
    run_node(
        _script(
            """
assert.equal(isDeletedSender({ sender_name: 'Sample Person', sender_account_deleted_at: '2026-01-02T03:04:05' }), true);
assert.equal(isDeletedSender({ sender_name: 'Sample Person', sender_account_deleted_at: null }), false);
assert.equal(isDeletedSender({ sender_name: 'Sample Person' }), false);
assert.equal(isDeletedSender(null), false);
"""
        )
    )


def test_templates_show_the_tag_and_expose_the_helpers() -> None:
    html = template()
    tag = (r'class="deleted-account-tag[^"]*" :title="t\(' + "'Deleted account'" + r'\)"><svg[^>]*>.*?</svg>'
           r'<span class="truncate">\{\{ t\(' + "'Deleted account'" + r'\) \}\}</span></span>')
    # The chat list row (and the sidebar's chat search results): the tag after the name.
    assert re.search(r'<span v-if="isKeptDeletedAccount\(chat\)" ' + tag, html)
    # A group bubble and a sidebar message hit: the tag beside the sender's name.
    assert re.search(r'\{\{ getSenderName\(msg\) \}\}\s*<span v-if="isDeletedSender\(msg\)" ' + tag, html)
    assert re.search(r'<span v-if="isDeletedSender\(result\)" ' + tag, html)
    # The header's status line.
    assert "<template v-else>{{ chatStatusLabel(selectedChat) }}</template>" in html
    # Theme colours only.
    css = html[html.index(".deleted-account-tag {") :][:600]
    assert "color: var(--tg-muted);" in css
    for name in ("isDeletedChat", "isKeptDeletedAccount", "isDeletedSender", "chatStatusLabel"):
        assert re.search(rf"^\s+(?:[\w]+, )*{name}[,\s]", html, re.M), name
