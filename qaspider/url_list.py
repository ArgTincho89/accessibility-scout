"""Explicit-list page auditor using the rendered browser DOM.

This engine audits exactly the URLs it is given. It has no queue, no scope
fence, no depth, and no discovery of any kind: no ``robots.txt``, no sitemaps,
and no link following. A page containing five hundred links yields one page
record, not five hundred.

Everything else about the run is the proven behaviour of the crawler in crawl.py:
one reused browser session, sanitized fixed error strings, a bounded
browser-recovery budget, aborted media subresources, a 10 MB document ceiling,
and ``NODE_USE_SYSTEM_CA`` set only for the lifetime of Playwright.
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from time import monotonic, sleep
from typing import Iterable, NamedTuple
from urllib.parse import urljoin, urlsplit

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

from .crawl import build_element_index
from .inventory import inspect_page
from .urls import normalize_redirect_url, normalize_url

MAX_REDIRECT_HOPS = 10
MAX_REQUEST_ATTEMPTS = 3
RETRY_BACKOFF_SECONDS = 0.05
# Rendered documents are buffered once by the fetch and again by `route.fulfill`,
# so an oversized document is refused instead of being materialized.
MAX_DOCUMENT_BYTES = 10 * 1024 * 1024
# Media embeds are not needed to render the DOM and can exhaust the browser's
# network buffer, so they are aborted while every other resource type passes.
BLOCKED_RESOURCE_TYPES = frozenset({"media"})
# Upper bound on browser relaunches for a single run, so a site that kills the
# browser on every page cannot turn into an unbounded relaunch loop.
MAX_BROWSER_RECOVERIES = 3

STOP_BROWSER_RECOVERY_BUDGET = "browser-recovery-budget-exhausted"
STOP_BROWSER_RELAUNCH_FAILED = "browser-relaunch-failed"

# Reported for an input entry that is not a usable HTTP(S) URL. Fixed text, so a
# malformed argument can never put attacker-controlled bytes in the report.
INVALID_URL_REASON = "Requested URL is not a valid HTTP or HTTPS URL."
# Reported when the document itself navigates the main frame somewhere else
# (meta refresh, client-side routing). The user asked for one URL, so the
# auditor refuses to silently inventory a different one.
UNEXPECTED_NAVIGATION_REASON = "Unexpected main-frame navigation was blocked."

_TRANSIENT_NETWORK_MARKERS = (
    "net::err_",
    "socket hang up",
    "econnreset",
    "econnrefused",
    "etimedout",
    "connection reset",
    "connection refused",
    "connection aborted",
    "network error",
    "failed to fetch",
    "timed out",
    "timeout",
)
# Diagnostics that mean the audit target is gone (page, context, or browser), as
# opposed to a single request failing. Matched against a lowercased copy of the
# message and never serialized.
_CLOSED_TARGET_MARKERS = (
    "target page, context or browser has been closed",
    "target closed",
    "target crashed",
    "page crashed",
    "browser has been closed",
    "browser is closed",
    "browser is not connected",
    "context has been closed",
    "context is closed",
    "page has been closed",
    "page is closed",
    "request context disposed",
)
# The closed set of strings a page record may carry. An error that is not in
# here is replaced wholesale, so a Playwright diagnostic can never reach disk.
_SAFE_POLICY_MESSAGES = {
    "Redirect response was missing a Location header.",
    "Redirect response contained an invalid Location header.",
    "Redirect loop was blocked.",
    "Redirect hop limit was reached.",
    UNEXPECTED_NAVIGATION_REASON,
    INVALID_URL_REASON,
    "Browser closed unexpectedly.",
    "Document exceeded the size limit.",
}

_GENERIC_FAILURE_REASON = "Audit request failed."


class _SafeAuditError(Exception):
    """Auditor-owned policy failure with a fixed, safe diagnostic."""

    def __init__(self, safe_message: str):
        super().__init__()
        self.safe_message = (
            safe_message
            if safe_message in _SAFE_POLICY_MESSAGES
            else _GENERIC_FAILURE_REASON
        )


class _Request(NamedTuple):
    """One entry of the ordered work list.

    ``identity`` is ``None`` for an entry that could not be normalized. Such an
    entry is not a request: it becomes an ``agent-check`` record at its own
    position in the list and is counted, never dropped silently and never
    allowed to abort the rest of the batch.
    """

    display_url: str
    request_url: str | None
    identity: str | None


def normalize_requests(urls: Iterable[str]) -> list[_Request]:
    """Turn raw input into the ordered, deduplicated work list.

    Two normalizations are produced for every entry, for two different jobs:
    ``normalize_redirect_url`` keeps the trailing slash so the request goes to
    the path the user actually typed, while ``normalize_url`` produces the
    canonical identity used for dedupe and for the report.

    Dedup is by canonical identity, first occurrence wins, so reordering the
    input is the only way to change the order of the work. Entries that cannot
    be normalized are deduped by their literal text and kept in place.
    """
    entries: list[_Request] = []
    seen_identities: set[str] = set()
    seen_rejected: set[str] = set()

    for raw in urls:
        candidate = raw.strip() if isinstance(raw, str) else str(raw).strip()
        if not candidate:
            continue
        try:
            request_url = normalize_redirect_url(candidate)
            identity = normalize_url(candidate)
        except ValueError:
            request_url = identity = None

        if identity is None:
            if candidate in seen_rejected:
                continue
            seen_rejected.add(candidate)
            entries.append(_Request(candidate, None, None))
            continue

        if identity in seen_identities:
            continue
        seen_identities.add(identity)
        entries.append(_Request(identity, request_url, identity))

    return entries


def requested_identities(entries: list[_Request]) -> list[str]:
    """Return the canonical URL of every entry that is a real request."""
    return [entry.identity for entry in entries if entry.identity is not None]


def _is_transient_network_error(error: Exception) -> bool:
    if not isinstance(error, PlaywrightError):
        return False
    # Playwright keeps the diagnostic on `message`; it must never be serialized.
    diagnostic = getattr(error, "message", "")
    if not isinstance(diagnostic, str):
        return False
    diagnostic = diagnostic[:4_096].lower()
    return any(marker in diagnostic for marker in _TRANSIENT_NETWORK_MARKERS)


def _target_is_closed(page) -> bool:
    """Report whether the page object is already known to be closed."""
    if page is None:
        return False
    try:
        return bool(page.is_closed())
    except Exception:
        # A page that cannot answer is not a page that can be audited.
        return True


def _is_closed_target_error(error: Exception, page=None) -> bool:
    """Distinguish a lost browser target from a failed single request.

    A dead page, context, or browser must not be recorded as a page-level
    network error: it is recoverable by relaunching. Three signals are used, in
    order, because each covers a different failure: Playwright's own closed
    target error class, its diagnostic text, and the page's liveness flag (the
    only one that still works when the process died mid-flight).
    """
    if not isinstance(error, PlaywrightError):
        return False
    if type(error).__name__ == "TargetClosedError":
        return True
    diagnostic = getattr(error, "message", "")
    if isinstance(diagnostic, str):
        lowered = diagnostic[:4_096].lower()
        if any(marker in lowered for marker in _CLOSED_TARGET_MARKERS):
            return True
    return _target_is_closed(page)


def _abort_route(route) -> bool:
    """Abort a routed request without letting the failure escape the handler."""
    try:
        route.abort("blockedbyclient")
    except Exception:
        return False
    return True


def _unroute_page(page, route_handler) -> bool:
    """Remove a page route, reporting failure instead of raising.

    Teardown runs in a `finally` block, where a raise would replace the result
    the run already produced.
    """
    try:
        page.unroute("**/*", route_handler)
    except Exception:
        return False
    return True


def _declared_content_length(response) -> int | None:
    """Return the declared body size, or None when it is absent or unparsable."""
    declared = response.headers.get("content-length")
    if not declared:
        return None
    try:
        return int(str(declared).strip())
    except (TypeError, ValueError):
        return None


def _origin_text(url: str) -> str:
    """Return the ``scheme://host:port`` origin used to classify links."""
    parts = urlsplit(url)
    netloc = parts.netloc.rsplit("@", 1)[-1]
    return f"{parts.scheme}://{netloc}"


class _BrowserSession:
    """Browser, context, and page that can be torn down and relaunched safely.

    One session serves the whole URL list: launching a browser per URL would pay
    the startup cost N times for the same fixed cost. Closing a browser that
    already died raises, so every close is isolated: a failure is counted, never
    propagated, and never allowed to discard an already-inventoried page record.
    """

    def __init__(self, playwright):
        self._playwright = playwright
        self.browser = None
        self.context = None
        self.page = None

    def start(self) -> None:
        """Launch a browser and open a context and page on it."""
        self.browser = self._playwright.chromium.launch()
        try:
            self.context = self.browser.new_context()
            self.page = self.context.new_page()
        except Exception:
            self.close()
            raise

    def close(self) -> int:
        """Close the context then the browser, returning the failed close count."""
        context, self.context = self.context, None
        browser, self.browser = self.browser, None
        self.page = None
        failures = 0
        if context is not None:
            try:
                context.close()
            except Exception:
                failures += 1
        if browser is not None:
            try:
                browser.close()
            except Exception:
                failures += 1
        return failures


@contextmanager
def _playwright_driver():
    """Start Playwright with system CA roots when not explicitly configured."""
    variable = "NODE_USE_SYSTEM_CA"
    configured_here = variable not in os.environ
    if configured_here:
        os.environ[variable] = "1"

    try:
        with sync_playwright() as playwright:
            yield playwright
    finally:
        if configured_here:
            os.environ.pop(variable, None)


def _request_with_retries(page, requested_url: str, deadline: float):
    """Retry transient Playwright transport failures without exceeding a deadline."""
    for attempt in range(MAX_REQUEST_ATTEMPTS):
        remaining_ms = int((deadline - monotonic()) * 1_000)
        if remaining_ms <= 0:
            raise PlaywrightTimeoutError("Request deadline exceeded.")
        try:
            return page.request.get(
                requested_url, max_redirects=0, timeout=remaining_ms
            )
        except PlaywrightError as error:
            # A lost browser is not transient: it needs a relaunch, not a retry.
            if (
                _is_closed_target_error(error, page)
                or not _is_transient_network_error(error)
                or attempt == MAX_REQUEST_ATTEMPTS - 1
            ):
                raise
            backoff = RETRY_BACKOFF_SECONDS * (2 ** attempt)
            remaining_seconds = deadline - monotonic()
            if remaining_seconds <= 0:
                raise
            sleep(min(backoff, remaining_seconds))


def _error_record(error: Exception) -> str:
    if isinstance(error, _SafeAuditError):
        return error.safe_message
    if _is_closed_target_error(error):
        return "Browser closed unexpectedly."
    if isinstance(error, PlaywrightTimeoutError):
        return "Request timed out."
    if isinstance(error, PlaywrightError):
        if _is_transient_network_error(error):
            return "Network request failed."
        return "Browser request failed."
    return _GENERIC_FAILURE_REASON


def _fetch_document(page, requested_url: str, deadline: float, page_record: dict):
    """Fetch a document, walking the redirect chain by hand across any origin.

    Cross-origin redirects are followed on purpose. The user named this URL, and
    the overwhelmingly common case is plain ``http://`` being upgraded to
    ``https://`` or a bare host being sent to ``www``; refusing those would fail
    most of a perfectly valid list. The chain is still walked manually rather
    than handed to the HTTP client so a cycle or a hop explosion becomes a fixed
    safe message instead of an unbounded wait, and so the final resolved URL can
    be written to the page record.
    """
    current_url = requested_url
    visited = {normalize_redirect_url(current_url)}
    redirects_followed = 0

    while True:
        remaining_ms = int((deadline - monotonic()) * 1_000)
        if remaining_ms <= 0:
            raise PlaywrightTimeoutError(
                "Timed out while fetching the document and its redirects."
            )

        response = _request_with_retries(page, current_url, deadline)
        if not 200 <= response.status < 300:
            page_record["statusCode"] = response.status
        if not 300 <= response.status < 400:
            declared_length = _declared_content_length(response)
            if declared_length is not None and declared_length > MAX_DOCUMENT_BYTES:
                # The body would be held twice (fetch buffer plus fulfill), which
                # is what exhausts the browser on media-heavy pages. Refuse it
                # here so the page becomes an agent-check record instead.
                raise _SafeAuditError("Document exceeded the size limit.")
            if (
                declared_length is None
                and 200 <= response.status < 300
                and response.headers.get("content-type", "")
                .split(";")[0]
                .strip()
                .lower()
                .startswith(("text/", "application/xhtml"))
            ):
                # A server that omits Content-Length would otherwise dodge the
                # ceiling, and the oversized body would only fail later as an
                # opaque browser error. The body is buffered for `route.fulfill`
                # regardless, so measuring it here costs nothing extra and turns
                # an incidental crash into a precise, attributable refusal.
                try:
                    actual_length = len(response.body())
                except Exception:
                    actual_length = None
                if actual_length is not None and actual_length > MAX_DOCUMENT_BYTES:
                    raise _SafeAuditError("Document exceeded the size limit.")
            if 200 <= response.status < 300:
                page_record.pop("statusCode", None)
            return current_url, response

        location = response.headers.get("location")
        if not location:
            raise _SafeAuditError("Redirect response was missing a Location header.")

        try:
            redirect_url = urljoin(current_url, location)
            normalized_redirect_url = normalize_redirect_url(redirect_url)
        except ValueError as error:
            raise _SafeAuditError(
                "Redirect response contained an invalid Location header."
            ) from error

        if normalized_redirect_url is None:
            # A Location that is not HTTP(S) cannot be requested at all.
            raise _SafeAuditError(
                "Redirect response contained an invalid Location header."
            )
        if normalized_redirect_url in visited:
            raise _SafeAuditError("Redirect loop was blocked.")
        if redirects_followed >= MAX_REDIRECT_HOPS:
            raise _SafeAuditError("Redirect hop limit was reached.")

        visited.add(normalized_redirect_url)
        current_url = normalized_redirect_url
        redirects_followed += 1


def _build_report(
    start_url: str,
    requested: list[str],
    pages: list[dict],
    *,
    processed: int,
    failed: int,
    teardown_failures: int,
    browser_losses: int,
    browser_recoveries: int,
    stop_reason: str | None,
) -> dict:
    """Assemble the report.

    The stats key set matches crawl mode exactly so a downstream
    consumer needs no special casing, but the meanings are adapted to explicit
    auditing: nothing is discovered, there is no queue, and ``truncated`` means
    only that the run was cut short by exhausting the recovery budget.
    """
    truncated = stop_reason is not None
    return {
        "startUrl": start_url,
        "requestedUrls": requested,
        "pages": pages,
        "stats": {
            # Unique URLs the caller asked for. No discovery happens, so this is
            # never larger than the input list.
            "discovered": len(requested),
            "processed": processed,
            "failed": failed,
            # Neither cap exists in this tool; the keys are kept for shape
            # compatibility and are always null.
            "maxPages": None,
            "maxDepth": None,
            # There is no queue. The work list is fixed before the run starts, so
            # nothing is ever "left over" except work skipped by a stop, which
            # `processed` already exposes.
            "pending": 0,
            "depthSuppressed": 0,
            "complete": stop_reason is None and failed == 0,
            "truncated": truncated,
            # No robots.txt or sitemap is fetched, so there is no auxiliary
            # resource that could produce an issue.
            "issues": [],
            "browserLosses": browser_losses,
            "browserRecoveries": browser_recoveries,
            "maxBrowserRecoveries": MAX_BROWSER_RECOVERIES,
            "stopReason": stop_reason,
            "teardownFailures": teardown_failures,
        },
        # Last on purpose: it is derived from `pages`, so a consumer that only
        # needs a lookup never has to page through the records above.
        "elementUrls": build_element_index(pages),
    }


def audit_urls(urls: Iterable[str], *, timeout_ms: int = 30_000) -> dict:
    """Audit exactly the given URLs and nothing else.

    Each entry is normalized once (request form and canonical identity), the
    list is deduplicated preserving first-seen order, and the result is walked
    in that order through a single reused browser session. No link on any
    audited page is ever followed, and no ``robots.txt`` or sitemap is read.

    An entry that is not a usable HTTP(S) URL becomes an ``agent-check`` record
    with a fixed reason at its own position in the list, so one bad argument
    cannot kill a twenty-URL run. Pages that cannot be inventoried for any other
    reason are likewise ``agent-check`` records with no ``elements`` field.

    The report ends with ``elementUrls``, a reverse index mapping each element
    that was present on at least one page to the URLs it was found on.

    Losing the browser is survivable: the page in flight becomes an
    ``agent-check`` record, the browser is relaunched up to
    ``MAX_BROWSER_RECOVERIES`` times, and the run continues with the entries
    that remain. Already-inventoried pages are never discarded by teardown, so
    the caller always receives whatever was collected. Once the recovery budget
    is exhausted the remaining entries are left unaudited and reported through
    ``stats.stopReason``, ``stats.truncated``, and ``stats.complete``.
    """
    if timeout_ms <= 0:
        raise ValueError("timeout_ms must be greater than zero.")

    entries = normalize_requests(urls)
    requested = requested_identities(entries)
    start_url = entries[0].display_url if entries else ""
    pages: list[dict] = []
    processed = 0
    failed = 0
    browser_losses = 0
    browser_recoveries = 0
    teardown_failures = 0
    stop_reason: str | None = None
    result: dict | None = None

    def relaunch_browser(session: _BrowserSession) -> str | None:
        """Tear the session down and bring a new one up after a browser loss.

        Returns a stop reason when the run cannot continue, otherwise None. The
        recovery budget is bounded so a site that kills the browser on every
        page stops the run instead of relaunching forever.
        """
        nonlocal browser_recoveries, teardown_failures
        if browser_recoveries >= MAX_BROWSER_RECOVERIES:
            return STOP_BROWSER_RECOVERY_BUDGET
        teardown_failures += session.close()
        try:
            session.start()
        except Exception:
            teardown_failures += session.close()
            return STOP_BROWSER_RELAUNCH_FAILED
        browser_recoveries += 1
        return None

    # Nothing to audit means nothing to launch: a browser started for an empty
    # list would cost seconds and buy no records.
    if not entries:
        return _build_report(
            start_url,
            requested,
            pages,
            processed=processed,
            failed=failed,
            teardown_failures=teardown_failures,
            browser_losses=browser_losses,
            browser_recoveries=browser_recoveries,
            stop_reason=None,
        )

    try:
        with _playwright_driver() as playwright:
            session = _BrowserSession(playwright)
            try:
                session.start()

                for entry in entries:
                    processed += 1

                    if entry.identity is None or entry.request_url is None:
                        pages.append({
                            "url": entry.display_url,
                            "action": "agent-check",
                            "error": INVALID_URL_REASON,
                        })
                        failed += 1
                        continue

                    requested_url = entry.request_url
                    page_record = {"url": entry.identity}
                    route_handler = None
                    blocked_main_navigation: list[str] = []
                    target_lost = False
                    # Re-read the page every iteration: recovery replaces it.
                    page = session.page

                    try:
                        page.set_default_navigation_timeout(timeout_ms)
                        navigation_deadline = monotonic() + timeout_ms / 1_000
                        final_request_url, fetched_response = _fetch_document(
                            page, requested_url, navigation_deadline, page_record
                        )
                        # Keep the request URL's slash and query for navigation;
                        # only canonicalize the page identity used for output.
                        final_url = normalize_url(final_request_url)
                        if final_url is None:
                            raise _SafeAuditError(
                                "Redirect response contained an invalid Location header."
                            )
                        page_record["url"] = final_url
                        page_record["statusCode"] = fetched_response.status
                        main_document_fulfilled = False

                        def build_route_handler(target_page):
                            """Bind a route handler to the page it will serve.

                            The page is captured per handler instead of read from
                            the loop variable, so a handler left over from a
                            replaced browser cannot act on the new page's main
                            frame.
                            """

                            def fulfill_main_document(route):
                                nonlocal main_document_fulfilled
                                # A dead target can fail mid-handler; never let
                                # that escape into route dispatch.
                                try:
                                    request = route.request
                                    if (
                                        request.is_navigation_request()
                                        and request.frame == target_page.main_frame
                                    ):
                                        if (
                                            not main_document_fulfilled
                                            and normalize_redirect_url(request.url)
                                            == normalize_redirect_url(final_request_url)
                                        ):
                                            main_document_fulfilled = True
                                            route.fulfill(response=fetched_response)
                                            return
                                        # The document tried to move the main
                                        # frame to a URL nobody asked for.
                                        blocked_main_navigation.append(request.url)
                                        route.abort("blockedbyclient")
                                        return
                                    if request.resource_type in BLOCKED_RESOURCE_TYPES:
                                        # Media is not needed to inventory the DOM
                                        # and is the main driver of
                                        # network-buffer exhaustion. Every other
                                        # resource type is continued so the
                                        # document still renders.
                                        _abort_route(route)
                                        return
                                    route.continue_()
                                except Exception:
                                    _abort_route(route)

                            return fulfill_main_document

                        # Playwright picks the handler arity by inspecting its
                        # signature, so the handler must take the route alone.
                        route_handler = build_route_handler(page)
                        page.route("**/*", route_handler)
                        remaining_ms = max(
                            1, int((navigation_deadline - monotonic()) * 1_000)
                        )
                        page.goto(
                            final_request_url,
                            wait_until="domcontentloaded",
                            timeout=remaining_ms,
                        )
                        if not 200 <= fetched_response.status < 300:
                            page_record["action"] = "agent-check"
                            page_record["error"] = f"HTTP {fetched_response.status}"

                        settle_timeout_ms = min(
                            1_000,
                            max(0, int((navigation_deadline - monotonic()) * 1_000)),
                        )
                        if settle_timeout_ms:
                            try:
                                page.wait_for_load_state(
                                    "networkidle", timeout=settle_timeout_ms
                                )
                            except PlaywrightTimeoutError:
                                pass
                        if 200 <= fetched_response.status < 300:
                            # Links are classified against the origin that was
                            # actually rendered, which after a cross-origin
                            # redirect is not the origin that was requested.
                            # The anchors are discarded: list mode never discovers.
                            page_record["elements"], _ = inspect_page(
                                page, _origin_text(final_url)
                            )
                            page_record.pop("statusCode", None)
                    except Exception as error:
                        page_record["action"] = "agent-check"
                        page_record.pop("elements", None)
                        target_lost = _is_closed_target_error(error, page)
                        if blocked_main_navigation:
                            page_record["error"] = UNEXPECTED_NAVIGATION_REASON
                        elif target_lost:
                            # The document may have answered before the target
                            # died, so report the loss with the fixed safe text
                            # rather than whatever Playwright put in the error.
                            page_record["error"] = "Browser closed unexpectedly."
                        else:
                            page_record["error"] = _error_record(error)
                    finally:
                        # Teardown must not raise: this runs after the record for
                        # the page is already decided, and a raise here would
                        # discard every page inventoried so far.
                        if route_handler is not None and not _unroute_page(
                            page, route_handler
                        ):
                            teardown_failures += 1
                        if page_record.get("action") == "agent-check":
                            failed += 1
                        pages.append(page_record)

                    if not target_lost:
                        continue
                    browser_losses += 1
                    # Stop walking the list once recovery is no longer possible;
                    # the entries that remain are reported through `processed`.
                    stop_reason = relaunch_browser(session)
                    if stop_reason is not None:
                        break

                # Built before teardown so a failed close can be reported without
                # losing the pages that were already inventoried.
                result = _build_report(
                    start_url,
                    requested,
                    pages,
                    processed=processed,
                    failed=failed,
                    teardown_failures=0,
                    browser_losses=browser_losses,
                    browser_recoveries=browser_recoveries,
                    stop_reason=stop_reason,
                )
            finally:
                teardown_failures += session.close()
                if result is not None:
                    result["stats"]["teardownFailures"] = teardown_failures
    except Exception:
        # Only driver teardown can fail once `result` exists: the collected
        # report outranks a cleanup error, and a real audit failure re-raises.
        if result is None:
            raise
        result["stats"]["teardownFailures"] += 1
    return result
