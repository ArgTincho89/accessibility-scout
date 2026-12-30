"""Local-only tests for list mode (--only / --urls-file).

Every browser-driven test in this file runs against a `ThreadingHTTPServer`
bound to `127.0.0.1` on an ephemeral port. No test contacts a public site.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import socket
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page

from accessibility_scout.cli import build_parser, main, read_urls_file
from accessibility_scout.url_list import (
    INVALID_URL_REASON,
    MAX_BROWSER_RECOVERIES,
    MAX_DOCUMENT_BYTES,
    STOP_BROWSER_RECOVERY_BUDGET,
    _playwright_driver,
    audit_urls,
    build_element_index,
    normalize_requests,
    requested_identities,
)
from accessibility_scout.inventory import CANONICAL_INVENTORY_KEYS, INVENTORY_KEYS, empty_inventory
from accessibility_scout.urls import normalize_redirect_url, normalize_url

# One byte larger than the document bound, so the smallest honest oversize case
# is exercised without shipping megabytes of fixture data.
OVERSIZED_DOCUMENT_BYTES = MAX_DOCUMENT_BYTES + 1
# Large enough that "a page full of links" is a real claim rather than a token one.
LINK_HUB_SIZE = 500
TRANSPARENT_PIXEL = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06"
    b"\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\rIDATx\xda\x63\xfc\xff\x9f\x05\x00"
    b"\x01\xff\x89\x99=\x1d\x00\x00\x00\x00IEND\xaeB`\x82"
)
# A document that exercises every one of the 66 inventory categories.
RICH_PAGE = b"""<!doctype html><html lang='en'><body>
  <header></header><nav><a href='/child#part'>Child</a></nav><main>
  <a href='/child/'>Duplicate child</a><a href='/missing'>Missing</a>
  <a href='https://example.invalid/offsite'>Off origin</a>
  <img src='/image.png'><picture></picture><svg><circle></circle></svg><canvas></canvas>
  <h1>Home</h1><h2>Section</h2><p>Text</p><section></section><article></article><aside></aside>
  <form><fieldset><legend>Details</legend><label>Name<input></label>
    <textarea></textarea><select><option>One</option></select><button>Save</button></fieldset></form>
  <table><caption>Data</caption><tr><th>Value</th></tr></table>
  <ol><li>Item</li></ol><ul><li>Other</li></ul><dl><dt>Term</dt><dd>Definition</dd></dl>
  <video><track kind='captions'></video><audio></audio>
  <iframe srcdoc='<main>Frame</main>'></iframe><object></object><embed>
  <details><summary>More</summary></details>
  <dialog></dialog><progress></progress><meter></meter><time></time>
  <abbr title='Example'>Ex</abbr><mark>Marked</mark>
  <div aria-label='Named' role='region' tabindex='0'></div><div role='search'></div>
  <div contenteditable='true'></div><x-widget></x-widget>
  <div id='shadow-host'></div>
  <script>document.querySelector('#shadow-host').attachShadow({mode:'open'});</script>
  </main><footer></footer></body></html>"""


class FixtureHandler(BaseHTTPRequestHandler):
    """Serves every page the auditor tests need, and counts what was requested.

    The counters are the point. Several of the guarantees this tool makes are
    about URLs that were *not* visited, and the only honest way to prove a
    negative is to have the server count its own hits.
    """

    external_origin = ""
    counters_lock = threading.Lock()

    metadata_requests = 0
    linked_page_requests = 0
    meta_refresh_target_requests = 0
    post_target_requests = 0
    retry_target_requests = 0
    media_asset_requests = 0
    image_asset_requests = 0
    style_asset_requests = 0
    script_asset_requests = 0

    @classmethod
    def _bump(cls, name: str) -> None:
        with cls.counters_lock:
            setattr(cls, name, getattr(cls, name) + 1)

    @classmethod
    def _read(cls, name: str) -> int:
        with cls.counters_lock:
            return getattr(cls, name)

    @classmethod
    def _reset(cls, name: str) -> None:
        with cls.counters_lock:
            setattr(cls, name, 0)

    def _send_static(self, body: bytes, content_type: str) -> None:
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, body: str, status: int = 200) -> None:
        payload = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _redirect(self, location: str, status: int = 302) -> None:
        self.send_response(status)
        self.send_header("Location", location)
        self.end_headers()

    def do_GET(self):
        # Trailing slashes are collapsed so a fixture answers both `/page/1` and
        # `/page/1/`; the auditor must request exactly the URL it was handed.
        path = self.path.split("?")[0].rstrip("/") or "/"

        # --- Resources that must never be touched ----------------------------
        if path in {"/robots.txt", "/sitemap.xml", "/sitemap-index.xml"}:
            self._bump("metadata_requests")
            self._send_static(b"<urlset/>", "application/xml")
            return

        # --- Pages that must never be reached by following a link ------------
        if path.startswith("/linked/"):
            self._bump("linked_page_requests")
            self._send_html(f"<html><body><main><h1>{path}</h1></main></body></html>")
            return

        if path == "/meta-refresh-target":
            self._bump("meta_refresh_target_requests")
            self._send_html("<html><body><main><h1>Meta refresh target</h1></main></body></html>")
            return

        # --- Simple numbered pages -------------------------------------------
        if path.startswith("/page/") or path.startswith("/child"):
            self._send_html(f"<html><body><main><h1>{path}</h1></main></body></html>")
            return

        if path == "/link-hub":
            links = "".join(
                f"<a href='/linked/{index}'>Link {index}</a>"
                for index in range(LINK_HUB_SIZE)
            )
            self._send_html(
                f"<!doctype html><html lang='en'><body><main><h1>Link hub</h1>"
                f"{links}</main></body></html>"
            )
            return

        if path in {"/", "/rich"}:
            self._send_static(RICH_PAGE, "text/html; charset=utf-8")
            return

        if path == "/missing":
            self._send_html(
                "<!doctype html><html lang='en'><body><main>"
                "<h1>Not found</h1><img src='/missing.png' alt='Missing'>"
                "<a href='/child'>Related page</a></main></body></html>",
                status=404,
            )
            return

        # --- Redirects -------------------------------------------------------
        if path == "/redirect-loop-a":
            self._redirect("/redirect-loop-b", status=301)
            return
        if path == "/redirect-loop-b":
            self._redirect("/redirect-loop-a", status=301)
            return
        if path == "/redirect-cross-origin":
            self._redirect(f"{self.server.external_origin}/external-target")
            return
        if path == "/external-target":
            self._send_html(
                "<html><body><main><h1>External target</h1></main></body></html>"
            )
            return
        if path == "/alias":
            self._redirect("/alias-target")
            return
        if path == "/alias-target":
            self._send_html(
                "<html><body><main><h1>Alias target</h1></main></body></html>"
            )
            return
        if path.startswith("/redirect-hop/"):
            hop = int(path.rsplit("/", 1)[1])
            self._redirect(f"/redirect-hop/{hop + 1}")
            return
        if path == "/redirect-no-location":
            self.send_response(302)
            self.end_headers()
            return
        if path == "/redirect-bad-scheme":
            self._redirect("ftp://example.invalid/file")
            return

        # --- Documents the auditor must refuse -------------------------------
        if path == "/oversized-document":
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(OVERSIZED_DOCUMENT_BYTES))
            self.end_headers()
            chunk = b"x" * 65_536
            remaining = OVERSIZED_DOCUMENT_BYTES
            try:
                while remaining > 0:
                    block = chunk[: min(remaining, len(chunk))]
                    self.wfile.write(block)
                    remaining -= len(block)
            except OSError:
                return
            return

        # --- Documents that try to move the browser somewhere else -----------
        if path == "/meta-refresh":
            self._send_html(
                "<html><head><meta http-equiv='refresh' content='0; "
                "url=/meta-refresh-target'></head>"
                "<body><main><h1>Redirecting page</h1></main></body></html>"
            )
            return

        # --- Transport behaviour --------------------------------------------
        if path == "/retry-once":
            with type(self).counters_lock:
                type(self).retry_target_requests += 1
                should_drop = type(self).retry_target_requests == 1
            if should_drop:
                self.close_connection = True
                try:
                    self.connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                self.connection.close()
                return
            self._send_html(
                "<html><body><main><h1>Recovered page</h1></main></body></html>"
            )
            return

        # --- Subresources ----------------------------------------------------
        if path == "/media-page":
            self._send_html(
                "<!doctype html><html><body><main><h1>Media page</h1>"
                "<video autoplay muted playsinline preload='auto' src='/media/sample.mp4'></video>"
                "<audio autoplay preload='auto' src='/media/sample.wav'></audio>"
                "<img src='/media/pixel.png' alt='Pixel'>"
                "<link rel='stylesheet' href='/media/site.css'>"
                "<script src='/media/app.js'></script>"
                "</main></body></html>"
            )
            return
        if path in {"/media/sample.mp4", "/media/sample.wav"}:
            self._bump("media_asset_requests")
            self._send_static(b"media-bytes", "application/octet-stream")
            return
        if path == "/media/pixel.png":
            self._bump("image_asset_requests")
            self._send_static(TRANSPARENT_PIXEL, "image/png")
            return
        if path == "/media/site.css":
            self._bump("style_asset_requests")
            self._send_static(b"main{color:#000}", "text/css")
            return
        if path == "/media/app.js":
            self._bump("script_asset_requests")
            self._send_static(b"window.mediaPageLoaded=true;", "text/javascript")
            return

        if path == "/no-submit":
            self._send_html(
                "<html><body><main><form method='post' action='/post-target'>"
                "<button>Submit</button></form></main></body></html>"
            )
            return

        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self):
        if self.path == "/post-target":
            self._bump("post_target_requests")
        self.send_response(204)
        self.end_headers()

    def log_message(self, _format, *_args):
        pass


@contextlib.contextmanager
def context_death_on_navigations(navigation_numbers, *, state=None):
    """Close the audit context before the given navigation attempts (1-based).

    The real `Page.goto` still runs, so the auditor meets the closed target
    Playwright itself reports -- no fabricated exception and no stubbed code on
    the path under test.
    """
    kill_at = frozenset(navigation_numbers)
    original_goto = Page.goto
    observations = {"navigations": 0, "closed": 0} if state is None else state

    def wrapped_goto(page, *args, **kwargs):
        observations["navigations"] += 1
        if observations["navigations"] in kill_at:
            observations["closed"] += 1
            page.context.close()
        return original_goto(page, *args, **kwargs)

    with patch.object(Page, "goto", wrapped_goto):
        yield observations


class FixtureServer:
    """A pair of local servers: the one under audit and a second, foreign origin."""

    def __init__(self):
        self.external = ThreadingHTTPServer(("127.0.0.1", 0), FixtureHandler)
        self.external_origin = f"http://127.0.0.1:{self.external.server_port}"
        self.external.external_origin = self.external_origin
        self.external_thread = threading.Thread(
            target=self.external.serve_forever, daemon=True
        )
        self.external_thread.start()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), FixtureHandler)
        self.server.external_origin = self.external_origin
        self.server_thread = threading.Thread(
            target=self.server.serve_forever, daemon=True
        )
        self.server_thread.start()
        self.origin = f"http://127.0.0.1:{self.server.server_port}"

    def url(self, path: str = "/") -> str:
        return f"{self.origin}{path}"

    def close(self) -> None:
        self.server.shutdown()
        self.external.shutdown()
        self.server_thread.join()
        self.external_thread.join()


class UrlNormalizationTests(unittest.TestCase):
    """Normalization is pure, so none of this needs a browser."""

    def test_normalize_http_urls_and_preserve_query(self):
        self.assertEqual(
            normalize_url("HTTP://Example.COM:80/a#fragment"), "http://example.com/a"
        )
        self.assertEqual(
            normalize_url("/route?q=one%20two#part", "https://example.com/base"),
            "https://example.com/route?q=one%20two",
        )
        self.assertIsNone(normalize_url("mailto:test@example.com"))

    def test_redirect_url_normalization_preserves_slash_distinctions(self):
        self.assertEqual(
            normalize_redirect_url("HTTP://Example.COM:80/path/?q=one#fragment"),
            "http://example.com/path/?q=one",
        )
        self.assertNotEqual(
            normalize_redirect_url("http://example.com/path"),
            normalize_redirect_url("http://example.com/path/"),
        )

    def test_request_list_collapses_duplicates_preserving_first_seen_order(self):
        entries = normalize_requests(
            [
                "https://example.com/three",
                "https://example.com/one",
                "https://example.com/three",
                "https://example.com/one/",
                "https://example.com/two",
            ]
        )

        self.assertEqual(requested_identities(entries), [
            "https://example.com/three",
            "https://example.com/one",
            "https://example.com/two",
        ])

    def test_request_form_keeps_the_slash_the_caller_typed(self):
        entries = normalize_requests(["HTTP://Example.com:80/dir/"])

        self.assertEqual(entries[0].identity, "http://example.com/dir")
        self.assertEqual(entries[0].request_url, "http://example.com/dir/")

    def test_unsupported_schemes_are_rejected_in_place_and_keep_the_rest(self):
        entries = normalize_requests([
            "https://example.com/ok",
            "mailto:someone@example.test",
            "ftp://example.com/file",
            "not-a-url",
            "https://example.com/ok",
            "https://example.com/also-ok",
        ])

        self.assertEqual(
            [entry.identity for entry in entries],
            [
                "https://example.com/ok",
                None,
                None,
                None,
                "https://example.com/also-ok",
            ],
        )
        self.assertEqual(requested_identities(entries), [
            "https://example.com/ok",
            "https://example.com/also-ok",
        ])
        self.assertEqual(entries[1].display_url, "mailto:someone@example.test")

    def test_repeated_rejected_entries_are_collapsed(self):
        entries = normalize_requests(["nope", "also-nope", "nope"])

        self.assertEqual([entry.display_url for entry in entries], ["nope", "also-nope"])

    def test_blank_entries_are_ignored(self):
        entries = normalize_requests(["", "   ", "https://example.com/ok", "\n"])

        self.assertEqual(requested_identities(entries), ["https://example.com/ok"])

    def test_inventory_keys_are_central_and_boolean_only(self):
        inventory = empty_inventory()
        self.assertEqual(tuple(inventory), INVENTORY_KEYS)
        self.assertTrue(set(CANONICAL_INVENTORY_KEYS).issubset(inventory))
        self.assertTrue(all(value is False for value in inventory.values()))


class CliArgumentTests(unittest.TestCase):
    def test_output_defaults_to_inventory_json(self):
        args = build_parser().parse_args(["http://example.test/"])

        self.assertEqual(args.output, "inventory.json")

    def test_timeout_defaults_to_thirty_seconds(self):
        args = build_parser().parse_args(["http://example.test/"])

        self.assertEqual(args.timeout, 30_000)

    def test_positional_urls_are_collected_in_order(self):
        args = build_parser().parse_args([
            "http://example.test/one",
            "http://example.test/two",
        ])

        self.assertEqual(args.urls, ["http://example.test/one", "http://example.test/two"])

    def test_discovery_flags_are_rejected_in_list_mode(self):
        # A page cap and a depth cap are crawl concepts. Accepting them here
        # would promise a discovery behaviour list mode does not have.
        for flag in ("--depth", "--max-depth", "--max-pages"):
            with self.subTest(flag=flag):
                with patch("accessibility_scout.cli.audit_urls") as audit:
                    with self.assertRaises(SystemExit):
                        with contextlib.redirect_stderr(io.StringIO()):
                            main(["--only", "http://example.test/", flag, "1"])
                audit.assert_not_called()

    def test_crawl_mode_rejects_more_than_one_url(self):
        with patch("accessibility_scout.cli.crawl_site") as crawl:
            with self.assertRaises(SystemExit):
                with contextlib.redirect_stderr(io.StringIO()):
                    main(["http://example.test/one", "http://example.test/two"])
        crawl.assert_not_called()

    def test_timeout_rejects_zero(self):
        with self.assertRaises(SystemExit):
            with contextlib.redirect_stderr(io.StringIO()):
                build_parser().parse_args(["http://example.test/", "--timeout", "0"])

    def test_timeout_rejects_negative_values(self):
        with self.assertRaises(SystemExit):
            with contextlib.redirect_stderr(io.StringIO()):
                build_parser().parse_args(["http://example.test/", "--timeout", "-1"])

    def test_timeout_rejects_non_integers(self):
        with self.assertRaises(SystemExit):
            with contextlib.redirect_stderr(io.StringIO()):
                build_parser().parse_args(["http://example.test/", "--timeout", "fast"])

    def test_no_urls_at_all_is_a_usage_error(self):
        with self.assertRaises(SystemExit):
            with contextlib.redirect_stderr(io.StringIO()):
                main([])

    def test_main_writes_json_and_succeeds(self):
        result = {
            "startUrl": "https://example.test/one",
            "requestedUrls": ["https://example.test/one"],
            "pages": [{"url": "https://example.test/one", "elements": {}}],
            "stats": {"discovered": 1, "processed": 1, "failed": 0},
            "elementUrls": {},
        }

        with tempfile.TemporaryDirectory() as directory:
            output_path = Path(directory) / "audit.json"
            with patch("accessibility_scout.cli.audit_urls", return_value=result) as audit:
                exit_code = main([
                    "--only", "https://example.test/one", "--output", str(output_path)
                ])

            written_result = json.loads(output_path.read_text(encoding="utf-8"))

        self.assertEqual(exit_code, 0)
        self.assertEqual(written_result, result)
        audit.assert_called_once_with(["https://example.test/one"], timeout_ms=30_000)

    def test_unexpected_audit_failure_still_writes_a_minimal_safe_report(self):
        canary = "COOKIE_CANARY_DO_NOT_LEAK"
        failure = PlaywrightError(
            "Target page, context or browser has been closed. "
            f"Call log: Cookie: {canary}; Authorization: BEARER_CANARY_DO_NOT_LEAK"
        )

        with tempfile.TemporaryDirectory() as directory:
            output_path = Path(directory) / "audit.json"
            stderr = io.StringIO()
            with patch("accessibility_scout.cli.audit_urls", side_effect=failure):
                with contextlib.redirect_stderr(stderr):
                    exit_code = main([
                        "--only",
                        "https://example.test/one",
                        "https://example.test/two",
                        "--output",
                        str(output_path),
                    ])

            self.assertTrue(output_path.exists())
            written_result = json.loads(output_path.read_text(encoding="utf-8"))

        self.assertEqual(exit_code, 1)
        self.assertEqual(written_result["elementUrls"], {})
        self.assertEqual(written_result["pages"], [])
        self.assertEqual(written_result["startUrl"], "https://example.test/one")
        self.assertEqual(written_result["requestedUrls"], [
            "https://example.test/one",
            "https://example.test/two",
        ])
        self.assertEqual(written_result["stats"]["stopReason"], "audit-failed")
        self.assertFalse(written_result["stats"]["complete"])
        self.assertEqual(
            written_result["stats"]["maxBrowserRecoveries"], MAX_BROWSER_RECOVERIES
        )
        observable = json.dumps(written_result) + stderr.getvalue()
        self.assertNotIn(canary, observable)
        self.assertNotIn("BEARER_CANARY_DO_NOT_LEAK", observable)
        self.assertNotIn("Call log", observable)

    def test_unreadable_url_list_writes_a_failure_report_and_returns_one(self):
        with tempfile.TemporaryDirectory() as directory:
            output_path = Path(directory) / "audit.json"
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                exit_code = main([
                    "https://example.test/one",
                    "--urls-file",
                    str(Path(directory) / "absent.txt"),
                    "--output",
                    str(output_path),
                ])

            written_result = json.loads(output_path.read_text(encoding="utf-8"))

        self.assertEqual(exit_code, 1)
        self.assertEqual(written_result["elementUrls"], {})
        self.assertEqual(written_result["requestedUrls"], ["https://example.test/one"])
        self.assertIn("Could not read the URL list", stderr.getvalue())


class UrlsFileTests(unittest.TestCase):
    def _write(self, directory, name, content):
        path = Path(directory) / name
        path.write_text(content, encoding="utf-8")
        return path

    def test_txt_list_skips_blank_lines_and_hash_comments(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._write(
                directory,
                "urls.txt",
                "# leading comment\n"
                "\n"
                "https://example.test/one\n"
                "   \n"
                "  https://example.test/two  \n"
                "#trailing comment\n",
            )

            urls = read_urls_file(path)

        self.assertEqual(urls, ["https://example.test/one", "https://example.test/two"])

    def test_txt_list_tolerates_a_byte_order_mark(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._write(
                directory, "urls.txt", "\ufeffhttps://example.test/one\n"
            )

            urls = read_urls_file(path)

        self.assertEqual(urls, ["https://example.test/one"])

    def test_json_list_accepts_a_bare_array(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._write(
                directory,
                "urls.json",
                json.dumps(["https://example.test/one", "https://example.test/two"]),
            )

            urls = read_urls_file(path)

        self.assertEqual(urls, ["https://example.test/one", "https://example.test/two"])

    def test_json_list_accepts_a_urls_object(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._write(
                directory,
                "urls.json",
                json.dumps({"urls": ["https://example.test/one"], "note": "ignored"}),
            )

            urls = read_urls_file(path)

        self.assertEqual(urls, ["https://example.test/one"])

    def test_json_list_accepts_a_requested_urls_object(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._write(
                directory,
                "urls.json",
                json.dumps({"requestedUrls": ["https://example.test/one"]}),
            )

            urls = read_urls_file(path)

        self.assertEqual(urls, ["https://example.test/one"])

    def test_json_list_rejects_non_string_entries(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._write(
                directory, "urls.json", json.dumps(["https://example.test/one", 42])
            )

            with self.assertRaises(ValueError):
                read_urls_file(path)

    def test_json_list_rejects_a_document_without_a_url_array(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._write(directory, "urls.json", json.dumps({"pages": []}))

            with self.assertRaises(ValueError):
                read_urls_file(path)

    def test_malformed_json_is_reported_not_skipped(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._write(directory, "urls.json", "[not json")

            with self.assertRaises(ValueError):
                read_urls_file(path)

    def test_unknown_extension_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._write(directory, "urls.csv", "https://example.test/one\n")

            with self.assertRaises(ValueError):
                read_urls_file(path)


class PlaywrightEnvironmentTests(unittest.TestCase):
    def test_system_ca_is_set_before_startup_and_restored_after_close(self):
        observations = []

        class PlaywrightContext:
            def __enter__(self):
                observations.append(("start", os.environ.get("NODE_USE_SYSTEM_CA")))
                return self

            def __exit__(self, *_args):
                observations.append(("close", os.environ.get("NODE_USE_SYSTEM_CA")))

        with patch.dict(os.environ):
            os.environ.pop("NODE_USE_SYSTEM_CA", None)
            with patch("accessibility_scout.url_list.sync_playwright", return_value=PlaywrightContext()):
                with _playwright_driver():
                    self.assertEqual(os.environ.get("NODE_USE_SYSTEM_CA"), "1")

            self.assertNotIn("NODE_USE_SYSTEM_CA", os.environ)

        self.assertEqual(observations, [("start", "1"), ("close", "1")])

    def test_system_ca_preserves_explicit_setting(self):
        observations = []

        class PlaywrightContext:
            def __enter__(self):
                observations.append(("start", os.environ.get("NODE_USE_SYSTEM_CA")))
                return self

            def __exit__(self, *_args):
                observations.append(("close", os.environ.get("NODE_USE_SYSTEM_CA")))

        with patch.dict(os.environ, {"NODE_USE_SYSTEM_CA": "0"}):
            with patch("accessibility_scout.url_list.sync_playwright", return_value=PlaywrightContext()):
                with _playwright_driver():
                    self.assertEqual(os.environ.get("NODE_USE_SYSTEM_CA"), "0")

            self.assertEqual(os.environ.get("NODE_USE_SYSTEM_CA"), "0")

        self.assertEqual(observations, [("start", "0"), ("close", "0")])


class ElementIndexTests(unittest.TestCase):
    """`elementUrls` is the reverse lookup: element key -> URLs where it was true."""

    def test_only_elements_true_somewhere_are_indexed(self):
        pages = [
            {"url": "https://a.test/1", "elements": {"images": True, "canvas": False}},
            {"url": "https://a.test/2", "elements": {"images": False, "canvas": True}},
        ]

        index = build_element_index(pages)

        self.assertEqual(
            index, {"canvas": ["https://a.test/2"], "images": ["https://a.test/1"]}
        )

    def test_element_present_on_many_pages_lists_every_url_once(self):
        pages = [
            {"url": f"https://a.test/{n}", "elements": {"images": True}}
            for n in (3, 1, 2)
        ]

        self.assertEqual(
            build_element_index(pages),
            {"images": ["https://a.test/1", "https://a.test/2", "https://a.test/3"]},
        )

    def test_agent_check_pages_are_never_listed(self):
        pages = [
            {"url": "https://a.test/ok", "elements": {"images": True}},
            {
                "url": "https://a.test/broken",
                "statusCode": 404,
                "action": "agent-check",
                "error": "HTTP 404",
            },
        ]

        index = build_element_index(pages)

        self.assertEqual(index, {"images": ["https://a.test/ok"]})
        self.assertNotIn("https://a.test/broken", index["images"])

    def test_empty_audit_yields_an_empty_index(self):
        self.assertEqual(build_element_index([]), {})
        self.assertEqual(
            build_element_index([
                {"url": "https://a.test/x", "action": "agent-check", "error": "HTTP 500"}
            ]),
            {},
        )

    def test_output_is_sorted_and_deterministic_regardless_of_input_order(self):
        forward = [
            {"url": "https://a.test/1", "elements": {"video": True, "aria": True}},
            {"url": "https://a.test/2", "elements": {"aria": True}},
        ]
        backward = list(reversed(forward))

        self.assertEqual(build_element_index(forward), build_element_index(backward))
        self.assertEqual(list(build_element_index(forward)), ["aria", "video"])

    def test_falsy_values_other_than_false_are_not_indexed(self):
        # A missing or null value is not evidence of presence, so it must not
        # create a key. Only a real True does.
        pages = [
            {"url": "https://a.test/1", "elements": {"images": None, "video": "", "canvas": True}}
        ]

        self.assertEqual(
            build_element_index(pages), {"canvas": ["https://a.test/1"]}
        )


class AuditorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture = FixtureServer()
        FixtureHandler.external_origin = cls.fixture.external_origin
        cls.origin = cls.fixture.origin

    @classmethod
    def tearDownClass(cls):
        cls.fixture.close()

    def setUp(self):
        for counter in (
            "metadata_requests",
            "linked_page_requests",
            "meta_refresh_target_requests",
            "post_target_requests",
            "media_asset_requests",
            "image_asset_requests",
            "style_asset_requests",
            "script_asset_requests",
        ):
            FixtureHandler._reset(counter)

    def _url(self, path: str = "/") -> str:
        return f"{self.origin}{path}"

    def test_single_url_audits_exactly_that_page(self):
        result = audit_urls([self._url("/rich")], timeout_ms=15_000)

        self.assertEqual(list(result), [
            "startUrl", "requestedUrls", "pages", "stats", "elementUrls"
        ])
        self.assertEqual(result["startUrl"], self._url("/rich"))
        self.assertEqual(result["requestedUrls"], [self._url("/rich")])
        self.assertEqual(len(result["pages"]), 1)
        self.assertEqual(result["pages"][0]["url"], self._url("/rich"))
        self.assertEqual(set(result["pages"][0]), {"url", "elements"})
        self.assertEqual(tuple(result["pages"][0]["elements"]), INVENTORY_KEYS)
        self.assertEqual(result["stats"]["discovered"], 1)
        self.assertEqual(result["stats"]["processed"], 1)
        self.assertEqual(result["stats"]["failed"], 0)
        self.assertTrue(result["stats"]["complete"])
        self.assertFalse(result["stats"]["truncated"])

    def test_ten_urls_produce_ten_records_in_request_order(self):
        urls = [self._url(f"/page/{index}") for index in range(10)]

        result = audit_urls(urls, timeout_ms=30_000)

        self.assertEqual([page["url"] for page in result["pages"]], urls)
        self.assertEqual(len(result["pages"]), 10)
        self.assertEqual(result["requestedUrls"], urls)
        self.assertEqual(result["stats"]["processed"], 10)
        self.assertEqual(result["stats"]["failed"], 0)
        self.assertTrue(result["stats"]["complete"])

    def test_links_on_an_audited_page_are_never_visited(self):
        # The core promise of this tool, checked from the server side: a page
        # carrying LINK_HUB_SIZE links must produce exactly one page record and
        # zero requests to any of them.
        link_hub_url = self._url("/link-hub")

        result = audit_urls([link_hub_url], timeout_ms=15_000)

        self.assertEqual(len(result["pages"]), 1)
        self.assertEqual(result["pages"][0]["url"], link_hub_url)
        self.assertEqual(result["pages"][0]["elements"]["links"], True)
        self.assertEqual(result["pages"][0]["elements"]["internalLinks"], True)
        self.assertEqual(FixtureHandler._read("linked_page_requests"), 0)
        self.assertEqual(result["stats"]["discovered"], 1)
        self.assertEqual(result["stats"]["processed"], 1)

    def test_robots_and_sitemaps_are_never_requested(self):
        result = audit_urls(
            [self._url("/rich"), self._url("/link-hub")], timeout_ms=15_000
        )

        self.assertEqual(len(result["pages"]), 2)
        self.assertEqual(FixtureHandler._read("metadata_requests"), 0)
        self.assertEqual(FixtureHandler._read("linked_page_requests"), 0)
        self.assertEqual(result["stats"]["issues"], [])

    def test_duplicate_inputs_are_collapsed_preserving_first_seen_order(self):
        result = audit_urls(
            [
                self._url("/page/3"),
                self._url("/page/1"),
                self._url("/page/3"),
                self._url("/page/1/"),
                self._url("/page/0"),
            ],
            timeout_ms=30_000,
        )

        self.assertEqual(
            [page["url"] for page in result["pages"]],
            [self._url("/page/3"), self._url("/page/1"), self._url("/page/0")],
        )
        self.assertEqual(result["requestedUrls"], [
            self._url("/page/3"), self._url("/page/1"), self._url("/page/0")
        ])
        self.assertEqual(result["stats"]["discovered"], 3)
        self.assertEqual(result["stats"]["processed"], 3)

    def test_invalid_url_becomes_agent_check_and_the_batch_continues(self):
        result = audit_urls(
            [
                self._url("/rich"),
                "not-a-url",
                self._url("/page/1"),
                "mailto:someone@example.test",
                self._url("/page/2"),
            ],
            timeout_ms=30_000,
        )

        pages = result["pages"]
        self.assertEqual(len(pages), 5)
        self.assertNotIn("elements", pages[1])
        self.assertEqual(pages[1], {
            "url": "not-a-url",
            "action": "agent-check",
            "error": INVALID_URL_REASON,
        })
        self.assertEqual(pages[3], {
            "url": "mailto:someone@example.test",
            "action": "agent-check",
            "error": INVALID_URL_REASON,
        })
        # The two good pages around the bad entries were still audited.
        self.assertIn("elements", pages[0])
        self.assertIn("elements", pages[2])
        self.assertIn("elements", pages[4])
        self.assertEqual([page["url"] for page in pages if "elements" in page], [
            self._url("/rich"), self._url("/page/1"), self._url("/page/2")
        ])
        self.assertEqual(result["stats"]["discovered"], 3)
        self.assertEqual(result["stats"]["processed"], 5)
        self.assertEqual(result["stats"]["failed"], 2)
        self.assertFalse(result["stats"]["complete"])

    def test_not_found_page_is_agent_check_without_elements(self):
        missing_url = self._url("/missing")

        result = audit_urls([missing_url], timeout_ms=15_000)

        self.assertEqual(result["pages"], [{
            "url": missing_url,
            "statusCode": 404,
            "action": "agent-check",
            "error": "HTTP 404",
        }])
        self.assertEqual(result["stats"]["failed"], 1)
        self.assertEqual(result["stats"]["processed"], 1)
        self.assertFalse(result["stats"]["complete"])
        self.assertFalse(result["stats"]["truncated"])
        self.assertEqual(result["elementUrls"], {})

    def test_redirect_across_origins_is_followed_and_final_url_is_recorded(self):
        redirect_url = self._url("/redirect-cross-origin")
        final_url = f"{self.fixture.external_origin}/external-target"

        result = audit_urls([redirect_url], timeout_ms=15_000)

        page = result["pages"][0]
        self.assertEqual(page["url"], final_url)
        self.assertNotIn("statusCode", page)
        self.assertNotIn("action", page)
        self.assertTrue(page["elements"]["headings"])
        # The requested URL is what was asked for, the resolved one is what the
        # page record is keyed by.
        self.assertEqual(result["requestedUrls"], [redirect_url])
        self.assertEqual(result["startUrl"], redirect_url)
        self.assertEqual(result["stats"]["failed"], 0)

    def test_redirect_loop_is_blocked_with_the_fixed_reason(self):
        loop_url = self._url("/redirect-loop-a")

        result = audit_urls([loop_url], timeout_ms=15_000)

        self.assertEqual(result["pages"][0], {
            "url": loop_url,
            "statusCode": 301,
            "action": "agent-check",
            "error": "Redirect loop was blocked.",
        })
        self.assertEqual(result["stats"]["failed"], 1)
        self.assertFalse(result["stats"]["complete"])

    def test_redirect_hop_limit_is_reported(self):
        result = audit_urls([self._url("/redirect-hop/0")], timeout_ms=15_000)

        self.assertEqual(
            result["pages"][0]["error"], "Redirect hop limit was reached."
        )

    def test_redirect_without_a_location_is_reported(self):
        result = audit_urls([self._url("/redirect-no-location")], timeout_ms=15_000)

        self.assertEqual(
            result["pages"][0]["error"],
            "Redirect response was missing a Location header.",
        )

    def test_redirect_to_a_non_http_location_is_reported(self):
        result = audit_urls([self._url("/redirect-bad-scheme")], timeout_ms=15_000)

        self.assertEqual(
            result["pages"][0]["error"],
            "Redirect response contained an invalid Location header.",
        )

    def test_two_aliases_of_one_page_each_get_their_own_record(self):
        # Both URLs were requested, so both are reported. Silently dropping the
        # second one would make `pages` smaller than what the caller asked for.
        final_url = self._url("/alias-target")

        result = audit_urls(
            [self._url("/alias"), self._url("/alias-target")], timeout_ms=15_000
        )

        self.assertEqual([page["url"] for page in result["pages"]], [
            final_url, final_url
        ])
        self.assertEqual(result["requestedUrls"], [
            self._url("/alias"), self._url("/alias-target")
        ])
        self.assertEqual(result["stats"]["discovered"], 2)
        self.assertEqual(result["stats"]["processed"], 2)
        self.assertEqual(result["elementUrls"]["headings"], [final_url])

    def test_main_frame_navigation_to_an_unrequested_url_is_never_fetched(self):
        # A meta refresh is the browser-side way of asking for a URL nobody
        # requested. Whether the refresh fires before the settle wait is a
        # Chromium timing detail, so the assertion that matters is the one the
        # fixture can prove: the target was never requested. If the page does
        # become an agent-check, the reason must still be a fixed safe string.
        result = audit_urls([self._url("/meta-refresh")], timeout_ms=15_000)

        self.assertEqual(FixtureHandler._read("meta_refresh_target_requests"), 0)
        page = result["pages"][0]
        self.assertEqual(page["url"], self._url("/meta-refresh"))
        if page.get("action") == "agent-check":
            self.assertNotIn("meta-refresh-target", page["error"])
            self.assertTrue(page["error"].endswith("."))
        else:
            self.assertIn("elements", page)

    def test_report_top_level_key_order_and_full_stats_key_set(self):
        result = audit_urls([self._url("/rich")], timeout_ms=15_000)

        self.assertEqual(list(result), [
            "startUrl", "requestedUrls", "pages", "stats", "elementUrls"
        ])
        self.assertEqual(list(result["stats"]), [
            "discovered",
            "processed",
            "failed",
            "maxPages",
            "maxDepth",
            "pending",
            "depthSuppressed",
            "complete",
            "truncated",
            "issues",
            "browserLosses",
            "browserRecoveries",
            "maxBrowserRecoveries",
            "stopReason",
            "teardownFailures",
        ])

    def test_requested_urls_lists_every_unique_normalized_url(self):
        result = audit_urls(
            [
                f"{self.origin}/rich?view=one",
                f"{self.origin}/rich?view=one#fragment",
                f"{self.origin}/page/1",
                f"{self.origin}/rich?view=one",
                f"{self.origin}/page/1/",
            ],
            timeout_ms=30_000,
        )

        self.assertEqual(result["requestedUrls"], [
            f"{self.origin}/rich?view=one",
            f"{self.origin}/page/1",
        ])
        self.assertEqual(result["startUrl"], f"{self.origin}/rich?view=one")
        self.assertEqual(result["stats"]["discovered"], 2)
        self.assertEqual(result["stats"]["processed"], 2)

    def test_stats_report_no_limits_and_no_queue(self):
        result = audit_urls([self._url("/rich"), self._url("/missing")], timeout_ms=15_000)

        stats = result["stats"]
        self.assertIsNone(stats["maxPages"])
        self.assertIsNone(stats["maxDepth"])
        self.assertEqual(stats["pending"], 0)
        self.assertEqual(stats["depthSuppressed"], 0)
        self.assertEqual(stats["issues"], [])
        self.assertEqual(stats["failed"], 1)
        # One 404 is a failure, not a truncation: nothing was left unvisited.
        self.assertFalse(stats["truncated"])
        self.assertFalse(stats["complete"])
        self.assertIsNone(stats["stopReason"])
        self.assertEqual(stats["maxBrowserRecoveries"], MAX_BROWSER_RECOVERIES)

    def test_element_index_only_lists_inventoried_pages_and_true_keys(self):
        result = audit_urls(
            [self._url("/rich"), self._url("/missing"), self._url("/page/1")],
            timeout_ms=30_000,
        )

        index = result["elementUrls"]
        inventoried = {page["url"] for page in result["pages"] if "elements" in page}
        by_url = {
            page["url"]: page["elements"]
            for page in result["pages"]
            if "elements" in page
        }
        ever_true = {
            key
            for elements in by_url.values()
            for key, value in elements.items()
            if value
        }

        self.assertEqual(list(index), sorted(ever_true))
        self.assertEqual(set(index), ever_true)
        for key, urls in index.items():
            self.assertIn(key, INVENTORY_KEYS)
            self.assertEqual(urls, sorted(urls), f"{key} must be sorted")
            self.assertTrue(urls, f"{key} must never map to an empty URL list")
            self.assertTrue(set(urls) <= inventoried, f"{key} listed a non-inventoried URL")
            for url in urls:
                self.assertTrue(by_url[url][key], f"{key} indexed at {url} where it was false")
        # The 404 page is inventoried nowhere, so it appears in no key at all.
        self.assertNotIn(self._url("/missing"), {url for urls in index.values() for url in urls})
        self.assertTrue(index["headings"])

    def test_browser_loss_keeps_audited_pages_and_recovers(self):
        deaths = {"navigations": 0, "closed": 0}
        urls = [self._url(f"/page/{index}") for index in range(5)]

        with context_death_on_navigations({2}, state=deaths):
            result = audit_urls(urls, timeout_ms=30_000)

        # The fixture must have really killed the target, otherwise this test
        # would pass without exercising any loss at all.
        self.assertEqual(deaths["closed"], 1)
        stats = result["stats"]
        self.assertEqual(stats["browserLosses"], 1)
        self.assertEqual(stats["browserRecoveries"], 1)
        self.assertIsNone(stats["stopReason"])
        self.assertEqual(stats["teardownFailures"], 1)

        pages = {page["url"]: page for page in result["pages"]}
        self.assertEqual(len(pages), len(result["pages"]), "a page was inventoried twice")
        self.assertIn("elements", pages[urls[0]])
        # The document answered 200 before the target died, so the status is
        # kept and the page is an agent-check instead of a lost result.
        self.assertEqual(pages[urls[1]], {
            "url": urls[1],
            "statusCode": 200,
            "action": "agent-check",
            "error": "Browser closed unexpectedly.",
        })
        for url in urls[2:]:
            self.assertIn("elements", pages[url], url)
            self.assertNotIn("action", pages[url], url)
            self.assertNotIn("error", pages[url], url)

        self.assertEqual(stats["processed"], 5)
        self.assertEqual(stats["failed"], 1)
        self.assertEqual(stats["pending"], 0)
        self.assertFalse(stats["truncated"])
        self.assertFalse(stats["complete"])
        # The whole requested list was still visited, so the report covers it.
        self.assertEqual(result["requestedUrls"], urls)

    def test_browser_recovery_budget_is_bounded_and_reports_the_stop(self):
        deaths = {"navigations": 0, "closed": 0}
        urls = [self._url(f"/page/{index}") for index in range(6)]

        with context_death_on_navigations({2, 3, 4, 5}, state=deaths):
            result = audit_urls(urls, timeout_ms=60_000)

        self.assertEqual(deaths["closed"], MAX_BROWSER_RECOVERIES + 1)
        stats = result["stats"]
        self.assertEqual(stats["maxBrowserRecoveries"], MAX_BROWSER_RECOVERIES)
        self.assertEqual(stats["browserRecoveries"], MAX_BROWSER_RECOVERIES)
        self.assertEqual(stats["browserLosses"], MAX_BROWSER_RECOVERIES + 1)
        self.assertEqual(stats["stopReason"], STOP_BROWSER_RECOVERY_BUDGET)
        self.assertTrue(stats["truncated"])
        self.assertFalse(stats["complete"])
        # `pending` stays 0 by design: there is no queue, and the work that was
        # skipped is visible as the gap between `processed` and `discovered`.
        self.assertEqual(stats["pending"], 0)
        self.assertEqual(stats["processed"], 5)
        self.assertEqual(stats["discovered"], 6)
        self.assertEqual(len(result["pages"]), 5)
        # Everything requested is still listed, including the entry that was
        # never reached.
        self.assertEqual(result["requestedUrls"], urls)
        # The pages inventoried before the browser started dying are kept.
        self.assertIn(
            urls[0], {page["url"] for page in result["pages"]}
        )

    def test_oversized_document_is_refused_instead_of_buffered(self):
        oversized_url = self._url("/oversized-document")

        result = audit_urls([oversized_url], timeout_ms=30_000)

        self.assertEqual(result["pages"], [{
            "url": oversized_url,
            "action": "agent-check",
            "error": "Document exceeded the size limit.",
        }])
        self.assertEqual(result["stats"]["failed"], 1)
        self.assertFalse(result["stats"]["complete"])

    def test_oversized_document_without_content_length_is_refused(self):
        # A server that streams with no Content-Length must not slip past the
        # document ceiling. This runs on its own HTTP/1.1 server because the
        # shared fixture is HTTP/1.0, where chunked encoding is not legal.
        chunked = b"<!-- padding padding padding padding padding padding -->" * 64
        payload = b"<html><body><main><h1>Big</h1>" + chunked * 3000 + b"</main></body></html>"
        self.assertGreater(len(payload), MAX_DOCUMENT_BYTES)

        class ChunkedHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                try:
                    offset = 0
                    while offset < len(payload):
                        piece = payload[offset:offset + 65_536]
                        self.wfile.write(
                            format(len(piece), "x").encode("ascii") + b"\r\n" + piece + b"\r\n"
                        )
                        offset += len(piece)
                    self.wfile.write(b"0\r\n\r\n")
                except OSError:
                    # The auditor is expected to hang up on an oversized body.
                    self.close_connection = True

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), ChunkedHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/chunked"
            result = audit_urls([url], timeout_ms=60_000)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

        self.assertEqual(result["pages"], [{
            "url": url,
            "action": "agent-check",
            "error": "Document exceeded the size limit.",
        }])
        self.assertEqual(result["stats"]["failed"], 1)
        self.assertNotIn(url, result["elementUrls"].get("headings", []))

    def test_playwright_diagnostics_are_sanitized_before_serialization(self):
        error = PlaywrightError(
            "Request failed. Call log: Cookie: COOKIE_CANARY_DO_NOT_LEAK; "
            "Authorization: Bearer AUTHORIZATION_CANARY_DO_NOT_LEAK"
        )
        with patch("accessibility_scout.url_list._fetch_document", side_effect=error):
            result = audit_urls([self._url("/sanitized-error")], timeout_ms=15_000)

        serialized_result = json.dumps(result)
        self.assertNotIn("COOKIE_CANARY_DO_NOT_LEAK", serialized_result)
        self.assertNotIn("AUTHORIZATION_CANARY_DO_NOT_LEAK", serialized_result)
        self.assertNotIn("Call log", serialized_result)
        self.assertEqual(result["pages"][0], {
            "url": self._url("/sanitized-error"),
            "action": "agent-check",
            "error": "Browser request failed.",
        })

    def test_transport_failure_has_no_fabricated_inventory(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            unreachable_port = listener.getsockname()[1]

        unreachable_url = f"http://127.0.0.1:{unreachable_port}/unreachable"
        result = audit_urls([unreachable_url], timeout_ms=5_000)

        self.assertEqual(result["pages"], [{
            "url": unreachable_url,
            "action": "agent-check",
            "error": "Network request failed.",
        }])
        self.assertEqual(result["stats"]["failed"], 1)
        self.assertEqual(result["requestedUrls"], [unreachable_url])
        serialized_result = json.dumps(result).lower()
        self.assertNotIn("call log", serialized_result)
        self.assertNotIn("cookie", serialized_result)
        self.assertNotIn("authorization", serialized_result)

    def test_transient_connection_drop_is_retried_and_page_is_inventoried(self):
        FixtureHandler._reset("retry_target_requests")
        retry_url = self._url("/retry-once")

        result = audit_urls([retry_url], timeout_ms=15_000)

        self.assertEqual(FixtureHandler._read("retry_target_requests"), 2)
        page = result["pages"][0]
        self.assertEqual(page["url"], retry_url)
        self.assertTrue(page["elements"]["main"])
        self.assertTrue(page["elements"]["headings"])
        self.assertNotIn("error", page)

    def test_media_is_blocked_while_the_rest_of_the_page_still_loads(self):
        result = audit_urls([self._url("/media-page")], timeout_ms=15_000)

        self.assertEqual(FixtureHandler._read("media_asset_requests"), 0)
        # Interception is proven to be active and selective: the other resource
        # types still reached the fixture.
        self.assertGreaterEqual(FixtureHandler._read("image_asset_requests"), 1)
        self.assertGreaterEqual(FixtureHandler._read("style_asset_requests"), 1)
        self.assertGreaterEqual(FixtureHandler._read("script_asset_requests"), 1)
        page = result["pages"][0]
        self.assertNotIn("action", page)
        self.assertTrue(page["elements"]["video"])
        self.assertTrue(page["elements"]["audio"])
        self.assertTrue(page["elements"]["images"])

    def test_auditor_does_not_submit_forms_or_interact_with_controls(self):
        result = audit_urls([self._url("/no-submit")], timeout_ms=15_000)

        self.assertEqual(len(result["pages"]), 1)
        self.assertEqual(FixtureHandler._read("post_target_requests"), 0)

    def test_one_browser_serves_the_whole_url_list(self):
        launches = []
        original_launch = None

        # Count launches without stubbing any behaviour the audit depends on.
        from accessibility_scout.url_list import _BrowserSession

        original_launch = _BrowserSession.start

        def counting_start(self):
            launches.append(1)
            return original_launch(self)

        with patch.object(_BrowserSession, "start", counting_start):
            result = audit_urls(
                [self._url(f"/page/{index}") for index in range(4)], timeout_ms=30_000
            )

        self.assertEqual(len(result["pages"]), 4)
        self.assertEqual(len(launches), 1)

    def test_empty_url_list_returns_a_report_without_launching_a_browser(self):
        with patch("accessibility_scout.url_list._playwright_driver", side_effect=AssertionError(
            "an empty list must not start a browser"
        )):
            result = audit_urls([])

        self.assertEqual(list(result), [
            "startUrl", "requestedUrls", "pages", "stats", "elementUrls"
        ])
        self.assertEqual(result["startUrl"], "")
        self.assertEqual(result["requestedUrls"], [])
        self.assertEqual(result["pages"], [])
        self.assertEqual(result["elementUrls"], {})
        self.assertEqual(result["stats"]["processed"], 0)
        self.assertEqual(result["stats"]["discovered"], 0)
        self.assertTrue(result["stats"]["complete"])
        self.assertFalse(result["stats"]["truncated"])

    def test_timeout_must_be_positive(self):
        with self.assertRaises(ValueError):
            audit_urls([self._url("/")], timeout_ms=0)


class CliEndToEndTests(unittest.TestCase):
    """The CLI wired to a real browser against a real local server."""

    @classmethod
    def setUpClass(cls):
        cls.fixture = FixtureServer()
        cls.origin = cls.fixture.origin

    @classmethod
    def tearDownClass(cls):
        cls.fixture.close()

    def test_positional_urls_and_a_url_file_are_audited_together(self):
        with tempfile.TemporaryDirectory() as directory:
            urls_file = Path(directory) / "urls.txt"
            urls_file.write_text(
                "# audited list\n"
                f"{self.origin}/page/0\n"
                "\n"
                f"{self.origin}/page/1\n",
                encoding="utf-8",
            )
            output_path = Path(directory) / "audit.json"

            exit_code = main([
                f"{self.origin}/rich",
                "--urls-file",
                str(urls_file),
                "--output",
                str(output_path),
            ])

            written_result = json.loads(output_path.read_text(encoding="utf-8"))

        self.assertEqual(exit_code, 0)
        self.assertEqual(written_result["requestedUrls"], [
            f"{self.origin}/rich",
            f"{self.origin}/page/0",
            f"{self.origin}/page/1",
        ])
        self.assertEqual([page["url"] for page in written_result["pages"]],
                         written_result["requestedUrls"])
        self.assertEqual(written_result["stats"]["processed"], 3)
        self.assertEqual(written_result["stats"]["failed"], 0)
        self.assertTrue(written_result["stats"]["complete"])
        self.assertTrue(written_result["elementUrls"]["headings"])

    def test_json_url_file_is_audited(self):
        with tempfile.TemporaryDirectory() as directory:
            urls_file = Path(directory) / "urls.json"
            urls_file.write_text(
                json.dumps({"requestedUrls": [f"{self.origin}/rich"]}),
                encoding="utf-8",
            )
            output_path = Path(directory) / "audit.json"

            exit_code = main([
                "--urls-file", str(urls_file), "--output", str(output_path)
            ])

            written_result = json.loads(output_path.read_text(encoding="utf-8"))

        self.assertEqual(exit_code, 0)
        self.assertEqual(len(written_result["pages"]), 1)
        self.assertEqual(tuple(written_result["pages"][0]["elements"]), INVENTORY_KEYS)


if __name__ == "__main__":
    unittest.main()
