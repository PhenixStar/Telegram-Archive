"""Location, venue, live location and contact cards in the viewer, and the map picture's route.

The template checks pin where each card is drawn; the node check runs the
real card helpers lifted out of the template. The route check serves a map
picture through /media/ under the chat's own rules. Demo data only.
"""

import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from frontend_node_harness import ENGLISH_T

from src.message_utils import METADATA_ONLY_MEDIA_TYPES
from src.web import dependencies as deps
from src.web.dependencies import UserContext
from src.web.routes_media import serve_media

INDEX_HTML = Path(__file__).resolve().parents[1] / "src" / "web" / "templates" / "index.html"
HTML = INDEX_HTML.read_text(encoding="utf-8")
NODE = shutil.which("node")
CHAT = -1001000000077
MAP_FILE = "map_0123456789abcdef.png"

BLOCK_START = "                // The media types that are a Telegram payload, not a file: the mirror"
BLOCK_END = "                const getLinkPreview = (msg) => {"


def _block() -> str:
    start = HTML.index(BLOCK_START)
    return HTML[start : HTML.index(BLOCK_END, start)]


class TestTemplate:
    def test_the_metadata_only_kinds_mirror_the_backend(self):
        listed = re.search(r"const METADATA_ONLY_TYPES = new Set\(\[(.*?)\]\)", _block(), re.S).group(1)
        assert set(re.findall(r"'([a-z_]+)'", listed)) == set(METADATA_ONLY_MEDIA_TYPES)

    def test_the_cards_are_drawn_in_the_bubble(self):
        assert '<template v-for="card in [locationCard(msg)]"' in HTML
        assert '<template v-for="card in [contactCard(msg)]"' in HTML
        for name in ("locationCard,", "contactCard,", "isMetadataOnlyMedia,"):
            assert f"                    {name}\n" in HTML

    def test_a_payload_kind_never_draws_a_file_or_a_placeholder(self):
        assert '<div v-if="(msg.media?.file_path || msg.media?.type) && !isMetadataOnlyMedia(msg)"' in HTML

    def test_the_chip_no_longer_names_the_card_kinds(self):
        kinds = HTML[HTML.index("const EXTENDED_MEDIA_KINDS = [") : HTML.index("const _extendedMediaCache")]
        for kind in ("'geo'", "'contact'", "'venue'", "'geo_live'"):
            assert f"key: {kind}" not in kinds

    def test_the_map_picture_is_served_by_this_viewer_only(self):
        # No tile server: the picture is the archive's own file under /media/.
        card = HTML[HTML.index('<template v-for="card in [locationCard(msg)]"') :]
        card = card[: card.index("</template>")]
        assert ':src="card.map"' in card
        assert "tile" not in card.lower() and "googleapis" not in card
        assert "getMediaUrl(msg)" in _block()


def _run(program: str) -> None:
    if not NODE:
        pytest.skip("node is required to run the viewer helpers")
    prelude = r"""
"use strict";
const assert = require('node:assert/strict');
const ref = v => ({ value: v });
const mk = (d) => ({
    d, isValid: () => !isNaN(d), local() { return this }, tz() { return this },
    format: f => f === 'HH:mm' ? d.toISOString().slice(11, 16) : (f === 'D MMM YYYY' ? d.toISOString().slice(0, 10) : f),
    isSame: (o, unit) => d.toISOString().slice(0, 10) === o.d.toISOString().slice(0, 10),
    clone() { return mk(new Date(d)) }, subtract(n) { return mk(new Date(d.getTime() - n * 86400000)) },
    add(n) { return mk(new Date(d.getTime() + n * 1000)) }, valueOf: () => d.getTime(), toISOString: () => d.toISOString(),
});
const moment = (ms) => mk(new Date(ms));
moment.utc = (iso) => mk(new Date(/Z$|[+-]\d\d:\d\d$/.test(iso) ? iso : iso + 'Z'));
const viewerTimezone = ref('UTC');
const getRawData = msg => typeof msg.raw_data === 'string' ? JSON.parse(msg.raw_data) : msg.raw_data;
const getMediaUrl = msg => { const p = msg.media.file_path.split('/'); const f = p.pop(); return `/media/${p.pop()}/${f}` };
const PEER_COLORS = ['#a', '#b', '#c'];
const NOW = Date.parse('2026-03-01T13:00:00Z');
"""
    source = prelude + ENGLISH_T + _block() + "\n(() => {\n" + program + "\n})()"
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as handle:
        handle.write(source)
        script = handle.name
    try:
        result = subprocess.run([NODE, script], capture_output=True, text=True, timeout=30)
    finally:
        Path(script).unlink(missing_ok=True)
    assert result.returncode == 0, result.stderr or result.stdout


class TestCards:
    def test_a_location_shows_coordinates_accuracy_and_its_map_picture(self):
        _run(
            f"""
const msg = {{ raw_data: {{ geo: {{ lat: 40.416775, long: -3.70379, accuracy_radius: 25 }} }},
               media: {{ type: 'geo', file_path: '/data/media/{CHAT}/{MAP_FILE}' }} }};
const card = locationCard(msg, NOW);
assert.equal(card.title, 'Location');
assert.deepEqual(card.lines.map(l => l.text), ['40.416775, -3.703790', '± 25 m']);
assert.equal(card.map, '/media/{CHAT}/{MAP_FILE}');
assert.equal(card.url, 'https://www.openstreetmap.org/?mlat=40.416775&mlon=-3.703790#map=16/40.416775/-3.703790');
msg.mapLoadFailed = true;
assert.equal(locationCard(msg, NOW).map, null);
"""
        )

    def test_an_old_bin_path_is_no_map_picture(self):
        _run(
            """
const card = locationCard({ raw_data: { geo: { lat: 1, long: 2 } }, media: { type: 'geo', file_path: '/m/1/5_x.bin' } }, NOW);
assert.equal(card.map, null);
"""
        )

    def test_a_venue_shows_its_title_and_address(self):
        _run(
            """
const card = locationCard({ raw_data: { venue: { title: 'Demo Cafe', address: '1 Example St', lat: 1, long: 2 } } }, NOW);
assert.equal(card.title, 'Demo Cafe');
assert.deepEqual(card.lines, [{ text: '1 Example St', address: true }]);
"""
        )

    def test_a_live_location_says_when_it_was_last_seen(self):
        _run(
            """
const msg = { date: '2026-03-01T12:00:00', raw_data: { geo_live: { lat: 1, long: 2, period: 7200, at: '2026-03-01T12:30:00' } } };
const card = locationCard(msg, NOW);
assert.equal(card.title, 'Live location');
assert.deepEqual(card.lines.map(l => l.text), ['Last position, updated today at 12:30', 'Sharing until today at 14:00']);
const forever = locationCard({ date: '2026-03-01T12:00:00', raw_data: { geo_live: { lat: 1, long: 2, period: 2147483647 } } }, NOW);
assert.equal(forever.lines[1].text, 'Sharing until turned off');
"""
        )

    def test_a_row_without_payload_or_point_says_so(self):
        _run(
            """
assert.deepEqual(locationCard({ media: { type: 'geo' } }, NOW).lines, [{ text: 'Details not archived' }]);
const empty = locationCard({ raw_data: { geo: {} } }, NOW);
assert.deepEqual(empty.lines, [{ text: 'Location unavailable' }]);
assert.equal(empty.url, null);
assert.equal(locationCard({ raw_data: { geo: { lat: 'x', long: 2 } } }, NOW).point, null);
assert.equal(locationCard({ raw_data: { dice: {} } }, NOW), null);
"""
        )

    def test_a_contact_card_has_name_phone_and_a_safe_tel_link(self):
        _run(
            """
const card = contactCard({ raw_data: JSON.stringify({ contact: { first_name: 'Demo', last_name: 'User', phone_number: '15550100', user_id: 7 } }) });
assert.equal(card.title, 'Demo User');
assert.equal(card.line, '+15550100');
assert.equal(card.tel, 'tel:+15550100');
assert.equal(card.initials, 'DU');
assert.equal(card.fill, PEER_COLORS[7 % 3]);
const odd = contactCard({ raw_data: { contact: { phone_number: '+1 (555) 0100"><x' } } });
assert.equal(odd.tel, 'tel:+15550100');
assert.equal(odd.title, '+1 (555) 0100"><x');
assert.equal(contactCard({ media: { type: 'contact' } }).line, 'Details not archived');
assert.equal(contactCard({ raw_data: { contact: { first_name: 'Demo' } } }).line, 'Unknown number');
assert.equal(contactCard({ raw_data: { geo: {} } }), null);
"""
        )

    def test_a_live_location_wins_over_a_media_row_kind(self):
        _run(
            """
assert.equal(payloadCardKind({ raw_data: { geo_live: {} }, media: { type: 'geo' } }), 'geo_live');
assert.equal(isMetadataOnlyMedia({ media: { type: 'contact' } }), true);
assert.equal(isMetadataOnlyMedia({ media: { type: 'photo' } }), false);
"""
        )


class TestRoute:
    @pytest.fixture(autouse=True)
    def _config(self, monkeypatch):
        # get_user_chat_ids reads the module-level config the lifespan normally sets.
        monkeypatch.setattr(deps, "config", SimpleNamespace(display_chat_ids=None))

    async def test_a_map_picture_is_served_with_a_long_private_cache(self, tmp_path, monkeypatch):
        (tmp_path / str(CHAT)).mkdir()
        (tmp_path / str(CHAT) / MAP_FILE).write_bytes(b"\x89PNG\r\n\x1a\nmap")
        (tmp_path / str(CHAT) / "photo.png").write_bytes(b"\x89PNG\r\n\x1a\nphoto")
        monkeypatch.setattr(deps, "_media_root", tmp_path.resolve())
        master = UserContext(username="phenix", role="master")

        response = await serve_media(f"{CHAT}/{MAP_FILE}", download=0, user=master)
        assert response.headers["cache-control"] == "private, max-age=31536000, immutable"
        other = await serve_media(f"{CHAT}/photo.png", download=0, user=master)
        assert "immutable" not in other.headers.get("cache-control", "")

    async def test_the_chats_own_rules_apply(self, tmp_path, monkeypatch):
        (tmp_path / str(CHAT)).mkdir()
        (tmp_path / str(CHAT) / MAP_FILE).write_bytes(b"\x89PNG\r\n\x1a\nmap")
        monkeypatch.setattr(deps, "_media_root", tmp_path.resolve())
        restricted = UserContext(username="token", role="viewer", allowed_chat_ids={CHAT - 1})

        with pytest.raises(HTTPException) as denied:
            await serve_media(f"{CHAT}/{MAP_FILE}", download=0, user=restricted)
        assert denied.value.status_code == 403
