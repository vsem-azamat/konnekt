"""The public site's own Caddy (docker/site/Caddyfile), beside what docker/check-routes.py --site checks.

Its log leaves out what the web UI's leaves out: browsers still send cookies
of the old app origin to konnekt.cz, and a request's line could name a person.
What it adds, for counting visits, it appends field by field: the visitor's
address, referrer and browser, and the path of the site's own pages only.
Its hashed files are cached for good and its pages never, as the app's are.
"""

from __future__ import annotations

import re
from pathlib import Path

DOCKER = Path(__file__).resolve().parents[2] / "docker"
WEBUI = (DOCKER / "Caddyfile").read_text()
SITE = (DOCKER / "site" / "Caddyfile").read_text()


def _block(text: str, opening: str) -> str:
    """The block that starts at `opening`, braces matched."""
    start = text.index(opening)
    depth = 0
    for index in range(start, len(text)):
        if text[index] == "{":
            depth += 1
        elif text[index] == "}":
            depth -= 1
            if depth == 0:
                return text[start : index + 1]
    raise AssertionError(f"{opening!r} is not closed")


def test_the_site_logs_what_the_webui_logs_and_nothing_more() -> None:
    assert _block(SITE, "(without_the_request) {") == _block(WEBUI, "(without_the_request) {")
    # Caddy's own log, in the global block, filters the same fields.
    assert _block(SITE, "\tlog {") == _block(WEBUI, "\tlog {")
    assert "import access_log" in SITE
    # Its access log filters through the snippet above; its skipped paths differ from the web UI's.
    assert "import without_the_request" in _block(SITE, "(access_log) {")


def test_only_hashed_files_that_exist_are_cached_for_good() -> None:
    hashed = re.search(r"@hashed \{\s*path /_astro/\*\s*file\s*\}", SITE)
    assert hashed, "the immutable rule must match existing hashed files only"
    assert re.findall(r"header (@\w+) Cache-Control \"public, max-age=31536000, immutable\"", SITE) == ["@hashed"]
    assert re.search(r"@page not path /_astro/\*\s*header @page Cache-Control \"no-cache\"", SITE)


def test_a_permanent_redirect_is_kept_a_while_not_for_good() -> None:
    # A browser keeps a 301 with no Cache-Control indefinitely. konnekt.cz/
    # once redirected to the app this way, and when the app began sending
    # browsers back to konnekt.cz, those that kept it went round between the two.
    # A 308 is kept the same way.
    permanent = r"(?:permanent|301|308)\n"
    for name, caddyfile, count in (("site", SITE, 3), ("webui", WEBUI, 4)):
        # A placeholder (`{http.request.orig_uri.path}`) is not a block.
        body = r"(?:[^{}]|\{[\w.$:-]+\})*"
        handles = re.findall(rf"handle[^{{\n]*\{{{body}\bredir [^\n]* {permanent}{body}\}}", caddyfile)
        assert len(handles) == len(re.findall(rf"\bredir [^\n]* {permanent}", caddyfile)) == count, name
        for handle in handles:
            assert 'header Cache-Control "public, max-age=3600"' in handle, (name, handle)


# Every field the site's log adds, with the block that adds it. Anything else
# fails until it is added here on purpose: a uri, a query, a header or an app
# path in a line is exactly what the filter above keeps out.
SITE_PAGES = ("handle /api/v1/open {", "handle @bare {", "handle @catalog {", "handle @guides {", "handle @site {")
LOGGED = {
    ("(access_log) {", "request_id", "{http.request.uuid}"),
    # The visitor as Cloudflare saw them; only Cloudflare reaches the edge for this host.
    ("(access_log) {", "client_ip", "{http.request.header.CF-Connecting-IP}"),
    # Its origin only: a page's address can carry a query.
    ("(access_log) {", "referer", "{referer_origin}"),
    ("(access_log) {", "user_agent", "{http.request.header.User-Agent}"),
    ("handle /api/v1/open {", "handler", "catalog"),
    ("handle @catalog {", "handler", "render"),
    # Which button sent somebody to the bot, as our own words (the maps below).
    ("handle /api/v1/open {", "start", "{open_start}"),
    ("handle /api/v1/open {", "from", "{open_from}"),
    # The path, never the query; the site's own pages only, never the app's.
    *((opening, "path", "{http.request.orig_uri.path}") for opening in SITE_PAGES),
}


def _owner(position: int) -> str:
    """The innermost block of ours that holds `position`."""
    owners = [o for o in (*SITE_PAGES, "(access_log) {", "\thandle {") if o in SITE]
    inside = [o for o in owners if SITE.index(o) <= position < SITE.index(o) + len(_block(SITE, o))]
    return max(inside, key=SITE.index) if inside else "elsewhere"


def test_the_site_logs_these_fields_and_no_other() -> None:
    found = {(_owner(m.start()), m.group(1), m.group(2)) for m in re.finditer(r"log_append (\S+) (.+)", SITE)}
    assert found == LOGGED


# The maps that cut a field to what may be kept, word for word: a wider pattern,
# another source, or a row above `helper` that keeps the id would log it again.
MAPS = (
    """	map {http.request.header.Referer} {referer_origin} {
		~^(https?://)(?:[^/?#@]*@)?([^/?#]+) "${1}${2}"
		default ""
	}""",
    """		map {query.start} {open_start} {
			~^((?:site_)?uni-[a-z0-9][a-z0-9_-]{0,31})$ "${1}"
			~^helper-[0-9]+$ "helper"
			default ""
		}""",
    """		map {query.from} {open_from} {
			~^(site_[a-z0-9][a-z0-9_-]{0,58})$ "${1}"
			default ""
		}""",
)


def test_the_referrer_and_the_buttons_are_cut_to_what_may_be_kept() -> None:
    for map_block in MAPS:
        assert map_block in SITE
    assert SITE.count("\tmap ") == len(MAPS)
