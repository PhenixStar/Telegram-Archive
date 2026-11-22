"""The viewer draws custom emoji over their fallback character, in reactions and text.

The helpers are EXECUTED under node, lifted verbatim out of the template (the
same slicing as test_sticker_playback_frontend). Template checks pin what Vue
renders. Demo data only.
"""

import json
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import pytest

HTML = (Path(__file__).resolve().parents[1] / "src" / "web" / "templates" / "index.html").read_text(encoding="utf-8")
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(not NODE, reason="node is required to run the custom emoji helpers")

BIG = "5368324170671202286"


def _setup_slice(declaration: str) -> str:
    start = HTML.index(declaration)
    return HTML[start : HTML.index("\n                const ", start + len(declaration))]


def _run(declarations: tuple[str, ...], epilogue: str, prelude: str = "") -> Any:
    program = "\n".join([prelude, *(_setup_slice(d) for d in declarations), epilogue]) + "\n"
    with tempfile.TemporaryDirectory() as tmp:
        script = Path(tmp) / "helpers.js"
        script.write_text(program, encoding="utf-8")
        result = subprocess.run([NODE, str(script)], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr + "\n----\n" + program
    return json.loads(result.stdout)


_PRELUDE = """
const ref = (value) => ({ value })
const CUSTOM_EMOJI_ID_RE = /^\\d{1,19}$/
const stickerSupport = { tgs: true, webm: false }
const prefersReducedMotion = () => false
"""
_HTML_HELPERS = ("const escapeEmojiText = ", "const customEmojiHtml = ")


@needs_node
def test_picture_only_when_ready_and_drawable():
    info = {
        BIG: {"kind": "image", "alt": "🔥", "text_color": False, "ready": True},
        "2": {"kind": "tgs", "alt": None, "text_color": False, "ready": True},
        "3": {"kind": "webm", "alt": None, "text_color": False, "ready": True},
        "4": {"kind": "image", "alt": None, "text_color": True, "ready": True},
        "5": {"kind": None, "alt": None, "text_color": False, "ready": False},
    }
    epilogue = f"""
const customEmojiInfo = ref({json.dumps(info)})
const out = {{}}
for (const id of ["{BIG}", "2", "3", "4", "5", "6", "x"]) out[id] = customEmojiHtml(id, "&lt;f&gt;")
console.log(JSON.stringify(out))
"""
    out = _run(_HTML_HELPERS, epilogue, _PRELUDE)
    image = out[BIG]
    # The exact id, never rounded, and the character kept as text under the picture.
    assert f'src="/media/emoji/{BIG}"' in image and f'data-emoji-id="{BIG}"' in image
    assert '<span class="custom-emoji-text">&lt;f&gt;</span>' in image
    assert 'aria-hidden="true"' in image
    # A .tgs joins the sticker player; a video waits for the observer (data-src).
    assert 'class="custom-emoji-picture tgs-sticker" data-src="/media/emoji/2"' in out["2"]
    # webm unsupported here, a tinted emoji, an unready one, an unknown one and a
    # bad id all keep the character alone.
    for key in ("3", "4", "5", "6", "x"):
        assert out[key] == "&lt;f&gt;"


@needs_node
def test_batcher_asks_each_id_once_in_slices():
    epilogue = """
const sent = []
let pending = null
const b = createCustomEmojiBatcher({ size: 2, request: (ids) => sent.push(ids), schedule: (fn) => { pending = fn } })
for (const id of ["1", "2", "1", "3"]) b.note(id)
pending()
b.note("1")
b.forget("2")
b.note("2")
pending()
console.log(JSON.stringify(sent))
"""
    assert _run(("const createCustomEmojiBatcher = ",), epilogue) == [["1", "2"], ["3"], ["2"]]


@needs_node
def test_reaction_text_uses_alt_then_placeholder():
    epilogue = f"""
const customEmojiInfo = ref({{ "{BIG}": {{ alt: "🔥" }} }})
console.log(JSON.stringify([formatReactionEmoji("custom_{BIG}"), formatReactionEmoji("custom_9"), formatReactionEmoji("👍")]))
"""
    assert _run(("const formatReactionEmoji = ",), epilogue, "const ref = (value) => ({ value })") == ["🔥", "🎭", "👍"]


def test_reaction_chip_renders_through_the_emoji_html():
    assert '<span class="text-sm" v-html="reactionEmojiHtml(reaction.emoji)"></span>' in HTML
    assert "formatReactionEmoji(reaction.emoji) }}" not in HTML
    assert "                    reactionEmojiHtml,\n" in HTML


def test_text_entities_take_exact_ids_by_offset():
    case = HTML[HTML.index("case 'custom_emoji': {") :][:600]
    assert "options.emojiIds?.[String(node.offset)]" in case
    assert "customEmojiHtml(id, inner)" in case
    assert "renderEntityHtml(rawText, entities, highlight, { emojiIds })" in HTML
    assert "/api/chats/${chat}/custom-emoji?message_ids=" in HTML
    # The id never passes through Number().
    lookup = _setup_slice("const customEmojiOffsets = ")
    assert "Number(" not in lookup


def test_unready_emoji_are_asked_again_on_chat_change():
    watcher = HTML[HTML.index("watch(selectedChat, (newChat, oldChat) => {") :][:200]
    assert "forgetUnreadyCustomEmoji()" in watcher
