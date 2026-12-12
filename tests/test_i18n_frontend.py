"""Viewer interface language: t(), dictionary loading, the picker and the dictionaries.

The node tests run the real language block lifted from ``index.html`` (from its opening
comment to the first line after it) with stubbed browser objects, so a scope or ordering
mistake in that block fails here and not only in a browser.
"""

import hashlib
import html as html_entities
import json
import re

import pytest
from frontend_node_harness import INDEX_HTML, NODE, _balanced_end, block, const_function, run_node

I18N_ROOT = INDEX_HTML.parent.parent / "static" / "i18n"
VUE_JS = INDEX_HTML.parent.parent / "static" / "vendor" / "vue" / "vue.global.prod.js"
TRANSLATED = ("es", "zh-hans", "zh-hant")
PLACEHOLDER = re.compile(r"\{[^{}]+\}")

# The translated dictionaries are upstream's reviewed files, shipped unchanged. A fork-only
# string falls back to English until a reviewed translation is added; whoever adds one
# updates the matching hash here in the same change.
REVIEWED_SHA256 = {
    "es": "5fe5486116bdd958b2f47d4b524aafeb204b5a5d10055340ad82f18e957fde63",
    "zh-hans": "efc03da46b4032483788b41748167a3ec154cf10329ade544d3d1032cebf3053",
    "zh-hant": "5b73980ce14ff35bbfebc856bef62b0966c3c56440f9b5443f4ced90117bce70",
}
UPSTREAM_KEY_COUNT = 814


def _load(code: str) -> dict:
    return json.loads((I18N_ROOT / f"{code}.json").read_text(encoding="utf-8"))


def _html() -> str:
    return INDEX_HTML.read_text(encoding="utf-8")


def _language_block(html: str) -> str:
    return block(html, "// ---- Interface language ----", "\n                const chats = ref([])")


# --------------------------------------------------------------------------- dictionaries


def test_only_listed_dictionaries_ship() -> None:
    languages = json.loads((I18N_ROOT / "languages.json").read_text(encoding="utf-8"))
    codes = [row["code"] for row in languages]
    assert codes == list(TRANSLATED)
    for row in languages:
        assert isinstance(row["name"], str) and row["name"]
        assert isinstance(row["native"], str) and row["native"]
    files = {path.stem for path in I18N_ROOT.glob("*.json")} - {"en", "languages"}
    assert files == set(codes)


def test_translated_dictionaries_are_the_reviewed_files() -> None:
    for code in TRANSLATED:
        digest = hashlib.sha256((I18N_ROOT / f"{code}.json").read_bytes()).hexdigest()
        assert digest == REVIEWED_SHA256[code], f"{code}.json changed without review"


def test_translated_dictionaries_cover_every_upstream_key_and_nothing_else() -> None:
    """es, zh-hans and zh-hant share one key set: upstream's, all of it inside en.json.

    The keys en.json holds beyond that set are fork-only strings; none of them carries an
    invented translation in any translated file.
    """
    en = _load("en")
    upstream_keys = set(_load("es"))
    assert len(upstream_keys) == UPSTREAM_KEY_COUNT
    for code in TRANSLATED:
        data = _load(code)
        assert set(data) == upstream_keys, code
        assert not upstream_keys - set(en), f"en.json lost upstream keys: {sorted(upstream_keys - set(en))[:5]}"
    fork_only = set(en) - upstream_keys
    for code in TRANSLATED:
        assert not fork_only & set(_load(code)), code


def test_english_is_the_identity_and_placeholders_match() -> None:
    en = _load("en")
    assert all(key == value for key, value in en.items())
    for code in TRANSLATED:
        for key, value in _load(code).items():
            assert isinstance(value, str) and value.strip(), f"{code}: empty {key!r}"
            assert sorted(PLACEHOLDER.findall(value)) == sorted(PLACEHOLDER.findall(key)), f"{code}: {key!r}"


def test_en_json_keeps_its_order_and_format() -> None:
    """Sorted case-insensitively, as upstream sorts it; two-space JSON with a final newline."""
    raw = (I18N_ROOT / "en.json").read_text(encoding="utf-8")
    data = json.loads(raw)
    assert raw == json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    keys = list(data)
    # Upstream appended its last three keys out of order; everything before them is sorted.
    head, tail = keys[:-3], keys[-3:]
    assert head == sorted(head, key=str.lower)
    assert tail == [
        "Videos and voice messages play in the page, with a link to each file.",
        "Each file is a link, as Telegram Desktop exports it.",
        "matched in its transcript",
    ]


def test_spanish_corrections_from_review() -> None:
    es = _load("es")
    assert es["Backed up {time}"] == "Última copia: {time}"
    assert es["From"] == "De"
    assert es["From date"] == "Desde"
    assert es["To date"] == "Hasta"
    assert es["Viewer"] == "Lector"
    assert es["All time"] == "Todo el historial"
    assert "En directo" not in es.values()


# --------------------------------------------------------------------------- template


def _translation_keys(html: str) -> set[str]:
    """Every literal key passed to t() or as the forms of plural() in the template.

    Entities are decoded, as the browser decodes them in an attribute before Vue reads it.
    """
    keys = set()
    literal = r"'((?:[^'\\]|\\.)*)'|\"((?:[^\"\\]|\\.)*)\""
    for match in re.finditer(r"\bt\(\s*(?:" + literal + r")\s*[,)]", html):
        raw = match.group(1) if match.group(1) is not None else match.group(2)
        keys.add(html_entities.unescape(re.sub(r"\\(.)", r"\1", raw)))
    for match in re.finditer(
        r"\bplural\([^,()]+(?:\([^()]*\))?[^,()]*,\s*(?:" + literal + r")\s*,\s*(?:" + literal + r")\s*\)", html
    ):
        for raw in match.groups():
            if raw is not None:
                keys.add(html_entities.unescape(re.sub(r"\\(.)", r"\1", raw)))
    return keys


# Constant lists whose labels the template shows through t(row.label) (or that a helper
# returns through t()): their English values are keys too, though no literal t() call names them.
LABEL_LISTS = (
    "themePresets",
    "highlightPresets",
    "aiSortOptions",
    "aiFilterOptions",
    "tagTabs",
    "EXPORT_MEDIA_KINDS",
    "EXTENDED_MEDIA_KINDS",
)
LABEL_MAPS = ("DELETED_KIND", "CHANGE_KIND_LABELS")
INLINE_LISTS = ('v-for="feat in [', 'v-for="preset in [')


def _constant_labels(html: str) -> set[str]:
    labels = set()
    for name in LABEL_LISTS:
        start = html.index(f"const {name} = [")
        body = html[start : _balanced_end(html, start + len(f"const {name} = "), "[", "]")]
        found = re.findall(r"\blabel: '([^']+)'", body)
        assert found, name
        labels.update(found)
    for name in LABEL_MAPS:
        start = html.index(f"const {name} = {{")
        body = html[start : _balanced_end(html, start + len(f"const {name} = "), "{", "}")]
        found = re.findall(r":\s*'([^']+)'", body)
        assert found, name
        labels.update(found)
    for marker in INLINE_LISTS:
        start = html.index(marker)
        body = html[start : html.index(']"', start)]
        found = re.findall(r"\b(?:label|desc):\s*'([^']+)'", body)
        assert found, marker
        labels.update(found)
    return labels


def _login_error_messages(html: str) -> set[str]:
    """The sign-in errors: set as English text, shown through t(loginError)."""
    messages = set()
    for match in re.finditer(r"loginError\.value = ", html):
        start = match.end()
        if html[start] == "{":
            end = _balanced_end(html, start, "{", "}")
            end = html.index("\n", end)
        else:
            end = html.index("\n", start)
        messages.update(re.findall(r"'([^']+)'", html[start:end]))
    messages.discard("token")
    return messages


def test_sign_in_errors_are_in_en_json() -> None:
    html = _html()
    assert "{{ t(loginError) }}" in html
    messages = _login_error_messages(html)
    assert "Invalid username or password" in messages
    assert "Single sign-on failed." in messages
    en = _load("en")
    missing = sorted(message for message in messages if message not in en)
    assert not missing, f"sign-in errors missing from en.json: {missing}"


def test_constant_labels_shown_through_t_are_in_en_json() -> None:
    html = _html()
    for site in (
        "{{ t(preset.label) }}",
        "{{ t(feat.label) }}",
        "{{ t(opt.label) }}",
        "{{ t(f.label) }}",
        "{{ t(preset.desc) }}",
        "{{ t(tab.label) }}",
        "{{ t(kind.label) }}",
        "{{ t(getExtendedMedia(msg).label) }}",
        "t(DELETED_KIND[msg.media?.type] || 'Deleted message')",
        "t(CHANGE_KIND_LABELS[kind])",
    ):
        assert site in html, site
    en = _load("en")
    missing = sorted(label for label in _constant_labels(html) if label not in en)
    assert not missing, f"labels missing from en.json: {missing[:10]}"


def test_every_translation_key_in_the_template_is_in_en_json() -> None:
    html = _html()
    en = _load("en")
    used = _translation_keys(html)
    assert used, "no t() calls found"
    unknown = sorted(key for key in used if key not in en)
    assert not unknown, f"keys missing from en.json: {unknown[:10]}"


def test_key_scan_reads_escaped_and_double_quoted_keys() -> None:
    sample = "{{ t('It\\'s here') }} :title=\"t(&quot;x&quot;)\" {{ t(\"Don't\", { a: 1 }) }} plural(n, '{count} chat', '{count} chats')"
    assert _translation_keys(sample) == {"It's here", "Don't", "{count} chat", "{count} chats"}


def test_nothing_in_the_template_shadows_t() -> None:
    html = _html()
    app = html[html.index('<div id="app"') :]
    assert not re.search(r"v-for=\"\(?t\b", app)
    assert not re.search(r"(?<![\w.$])t\s*=>|\(\s*t\s*[,)]\s*=>", app)
    assert len(re.findall(r"\b(?:const|let|var)\s+t\b", app)) == 1, "t is declared once, in setup()"


def test_setup_exposes_the_language_api() -> None:
    html = _html()
    returned = block(html, "                return {\n", "\n            }\n        }).mount('#app')")
    for name in (
        "t",
        "plural",
        "currentLocale",
        "uiLanguages",
        "usingSystemLocale",
        "setUiLanguage",
        "languageNativeName",
        "currentLanguageName",
    ):
        assert re.search(rf"^\s+{name},$", returned, re.M), name


def test_picker_sits_in_the_appearance_tab() -> None:
    html = _html()
    tab = block(html, "<!-- Appearance Tab -->", "<!-- General Tab -->")
    for marker in (
        "setUiLanguage('system')",
        "t('System language')",
        'v-for="lang in uiLanguages"',
        "setUiLanguage(lang.code)",
        "languageNativeName(lang.code)",
        "currentLanguageName",
        "usingSystemLocale",
    ):
        assert marker in tab, marker


def test_archived_names_never_go_through_t() -> None:
    html = _html()
    for expression in (
        "getChatName(",
        "folder.title",
        "message.text",
        "msg.text",
        "sender_name",
        "file_name",
        "snippet",
        "transcription",
    ):
        assert not re.search(rf"\bt\(\s*{re.escape(expression)}", html), expression
    body = const_function(html, "getChatName")
    assert "t(" not in re.sub(r"\w+t\(", "", body), "getChatName returns the archived name as is"


def test_whole_app_template_compiles() -> None:
    """Vue compiles the #app template; a broken quote in a t() call fails here."""
    if not NODE:
        pytest.skip("node is required")
    script = (
        (
            """
"use strict";
const fs = require("node:fs");
const html = fs.readFileSync(__INDEX__, "utf8");
const ENT = { amp: "&", lt: "<", gt: ">", quot: '"', apos: "'", nbsp: "\\u00a0", times: "\\u00d7", middot: "\\u00b7",
  hellip: "\\u2026", mdash: "\\u2014", ndash: "\\u2013", larr: "\\u2190", rarr: "\\u2192", bull: "\\u2022", copy: "\\u00a9" };
const decode = (v) => v.replace(/&(#x[0-9a-f]+|#\\d+|\\w+);/gi, (m, n) => {
  if (n[0] === "#") return String.fromCodePoint(n[1].toLowerCase() === "x" ? parseInt(n.slice(2), 16) : parseInt(n.slice(1), 10));
  if (!(n in ENT)) throw new Error("unknown entity " + m);
  return ENT[n];
});
// The browser build decodes entities through a detached element.
globalThis.document = { createElement: () => {
  const el = { textContent: "", children: [] };
  Object.defineProperty(el, "innerHTML", { set(v) {
    const attr = /^<div foo="([\\s\\S]*)">$/.exec(v);
    if (attr) { const value = decode(attr[1]); el.children = [{ getAttribute: () => value }]; }
    else el.textContent = decode(v);
  } });
  return el;
} };
const Vue = new Function(fs.readFileSync(__VUE__, "utf8") + ";return Vue")();
globalThis.Vue = Vue;
const start = html.indexOf('<div id="app"');
const open = html.indexOf(">", start) + 1;
const end = html.lastIndexOf("<script>", html.indexOf("createApp("));
let inner = html.slice(open, end);
inner = inner.slice(0, inner.lastIndexOf("</div>"));
const errors = [];
const render = Vue.compile(inner, { onError: (e) => errors.push(e.message) });
if (errors.length) throw new Error(errors.slice(0, 5).join("\\n"));
if (typeof render !== "function") throw new Error("no render function");
"""
        )
        .replace("__INDEX__", json.dumps(str(INDEX_HTML)))
        .replace("__VUE__", json.dumps(str(VUE_JS)))
    )
    run_node(script)


# --------------------------------------------------------------------------- mechanism (node)


def _language_script(
    body: str,
    *,
    stored: str | None = None,
    languages: tuple = ("en-US",),
    language_list_ok: bool = True,
    storage_throws: bool = False,
    real_vue: bool = False,
) -> str:
    """The real language block with stubbed browser objects, then ``body`` in an async IIFE.

    ``fetch`` answers ``languages.json`` at once; dictionary requests wait until the test
    calls ``answer(file, ok, data)``, so the order of arrivals is the test's to choose.
    ``real_vue`` takes ``ref`` and ``computed`` from the vendored Vue instead of stubs.
    """
    rows = json.loads((I18N_ROOT / "languages.json").read_text(encoding="utf-8"))
    reactivity = (
        f'const Vue = new Function(require("node:fs").readFileSync({json.dumps(str(VUE_JS))}, "utf8") + ";return Vue")();\n'
        "const { ref, computed } = Vue;"
        if real_vue
        else "const ref = (value) => ({ value });\nconst computed = (fn) => ({ get value() { return fn() } });"
    )
    prelude = f"""
"use strict";
const assert = require("node:assert/strict");
{reactivity}
const STORAGE_THROWS = {json.dumps(storage_throws)};
const store = new Map({json.dumps([["viewerLocale", stored]] if stored else [])});
const localStorage = {{
  getItem: (k) => {{ if (STORAGE_THROWS) throw new Error("denied"); return store.has(k) ? store.get(k) : null }},
  setItem: (k, v) => {{ if (STORAGE_THROWS) throw new Error("denied"); store.set(k, String(v)) }},
  removeItem: (k) => {{ if (STORAGE_THROWS) throw new Error("denied"); store.delete(k) }},
}};
const navigator = {{ languages: {json.dumps(list(languages))}, language: {json.dumps(languages[0] if languages else "")} }};
const document = {{ documentElement: {{ lang: "en", dir: "ltr" }} }};
const console = {{ warn() {{}}, log() {{}} }};
const requested = [];
const pending = {{}};
const fetch = (url, options) => {{
  requested.push(url);
  assert.equal(options.credentials, "same-origin");
  const file = url.split("/").pop();
  if (file === "languages.json") {{
    return Promise.resolve({{ ok: {json.dumps(language_list_ok)}, status: {200 if language_list_ok else 500},
      json: async () => {json.dumps(rows, ensure_ascii=False)} }});
  }}
  return new Promise((resolve) => {{ pending[decodeURIComponent(file)] = resolve }});
}};
const answer = (file, ok, data) => pending[file]({{ ok, status: ok ? 200 : 404, json: async () => data }});
const tick = () => new Promise((resolve) => setTimeout(resolve, 0));
"""
    return (
        prelude
        + _language_block(_html())
        + "\n;(async () => {\n"
        + body
        + "\n})().catch((error) => { process.stderr.write(String(error.stack) + '\\n'); process.exit(1); });\n"
    )


def test_english_reader_needs_no_dictionary() -> None:
    run_node(
        _language_script("""
await tick();
assert.deepEqual(requested, ['/static/i18n/languages.json'], 'English fetches no dictionary');
assert.equal(currentLocale.value, 'en');
assert.equal(document.documentElement.lang, 'en');
assert.equal(t('Search'), 'Search');
assert.equal(t('{count} of {total}', { count: 3, total: 9 }), '3 of 9');
assert.equal(usingSystemLocale.value, true);
assert.deepEqual(uiLanguages.value.map((row) => row.code), ['en', 'es', 'zh-hans', 'zh-hant']);
""")
    )


def test_browser_language_picks_the_dictionary_and_t_translates() -> None:
    run_node(
        _language_script(
            """
await tick();
assert.equal(currentLocale.value, 'en', 'English until the dictionary arrives');
answer('es.json', true, { 'No results': 'Sin resultados', '{current} of {total}': '{current} de {total}', 'Bad': 42, 'Null': null });
await tick(); await tick();
assert.equal(currentLocale.value, 'es');
assert.equal(document.documentElement.lang, 'es');
assert.equal(document.documentElement.dir, 'ltr');
assert.equal(t('No results'), 'Sin resultados');
assert.equal(t('{current} of {total}', { current: 3, total: 12 }), '3 de 12');
assert.equal(t('{current} of {total}', { current: 3 }), '{current} de {total}'.replace('{current}', '3'), 'a missing value stays as written');
assert.equal(t('Missing key'), 'Missing key', 'English is the fallback');
assert.equal(t('Bad'), 'Bad', 'a non-string value falls back to English');
assert.equal(t('Null'), 'Null');
assert.equal(t('constructor'), 'constructor', 'an inherited property is not an entry');
assert.equal(t('toString'), 'toString');
assert.equal(t(''), '');
assert.equal(currentLanguageName.value, 'Español');
""",
            languages=("es-MX", "en"),
        )
    )


def test_a_remembered_choice_beats_the_browser() -> None:
    run_node(
        _language_script(
            """
await tick();
assert.ok(requested.includes('/static/i18n/zh-hant.json'));
assert.equal(usingSystemLocale.value, false);
answer('zh-hant.json', true, { Search: '搜尋' });
await tick(); await tick();
assert.equal(t('Search'), '搜尋');
assert.equal(document.documentElement.lang, 'zh-hant');
""",
            stored="zh-hant",
            languages=("es-ES",),
        )
    )


def test_picking_and_resetting_to_the_system_language() -> None:
    run_node(
        _language_script("""
await tick();
const picking = setUiLanguage('zh-hans');
assert.equal(store.get('viewerLocale'), 'zh-hans', 'the choice is remembered at once');
assert.equal(usingSystemLocale.value, false);
answer('zh-hans.json', true, { Search: '搜索' });
await picking;
assert.equal(t('Search'), '搜索');
await setUiLanguage('system');
assert.equal(store.has('viewerLocale'), false, 'System language forgets the choice');
assert.equal(usingSystemLocale.value, true);
assert.equal(currentLocale.value, 'en', 'the browser asks for English');
assert.equal(t('Search'), 'Search');
await setUiLanguage('fr');
assert.equal(store.has('viewerLocale'), false, 'an unknown code is ignored');
assert.equal(currentLocale.value, 'en');
""")
    )


def test_a_late_dictionary_never_overrides_a_newer_choice() -> None:
    run_node(
        _language_script("""
await tick();
// Spanish is slow; English is picked meanwhile.
const slowSpanish = setUiLanguage('es');
await setUiLanguage('en');
answer('es.json', true, { Search: 'Buscar' });
await slowSpanish;
assert.equal(currentLocale.value, 'en', 'English stays');
assert.equal(t('Search'), 'Search');
assert.equal(document.documentElement.lang, 'en');

// Spanish will fail; Simplified Chinese is picked meanwhile and loads first.
const failingSpanish = setUiLanguage('es');
const chinese = setUiLanguage('zh-hans');
answer('zh-hans.json', true, { Search: '搜索' });
await chinese;
answer('es.json', false, null);
await failingSpanish;
assert.equal(currentLocale.value, 'zh-hans', 'a late failure does not fall back to English');
assert.equal(t('Search'), '搜索');
assert.equal(document.documentElement.lang, 'zh-hans');

// A late success after a newer dictionary loaded.
const lateSpanish = setUiLanguage('es');
const chineseAgain = setUiLanguage('zh-hans');
answer('zh-hans.json', true, { Search: '搜索' });
await chineseAgain;
answer('es.json', true, { Search: 'Buscar' });
await lateSpanish;
await tick();
assert.equal(currentLocale.value, 'zh-hans');
assert.equal(t('Search'), '搜索');
""")
    )


def test_a_label_computed_before_the_dictionary_arrives_updates_with_real_vue() -> None:
    """The page renders in English first; a translated dictionary landing later re-renders.

    i18nData is a plain object and currentLocale the one reactive source, so this runs on
    Vue's own ref and computed to prove a cached computed picks the new language up.
    """
    run_node(
        _language_script(
            """
await tick();
const label = computed(() => t('Search'));
const counted = computed(() => t('{count} of {total}', { count: 2, total: 5 }));
assert.equal(label.value, 'Search');
assert.equal(counted.value, '2 of 5');
answer('es.json', true, { Search: 'Buscar', '{count} of {total}': '{count} de {total}' });
await tick(); await tick();
assert.equal(currentLocale.value, 'es');
assert.equal(label.value, 'Buscar', 'the computed re-ran after the dictionary arrived');
assert.equal(counted.value, '2 de 5');
const english = setUiLanguage('en');
await english;
assert.equal(label.value, 'Search');
""",
            languages=("es-ES",),
            real_vue=True,
        )
    )


def test_a_failed_or_malformed_dictionary_leaves_english() -> None:
    run_node(
        _language_script("""
await tick();
const failing = setUiLanguage('es');
answer('es.json', false, null);
await failing;
assert.equal(currentLocale.value, 'en');
assert.equal(t('Search'), 'Search');
const malformed = setUiLanguage('zh-hans');
answer('zh-hans.json', true, ['not', 'an', 'object']);
await malformed;
assert.equal(currentLocale.value, 'en');
assert.equal(document.documentElement.lang, 'en');
""")
    )


def test_a_missing_language_list_keeps_english_only() -> None:
    run_node(
        _language_script(
            """
await tick();
assert.deepEqual(uiLanguages.value.map((row) => row.code), ['en']);
assert.equal(currentLocale.value, 'en');
assert.deepEqual(requested, ['/static/i18n/languages.json']);
""",
            languages=("es-ES",),
            language_list_ok=False,
        )
    )


def test_blocked_storage_does_not_break_the_language() -> None:
    run_node(
        _language_script(
            """
await tick();
assert.equal(usingSystemLocale.value, true);
const picking = setUiLanguage('es');
answer('es.json', true, { Search: 'Buscar' });
await picking;
assert.equal(t('Search'), 'Buscar', 'the choice applies for this visit');
""",
            storage_throws=True,
        )
    )


def test_locale_aliases_cover_chinese_regions() -> None:
    run_node(
        """
"use strict";
const assert = require("node:assert/strict");
const available = new Set(['en', 'es', 'zh-hans', 'zh-hant']);
"""
        + const_function(_html(), "resolveLocaleCode")
        + """
assert.equal(resolveLocaleCode('zh-CN', available), 'zh-hans');
assert.equal(resolveLocaleCode('zh-SG', available), 'zh-hans');
assert.equal(resolveLocaleCode('zh', available), 'zh-hans');
assert.equal(resolveLocaleCode('zh-TW', available), 'zh-hant');
assert.equal(resolveLocaleCode('zh-HK', available), 'zh-hant');
assert.equal(resolveLocaleCode('zh-Hant-TW', available), 'zh-hant');
assert.equal(resolveLocaleCode('zh-Hans-CN', available), 'zh-hans');
assert.equal(resolveLocaleCode('es-MX', available), 'es');
assert.equal(resolveLocaleCode('en-US', available), 'en');
assert.equal(resolveLocaleCode('fr-FR', available), null);
assert.equal(resolveLocaleCode('', available), null);
"""
    )


def test_plural_picks_the_form_and_groups_the_count() -> None:
    html = _html()
    run_node(
        """
"use strict";
const assert = require("node:assert/strict");
const t = (key, params) => key.replace(/\\{(\\w+)\\}/g, (m, name) => params && params[name] != null ? String(params[name]) : m);
"""
        + "const formatCount = (n) => (Number(n) || 0).toLocaleString('en-US')\n"
        + const_function(html, "plural")
        + """
assert.equal(plural(12345, '{count} message', '{count} messages'), '12,345 messages');
assert.equal(plural(1, '{count} message', '{count} messages'), '1 message');
assert.equal(plural('1', '{count} chat', '{count} chats'), '1 chat');
assert.equal(plural(0, '{count} chat', '{count} chats'), '0 chats');
"""
    )


# --------------------------------------------------------------------------- serving


def test_dictionaries_are_served_without_signing_in() -> None:
    """The sign-in form is translated, so the dictionaries load before any login."""
    from fastapi.testclient import TestClient

    import src.web.main as main_mod

    client = TestClient(main_mod.app, raise_server_exceptions=False)
    for name in ("languages.json", "es.json", "en.json"):
        response = client.get(f"/static/i18n/{name}")
        assert response.status_code == 200, name
        assert response.json()
        assert "default-src 'self'" in response.headers["content-security-policy"]


def test_service_worker_leaves_static_files_to_the_network() -> None:
    """A dictionary is never answered from a service worker cache, so an update shows."""
    sw = (INDEX_HTML.parent.parent / "static" / "sw.js").read_text(encoding="utf-8")
    assert "/static/i18n" not in sw
    assert "url.pathname.startsWith('/static/')" not in sw
