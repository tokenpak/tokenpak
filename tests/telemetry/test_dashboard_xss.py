# SPDX-License-Identifier: Apache-2.0
"""Stored text must stay text in the telemetry dashboard.

The names of models, agents and traces come from requests. A browser decodes the HTML
escapes of an attribute before it runs the attribute as a script, so escaped text in an
``onclick`` attribute still runs.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
import time
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, parse_qsl, quote, unquote, urlsplit

import pytest

pytest.importorskip("fastapi", reason="fastapi is optional (install [serve] or [telemetry])")

from starlette.testclient import TestClient  # noqa: E402

from tokenpak.telemetry import dashboard as dashboard_package  # noqa: E402
from tokenpak.telemetry.models import Cost, Segment, TelemetryEvent, Usage  # noqa: E402
from tokenpak.telemetry.rollups import RollupEngine  # noqa: E402
from tokenpak.telemetry.server import create_app  # noqa: E402
from tokenpak.telemetry.storage import TelemetryDB  # noqa: E402

DASHBOARD = Path(dashboard_package.__file__).parent
PAGES = ["finops", "engineering", "audit", "integration", "settings", "glossary"]
IN_SCRIPT = "x'),stolen('%s'),('"
IN_HTML = '%s"><img src=x onerror="stolen()"></script><img src=x>'


def names(text):
    return {key: text % key for key in ("trace", "provider", "model", "agent")}


# The trace of the second row has no slash, because the route takes one part of a path.
ROWS = [
    names(IN_SCRIPT),
    {**names(IN_HTML), "trace": 'trace"><img src=x onerror="stolen()">'},
]


class Page(HTMLParser):
    def __init__(self, text):
        super().__init__()
        self.tags = []
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, {name: value or "" for name, value in attrs}))

    def rows(self, kind):
        return [attrs for _tag, attrs in self.tags if attrs.get("data-click") == kind]


def assert_text_stays_text(page):
    """No stored text became an element (each has an image) or an inline script."""
    for tag, attrs in page.tags:
        assert tag != "img", attrs
        for name, value in attrs.items():
            if name.startswith("on") or value.lower().startswith("javascript:"):
                assert "stolen" not in value, (tag, name, value)


@pytest.fixture(scope="module")
def client():
    storage = TelemetryDB(":memory:")
    for number, row in enumerate(ROWS):
        storage.insert_trace(
            TelemetryEvent(
                trace_id=row["trace"],
                request_id=f"r{number}",
                event_type="request_end",
                ts=time.time() - 60 * number,
                provider=row["provider"],
                model=row["model"],
                agent_id=row["agent"],
                status=IN_HTML % "status",
            ),
            Usage(trace_id=row["trace"], input_billed=1000, output_billed=10, total_tokens=1010),
            Cost(trace_id=row["trace"], cost_total=0.5, savings_total=0.25),
            [
                Segment(
                    trace_id=row["trace"],
                    segment_id=f"s{number}",
                    order=0,
                    segment_type=IN_HTML % "type",
                    final_hash="abc",
                    tokens_raw=900,
                    tokens_after_qmd=700,
                    tokens_after_tp=500,
                )
            ],
        )
    with TestClient(create_app(storage=storage)) as test_client:
        days = [time.strftime("%Y-%m-%d", time.gmtime(time.time() + n * 86400)) for n in (-1, 1)]
        answer = test_client.post(
            "/v1/rollups/rebuild", params={"from_date": days[0], "to_date": days[1]}
        )
        assert answer.status_code == 200, answer.text
        yield test_client


@pytest.mark.parametrize("page", PAGES)
def test_each_page_shows_stored_text_as_text(client, page):
    answer = client.get(f"/dashboard/{page}")
    assert answer.status_code == 200
    assert_text_stays_text(Page(answer.text))


@pytest.mark.parametrize("page", ["finops", "engineering", "audit"])
def test_clicks_get_the_exact_text(client, page):
    for partial in (0, 1):
        found = Page(client.get(f"/dashboard/{page}", params={"partial": partial}).text)
        chips = {(row["data-key"], row["data-value"]) for row in found.rows("filter")}
        for row in ROWS:
            wanted = {("agent", row["agent"])}
            if page != "engineering":
                wanted |= {("provider", row["provider"]), ("model", row["model"])}
            assert wanted <= chips
        traces = found.rows({"audit": "trace", "engineering": "audit"}.get(page, "none"))
        wanted = {row["trace"] for row in ROWS} if page != "finops" else set()
        assert {row["data-trace-id"] for row in traces} == wanted


def test_a_filter_stays_one_value(client):
    """It goes into the address of the next request, where `&` starts another filter."""
    values = {
        "provider": 'a&model=b"><img src=x>',
        "model": "m 1&agent=c",
        "agent": "é+%26",
        "status": "ok&days=9",
        "compression": "x#y",
    }
    page = Page(client.get("/dashboard/audit", params=values).text)
    assert_text_stays_text(page)
    (address,) = [attrs["hx-get"] for _tag, attrs in page.tags if "hx-get" in attrs]
    assert parse_qs(urlsplit(address).query) == {
        **{name: [value] for name, value in values.items()},
        "days": ["7"],
        "partial": ["1"],
    }


@pytest.mark.parametrize("page", ["audit", "engineering"])
def test_an_empty_filter_is_no_filter(client, page):
    """The Refresh button sends each filter, also those without a value."""

    def traces(**filters):
        found = Page(client.get(f"/dashboard/{page}", params={"partial": 1, **filters}).text)
        return {attrs["data-trace-id"] for _tag, attrs in found.tags if "data-trace-id" in attrs}

    first, second = ROWS
    everything = {first["trace"], second["trace"]}
    assert traces() == traces(provider="", model="", agent="") == everything
    assert traces(provider="", model=first["model"], agent="") == {first["trace"]}


def test_the_page_has_the_parts_of_the_trace_viewer(client):
    page = Page(client.get("/dashboard/audit").text)
    scripts = [attrs.get("src") for tag, attrs in page.tags if tag == "script"]
    for name in ("click-actions.js", "drawer.js"):
        assert f"/dashboard/static/js/{name}" in scripts
        assert client.get(f"/dashboard/static/js/{name}").status_code == 200
    classes = {name for _tag, attrs in page.tags for name in attrs.get("class", "").split()}
    parts = {"context-drawer", "drawer-overlay", "drawer-title", "drawer-body", "drawer-footer"}
    assert parts <= classes


@pytest.mark.parametrize("row", ROWS)
def test_the_trace_as_json(client, row):
    path = f"/dashboard/audit/trace/{quote(row['trace'], safe='')}"
    answer = client.get(path, params={"format": "json"})
    assert answer.status_code == 200
    assert answer.headers["content-type"] == "application/json"
    data = answer.json()
    assert data["event"]["model"] == row["model"]
    assert re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d", data["event"]["ts_iso"])
    assert (data["usage"]["input_billed"], data["cost"]["cost_total"]) == (1000, 0.5)
    (segment,) = data["segments"]
    tokens = [segment[name] for name in ("tokens_raw", "tokens_qmd", "tokens_tp")]
    assert tokens == [900, 700, 500]
    panel = client.get(path)
    assert panel.headers["content-type"].startswith("text/html")
    assert_text_stays_text(Page(panel.text))
    assert "500" in panel.text and "abc" in panel.text


def test_a_trace_that_is_not_there(client):
    assert client.get("/dashboard/audit/trace/none?format=json").status_code == 404
    assert client.get("/dashboard/audit/trace/none").status_code == 200


@pytest.mark.parametrize("stored", [None, "x", float("inf"), 1e300, -1e300])
def test_a_stored_time_that_is_no_time(stored):
    from tokenpak.telemetry.dashboard.dashboard import _utc_time

    assert _utc_time(stored) == ""


def test_no_page_loads_a_script_of_another_server(client):
    """The embed examples of the integration page were parts of the page itself."""
    for name in PAGES:
        for tag, attrs in Page(client.get(f"/dashboard/{name}").text).tags:
            if tag in ("script", "iframe", "tokenpak-dashboard"):
                address = attrs.get("src", "") + attrs.get("data-source", "")
                assert not urlsplit(address).netloc, (name, tag, attrs)
    assert "&lt;iframe src=" in client.get("/dashboard/integration").text


@pytest.mark.parametrize("row", ROWS)
@pytest.mark.parametrize("path", ["/v1/exports/trace/", "/dashboard/export/trace/"])
def test_the_file_name_of_an_export(client, path, row):
    answer = client.get(path + quote(row["trace"], safe=""))
    assert answer.status_code == 200
    name = re.fullmatch(r'attachment; filename="?([^"]*)"?', answer.headers["content-disposition"])
    assert re.fullmatch(r"[A-Za-z0-9._-]+", name[1])


def test_a_rebuild_has_a_limit(client):
    """Each day costs several queries."""
    for end, status in (("2010-01-07", 200), ("2010-01-08", 422), ("9999-12-31", 422)):
        dates = {"from_date": "2000-01-01", "to_date": end}
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(RollupEngine, "rebuild_all_rollups", lambda *_args: {"days": 1})
            answer = client.post("/v1/rollups/rebuild", params=dates)
        assert answer.status_code == status, end


def own_files(kind):
    for path in sorted(DASHBOARD.rglob(f"*.{kind}")):
        if not path.name.endswith(".min.js"):
            yield path, path.read_text(encoding="utf-8")


def test_no_source_puts_a_value_into_an_inline_script():
    """Put it into a data attribute, and read it in click-actions.js."""
    seen = 0
    for kind in ("html", "js"):
        for path, text in own_files(kind):
            seen += 1
            for found in re.findall(r"""\son[a-z]+\s*=\s*(?:"[^"]*"|'[^']*')""", text):
                assert "{{" not in found and "${" not in found, (path.name, found)
            # A part that ends before the attribute does, as in `onclick="f(' + name`.
            for found in re.findall(r"""\son[a-z]+=\\?["'][^"'`\n]*["'`]+\s*\+""", text):
                pytest.fail(f"{path.name}: {found}")
            for found in re.findall(r"""(?:href|src)\s*=\s*["']javascript:[^"']*""", text):
                pytest.fail(f"{path.name}: {found}")
    assert seen > 40


NODE = shutil.which("node")
DRIVER = r"""
const fs = require('fs');
const [script, answer] = JSON.parse(fs.readFileSync(0, 'utf8'));
const element = () => ({
  innerHTML: '', textContent: '', listeners: [], parts: {},
  classList: { set: new Set(), add(c) { this.set.add(c); }, remove(c) { this.set.delete(c); },
               contains(c) { return this.set.has(c); } },
  addEventListener(kind, listener) { this.listeners.push(listener); },
  querySelector(name) { return this.parts[name] ||= element(); },
  focus() {},
});
const drawer = element();
const copied = [];
global.window = {};
let close;
global.document = { body: element(),
  addEventListener(kind, found) { if (kind === 'keydown') close = () => found({ key: 'Escape' }); },
  querySelector: name => name === '.context-drawer' ? drawer : element() };
Object.defineProperty(global, 'navigator', { value: { clipboard: { writeText: async t => copied.push(t) } } });
const asked = [];
global.fetch = async url => { asked.push(url); return { ok: answer !== null, status: 500, json: async () => answer }; };
eval(script);
const id = answer ? answer.event.trace_id : "x'),stolen('trace'),('";
const click = name => drawer.listeners.forEach(listener => listener(
  { target: { closest: () => ({ dataset: { drawerAction: name }, textContent: '' }) } }));
(async () => {
  await window.TokenPakDrawer.loadTrace(id);
  if (answer) { click('copy-id'); click('copy-json'); } else click('retry');
  close();  // And open another one before the drawer is away.
  await window.TokenPakDrawer.loadTrace(id);
  await new Promise(done => setTimeout(done, 400));
  await new Promise(done => setTimeout(done, 20));
  console.log(JSON.stringify({ html: ['.drawer-body', '.drawer-footer'].map(n => drawer.parts[n].innerHTML),
    title: drawer.parts['.drawer-title'].textContent, open: drawer.classList.contains('open'), copied, asked }));
  process.exit(0);
})();
"""


def run_node(program, *given):
    done = subprocess.run(
        [NODE, "-e", program], input=json.dumps(given).encode(), capture_output=True, timeout=60
    )
    assert done.returncode == 0, done.stderr.decode()
    return json.loads(done.stdout)


CLICKS = r"""
const [script, elements] = JSON.parse(require('fs').readFileSync(0, 'utf8'));
let listener;
const calls = [];
const call = name => (...args) => calls.push([name, ...args.filter(arg => typeof arg !== 'object')]);
const start = 'http://127.0.0.1/dashboard/finops?days=7';
global.window = { location: { href: start, reload: call('reload') }, clearFilter: call('clearFilter'),
  clearAllFilters: call('clearAllFilters'), applySort: call('applySort'), applyPage: call('applyPage'),
  copyText: call('copyText'), TokenPakDrawer: { loadTrace: call('loadTrace') },
  TokenPakMilestones: { dismissMilestone: call('dismissMilestone') }, CompareMode: { setRange: call('setRange') } };
global.document = { addEventListener(_kind, found) { listener = found; } };
eval(script);
for (const dataset of elements) {
  window.location.href = start;
  const before = calls.length;
  listener({ target: { closest: () => ({ dataset, tagName: 'A' }) }, preventDefault() {} });
  if (calls.length === before) calls.push(['go', window.location.href]);
}
console.log(JSON.stringify(calls));
"""


@pytest.mark.skipif(NODE is None, reason="needs Node.js")
def test_each_click_uses_the_exact_text(client):
    def dataset(attrs):
        names = {
            name: re.sub(r"-(.)", lambda found: found[1].upper(), name[5:])
            for name in attrs
            if name.startswith("data-")
        }
        return {names[name]: attrs[name] for name in names}

    clicks = [{"click": "milestone", "value": "7"}, {"click": "reload"}, {"click": "page"}]
    clicks += [{"click": "compare", "value": "a"}, {"click": "clear-filters"}]
    for page in ("finops", "engineering", "audit", "audit?model=x"):
        for _tag, attrs in Page(client.get(f"/dashboard/{page}").text).tags:
            if "data-click" in attrs:
                clicks.append(dataset(attrs))
    script = (DASHBOARD / "static/js/click-actions.js").read_text(encoding="utf-8")
    calls = run_node(CLICKS, script, clicks)
    assert len(calls) == len(clicks)
    names = {"trace": "loadTrace", "copy": "copyText", "sort": "applySort", "page": "applyPage"}
    names |= {"clear-filter": "clearFilter", "clear-filters": "clearAllFilters"}
    names |= {"milestone": "dismissMilestone", "compare": "setRange", "reload": "reload"}
    seen = set()
    for data, (name, *args) in zip(clicks, calls):
        seen.add(data["click"])
        if data["click"] in ("filter", "audit"):
            query = parse_qs(urlsplit(args[0]).query)
            if data["click"] == "filter":
                assert query == {"days": ["7"], data["key"]: [data["value"]]}
            else:
                assert query == {"provider": [data["provider"]], "search": [data["traceId"]]}
        else:
            assert name == names[data["click"]]
            assert data.get("traceId", data.get("value", data.get("key"))) in (
                None,
                *map(str, args),
            )
    assert seen >= {"filter", "audit", "trace", "copy", "clear-filter", *names} - {"sort"}


def test_a_hidden_name_has_no_click(monkeypatch):
    """A filter with the shown name finds nothing. A failure does not print a name."""
    monkeypatch.setattr(logging.getLogger("httpx"), "disabled", True)  # It shows the address.
    secret = "m AKIA" + "QZ7RTYLK3MNBV8WX"
    literal = "about [REDACTED:"  # A name with this text, but without a secret.
    storage = TelemetryDB(":memory:")
    for key, name in (("t0", secret), ("t1", "clean"), ("t2", literal)):
        event = TelemetryEvent(
            trace_id=key, request_id=key, ts=time.time(), provider=name, model=name, agent_id=name
        )
        storage.insert_trace(event, Usage(trace_id=key), Cost(trace_id=key, cost_total=1.0), [])
    days = [time.strftime("%Y-%m-%d", time.gmtime(time.time() + n * 86400)) for n in (-1, 1)]
    with TestClient(create_app(storage=storage)) as test_client:
        dates = {"from_date": days[0], "to_date": days[1]}
        assert test_client.post("/v1/rollups/rebuild", params=dates).status_code == 200
        pages = {
            page: Page(test_client.get(f"/dashboard/{page}").text)
            for page in ("finops", "engineering", "audit")
        }
        filtered = Page(test_client.get("/dashboard/audit", params={"model": secret}).text)
    for page, found in pages.items():
        only_clean = {row["data-value"] for row in found.rows("filter")} == {"clean", literal}
        assert only_clean, page
        options = [attrs for tag, attrs in found.tags if tag == "option"]
        hidden = [attrs for attrs in options if "[REDACTED:aws" in attrs["value"]]
        disabled = [attrs for attrs in options if "disabled" in attrs]
        same = len(hidden) == 3 and disabled == hidden
        assert same, page
    rows = {row["data-trace-id"]: row for row in pages["engineering"].rows("audit")}
    providers = [
        rows[key].get("data-provider") == name for key, name in (("t0", None), ("t1", "clean"))
    ]
    assert providers == [True, True]
    # The browser does not keep such a filter in its list of recent filters.
    (kept,) = [a["data-filter-state"] for _tag, a in filtered.tags if "data-filter-state" in a]
    assert json.loads(kept)["hidden"] == ["model"]
    # The list has the filter as its value, so Refresh asks for the same rows.
    options = [attrs for tag, attrs in filtered.tags if tag == "option" and "selected" in attrs]
    refs = [attrs["data-ref"] for attrs in options if "data-ref" in attrs]
    (reload,) = [
        attrs["hx-get"] for _tag, attrs in filtered.tags if attrs.get("id") == "main-content"
    ]
    asked = parse_qs(urlsplit(reload).query)
    assert len(refs) == 1 and asked["model_ref"] == refs and "model" not in asked
    if NODE:
        script = (DASHBOARD / "static/js/click-actions.js").read_text(encoding="utf-8")
        ((_go, address),) = run_node(CLICKS, script, [{"click": "audit", "traceId": "t0"}])
        assert parse_qs(urlsplit(address).query) == {"search": ["t0"]}


FILTERS = r"""
const [script, search, lists, pick] = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const listen = {};
const parts = {};
for (const [key, options] of Object.entries(lists)) parts['filter-' + key] = {
  options: options.map(([value, ref]) => ({ value, dataset: ref ? { ref } : {} })), selectedIndex: 0,
  get selectedOptions() { return this.options.slice(this.selectedIndex, this.selectedIndex + 1); },
  get value() { return this.options[this.selectedIndex]?.value ?? ''; },
  addEventListener(_kind, found) { listen[key] = found; },
};
const asked = [];
const main = { dataset: { basePath: '/dashboard/audit' }, setAttribute: (_name, value) => asked.push(value) };
parts['main-content'] = main;
parts['filter-clear-btn'] = { addEventListener(_kind, found) { listen.clear = found; } };
global.window = { location: { pathname: '/dashboard/audit', search }, addEventListener() {} };
global.history = { replaceState: (_state, _title, url) => asked.push(url) };
global.htmx = { process() {}, trigger() {} };
global.setTimeout = run => run();
global.document = { readyState: 'complete', querySelectorAll: () => [], addEventListener() {},
  getElementById: id => parts[id] ?? null };
eval(script);
const first = parts['filter-model'].selectedIndex;
if (pick === 'clear') listen.clear();
else {
  if (pick !== null) parts['filter-model'].selectedIndex = pick;
  listen.model();
}
console.log(JSON.stringify([first, ...asked]));
"""


@pytest.mark.skipif(NODE is None, reason="needs Node.js")
def test_the_filter_lists_keep_a_hidden_name_apart_from_a_name():
    script = (DASHBOARD / "static/js/filters.js").read_text(encoding="utf-8")
    hidden = [["", None], ["S", "S"], ["S", None], ["clean", None]]
    lists = {"provider": [["", None]], "model": hidden, "agent": [["", None]]}

    def after(search, pick=None):
        first, *asked = run_node(FILTERS, script, search, lists, pick)
        address, reload = (dict(parse_qsl(urlsplit(url).query)) for url in asked)
        assert {urlsplit(url).path for url in asked} == {"/dashboard/audit"}
        names = {key: value for key, value in reload.items() if key.startswith("model") and value}
        assert {key: value for key, value in address.items() if key.startswith("model")} == names
        return first, names

    assert after("?model_ref=S") == (1, {"model_ref": "S"})
    assert after("?model=S") == (2, {"model": "S"})
    assert after("?model=clean&model_ref=S") == (3, {"model": "clean"})
    # A name that is picked takes the place of the hidden one, also with the same text.
    assert after("?model_ref=S", 2) == (1, {"model": "S"})
    # Without a filter, the address is the one of the page.
    for search, pick in (("?model=clean", "clear"), ("?model_ref=S", "clear"), ("?model=clean", 0)):
        _first, address, _reload = run_node(FILTERS, script, search, lists, pick)
        assert address == "/dashboard/audit"


SORT = r"""
const [script, clicks] = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const icon = {};
const head = kind => ({ classList: { contains: name => name === kind }, querySelector: () => icon, setAttribute() {} });
const row = (name, cost) => ({ cells: [{ dataset: {}, textContent: name }, { dataset: { val: cost }, textContent: '$' }] });
let rows = [row('b', '10'), row('a', '9'), row('c', '100')];
const heads = [head('col-str'), head('col-num')];
const body = { querySelectorAll: () => rows, appendChild(r) { rows = [...rows.filter(x => x !== r), r]; } };
const table = { dataset: {}, querySelector: () => body,
  querySelectorAll: what => what === 'thead th' ? heads : [] };
global.window = {};
global.document = { addEventListener() {}, getElementById: id => id === 'tbl-eng-agent' ? table : null };
(0, eval)(script);
console.log(JSON.stringify(clicks.map(column => {
  window.sortTable('tbl-eng-agent', column);
  return rows.map(r => r.cells[0].textContent).join('') + icon.textContent;
})));
"""


@pytest.mark.skipif(NODE is None, reason="needs Node.js")
def test_a_click_on_a_head_sorts_the_table():
    script = (DASHBOARD / "static/js/charts/chart-factory.js").read_text(encoding="utf-8")
    assert run_node(SORT, script, [1, 1, 0]) == ["abc\u25b2", "cba\u25bc", "abc\u25b2"]


RECENT = r"""
const [script, kept, search, state] = JSON.parse(require('fs').readFileSync(0, 'utf8'));
global.localStorage = { getItem: key => kept[key] ?? null, setItem(key, value) { kept[key] = value; },
  removeItem(key) { delete kept[key]; } };
global.window = {};
global.location = { pathname: '/dashboard/audit', search };
global.document = { readyState: 'complete', body: { addEventListener() {} },
  getElementById: id => id === 'filter-state' && state
    ? { dataset: { filterState: JSON.stringify(state) } } : null };
eval(script);
console.log(JSON.stringify([window.TPPrefs.getRecentFilters().map(entry => entry.filters),
  JSON.parse(kept.tp_session ?? 'null')?.filters ?? null, JSON.stringify(kept).includes('private'),
  'tp_prefs' in kept]));
"""


@pytest.mark.skipif(NODE is None, reason="needs Node.js")
def test_the_browser_keeps_only_a_filter_that_the_server_confirms():
    script = (DASHBOARD / "static/js/user-prefs.js").read_text(encoding="utf-8")

    def kept(search, filters, hidden=(), before=None):
        state = filters and {"filters": filters, "hidden": list(hidden)}
        return run_node(RECENT, script, before or {}, search, state)

    clean = {"days": "30", "model": "clean"}
    assert kept("?days=30&model=clean", clean) == [[clean], clean, False, False]
    # The page has another model than the address, or no answer of the server is there.
    for state in ({"days": "30", "model": "other"}, None):
        assert kept("?days=30&model=private", state) == [[], None, False, False]
    private = {"days": "30", "model": "private"}
    days = {"days": "30"}
    assert kept("?days=30&model=private", private, ["model"]) == [[days], days, False, False]
    # The last one of a repeated filter is the one that the server uses.
    assert kept("?days=30&model=private&model=clean", clean)[:3] == [[clean], clean, False]
    assert kept("?days=30&model=clean&model=private", clean)[:3] == [[], None, False]
    # What an earlier version kept is thrown away, but not the settings of the user.
    now = time.time() * 1000
    before = {
        "tp_recent_filters": json.dumps([{"filters": private, "ts": now}]),
        "tp_session": json.dumps({"v": 1, "page": "audit", "filters": private, "ts": now}),
        "tp_prefs": json.dumps({"v": 1}),
    }
    assert kept("", None, before=before) == [[], None, False, True]


@pytest.mark.parametrize("name", ["exportTableCSV", "sortTable"])
def test_each_page_with_a_table_loads_its_functions(client, name):
    """The engineering page had the buttons, but only the FinOps page had the functions."""
    for page in ("finops", "engineering"):
        text = client.get(f"/dashboard/{page}").text
        assert f'onclick="{name}(' in text
        found = [attrs.get("src", "") for tag, attrs in Page(text).tags if tag == "script"]
        sources = [client.get(src).text for src in found if src]
        assert any(f"window.{name} = " in source for source in [text, *sources]), page


EMBED = r"""
const [script, source, origins] = JSON.parse(require('fs').readFileSync(0, 'utf8'));
let embed, listener;
global.HTMLElement = class {};
global.customElements = { define(_name, found) { embed = found; }, get() {} };
global.window = { addEventListener(_kind, found) { listener = found; } };
eval(script);
const seen = [];
const element = Object.create(embed.prototype);
Object.assign(element, { _state: { dataSource: source }, _emit: (_name, payload) => seen.push(payload) });
element._setupMsg();
for (const origin of origins) listener({ origin, data: { type: 'tp-trace-click', payload: origin } });
console.log(JSON.stringify(seen));
"""


@pytest.mark.skipif(NODE is None, reason="needs Node.js")
def test_the_embed_script_reads_messages_of_its_own_server_only():
    script = (DASHBOARD / "static/embed/tokenpak-dashboard.js").read_text(encoding="utf-8")
    others = ["http://localhost.evil.test", "http://localhost:17888", "https://localhost", "null"]
    seen = run_node(EMBED, script, "http://localhost/x", ["http://localhost", *others])
    assert seen == ["http://localhost"]


@pytest.mark.skipif(NODE is None, reason="needs Node.js")
@pytest.mark.parametrize("row", [*ROWS, None])
def test_the_trace_viewer(row):
    answer = row and {
        "event": {
            "trace_id": row["trace"],
            **{name: row[name] for name in ("provider", "model")},
            "agent_id": row["agent"],
            "ts_iso": IN_HTML % "time",
            "status": IN_HTML % "status",
            "duration_ms": IN_HTML % "1",
            "retry_count": IN_HTML % "2",
        },
        "usage": {"input_billed": IN_HTML % "3", "cache_read": 5},
        "cost": {"cost_total": IN_HTML % "4", "pricing_version": IN_HTML % "5"},
        "segments": [{"segment_type": IN_HTML % "6", "tokens_raw": IN_HTML % "7"}],
    }
    script = (DASHBOARD / "static/js/drawer.js").read_text(encoding="utf-8")
    result = run_node(DRIVER, script, answer)
    assert result["open"]
    trace = row["trace"] if row else IN_SCRIPT % "trace"
    assert result["title"] == f"Trace: {trace[:20]}…"
    assert "stolen" in result["html"][bool(not row)]
    for html in result["html"]:
        assert_text_stays_text(Page(html))
    path = urlsplit(result["asked"][0]).path
    assert (path.count("/"), unquote(path)) == (4, f"/dashboard/audit/trace/{trace}")
    if row:
        assert result["copied"] == [trace, json.dumps(answer, indent=2, ensure_ascii=False)]
    else:
        assert len(result["asked"]) == 3  # One of them is the retry.
