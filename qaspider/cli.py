"""Command-line interface: crawl a site from one URL, or audit an explicit list."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .crawl import MAX_BROWSER_RECOVERIES, crawl_site
from .url_list import audit_urls, normalize_requests

# Extensions the URL list reader understands. Anything else is a user error
# rather than something to guess about.
TEXT_SUFFIXES = frozenset({".txt", ""})
JSON_SUFFIXES = frozenset({".json"})
# Accepted JSON object keys, in priority order, for a wrapped URL array.
URL_ARRAY_KEYS = ("urls", "requestedUrls")


def _positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be an integer") from error
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be greater than zero")
    return parsed


def _non_negative_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be an integer") from error
    if parsed < 0:
        raise argparse.ArgumentTypeError("must be zero or greater")
    return parsed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Inventory rendered elements on a website. Crawl mode (default) walks "
            "every in-scope page from one start URL; list mode (--only or "
            "--urls-file) visits exactly the URLs given and discovers nothing."
        )
    )
    parser.add_argument(
        "urls",
        nargs="*",
        metavar="url",
        help="Start URL to crawl, or with --only the URLs to audit in order",
    )
    parser.add_argument(
        "--only",
        action="store_true",
        help="List mode: audit only the URLs given, without following any link",
    )
    parser.add_argument(
        "--urls-file",
        dest="urls_file",
        default=None,
        metavar="path",
        help=(
            "List mode: read more URLs from a file, a .txt with one URL per line "
            "(blank lines and lines starting with # are skipped), or a .json "
            "holding a bare array of strings or an object with a \"urls\" or "
            "\"requestedUrls\" array. Implies --only"
        ),
    )
    parser.add_argument("--output", default="inventory.json", help="JSON output path (default: inventory.json)")
    parser.add_argument("--max-pages", type=_positive_int, default=None, help="Crawl mode: optional emergency page cap")
    parser.add_argument(
        "--depth",
        "--max-depth",
        dest="max_depth",
        type=_non_negative_int,
        default=None,
        help=(
            "Crawl mode: follow links at most N path segments below the start URL "
            "(e.g. --depth 2 on https://site.com/ covers https://site.com/1/2). "
            "Default: no limit"
        ),
    )
    parser.add_argument("--timeout", type=_positive_int, default=30_000, help="Navigation timeout in milliseconds (default: 30000)")
    return parser


def _urls_from_text(text: str) -> list[str]:
    """Read one URL per line, skipping blanks and comment lines."""
    urls: list[str] = []
    for line in text.splitlines():
        candidate = line.strip()
        if not candidate or candidate.startswith("#"):
            continue
        urls.append(candidate)
    return urls


def _urls_from_json(payload: object, source: Path) -> list[str]:
    """Read a bare array of strings, or an object wrapping one."""
    if isinstance(payload, list):
        urls = payload
    elif isinstance(payload, dict):
        for key in URL_ARRAY_KEYS:
            if key in payload:
                urls = payload[key]
                break
        else:
            raise ValueError(
                f"{source.name} has no "
                + " or ".join(f'"{key}"' for key in URL_ARRAY_KEYS)
                + " array."
            )
    else:
        raise ValueError(
            f"{source.name} must hold a JSON array of URL strings, or an object "
            "with a "
            + " or ".join(f'"{key}"' for key in URL_ARRAY_KEYS)
            + " array."
        )

    if not isinstance(urls, list):
        raise ValueError(f"{source.name} must hold a JSON array of URL strings.")
    for item in urls:
        if not isinstance(item, str):
            raise ValueError(
                f"{source.name} must hold URL strings only; found "
                f"{type(item).__name__}."
            )
    return list(urls)


def read_urls_file(path: Path) -> list[str]:
    """Read URLs from a `.txt` or `.json` list file.

    Both encodings tolerate a UTF-8 byte order mark, which is what a text file
    written by a Windows editor routinely starts with. A structural problem in
    the file raises: silently skipping a malformed list would audit less than
    the user asked for and report success.
    """
    suffix = path.suffix.lower()
    if suffix not in TEXT_SUFFIXES and suffix not in JSON_SUFFIXES:
        raise ValueError(f"{path.name} must be a .txt or a .json file.")
    text = path.read_text(encoding="utf-8-sig")
    if suffix in JSON_SUFFIXES:
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as error:
            raise ValueError(
                f"{path.name} is not valid JSON (line {error.lineno}, "
                f"column {error.colno})."
            ) from error
        return _urls_from_json(payload, path)
    return _urls_from_text(text)


def _write_report(output_path: Path, payload: dict) -> bool:
    """Serialize a report to disk, reporting failure instead of raising."""
    try:
        output_path.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
    except OSError:
        return False
    return True


def _failure_report(url: str, max_pages: int | None, max_depth: int | None) -> dict:
    """Build the minimal report written when the crawl cannot return a result.

    It carries no part of the underlying error: an unexpected failure may hold
    a Playwright diagnostic, a call log, headers, or cookies, and none of that
    may reach a file the caller will keep or upload.
    """
    return {
        "startUrl": url,
        "pages": [],
        "stats": {
            "discovered": 0,
            "processed": 0,
            "failed": 0,
            "maxPages": max_pages,
            "maxDepth": max_depth,
            "pending": 0,
            "depthSuppressed": 0,
            "complete": False,
            "truncated": False,
            "issues": [
                {
                    "url": url,
                    "error": "Crawler stopped before it could return a report.",
                }
            ],
            "browserLosses": 0,
            "browserRecoveries": 0,
            "maxBrowserRecoveries": MAX_BROWSER_RECOVERIES,
            "stopReason": "crawler-failed",
            "teardownFailures": 0,
        },
        "elementUrls": {},
    }


def _list_failure_report(urls: list[str]) -> dict:
    """Build the minimal report written when a list run cannot return a result.

    Same no-leak rule as the crawl failure report. The URL list is normalized
    through the same pure helper the engine uses, so a failure report and a
    successful report describe the input the same way.
    """
    entries = normalize_requests(urls)
    requested = [entry.identity for entry in entries if entry.identity is not None]
    return {
        "startUrl": entries[0].display_url if entries else "",
        "requestedUrls": requested,
        "pages": [],
        "stats": {
            "discovered": len(requested),
            "processed": 0,
            "failed": 0,
            "maxPages": None,
            "maxDepth": None,
            "pending": 0,
            "depthSuppressed": 0,
            "complete": False,
            "truncated": False,
            "issues": [],
            "browserLosses": 0,
            "browserRecoveries": 0,
            "maxBrowserRecoveries": MAX_BROWSER_RECOVERIES,
            "stopReason": "audit-failed",
            "teardownFailures": 0,
        },
        "elementUrls": {},
    }


def _finish(output_path: Path, result: dict) -> int:
    if not _write_report(output_path, result):
        print("Report could not be written.", file=sys.stderr)
        return 1
    print(f"Wrote {len(result['pages'])} page records to {output_path}")
    return 0


def _run_list(parser: argparse.ArgumentParser, args: argparse.Namespace, output_path: Path) -> int:
    if args.max_depth is not None or args.max_pages is not None:
        # Depth and page caps are crawl concepts; accepting them would promise
        # a discovery behaviour list mode does not have.
        parser.error("--depth and --max-pages apply to crawl mode only, not to --only/--urls-file")

    urls = list(args.urls)
    if args.urls_file:
        try:
            urls.extend(read_urls_file(Path(args.urls_file)))
        except (OSError, ValueError) as error:
            # The positional URLs are still worth reporting against, so the
            # caller gets a file to look at and a non-zero exit code.
            print(f"Could not read the URL list: {error}", file=sys.stderr)
            if not _write_report(output_path, _list_failure_report(urls)):
                print("The URL list could not be read and the failure report could not be written.", file=sys.stderr)
                return 1
            print(f"Could not read the URL list; wrote {output_path}.", file=sys.stderr)
            return 1

    if not urls:
        parser.error("provide at least one URL, or --urls-file with a non-empty list")

    try:
        result = audit_urls(urls, timeout_ms=args.timeout)
    except Exception:
        # The run is already lost, but the caller still gets a file to look at
        # and a non-zero exit code. The diagnostic stays in the process.
        if not _write_report(output_path, _list_failure_report(urls)):
            print("Audit failed and the failure report could not be written.", file=sys.stderr)
            return 1
        print(f"Audit failed before it produced a report; wrote {output_path}.", file=sys.stderr)
        return 1
    return _finish(output_path, result)


def _run_crawl(parser: argparse.ArgumentParser, args: argparse.Namespace, output_path: Path) -> int:
    if len(args.urls) != 1:
        parser.error("crawl mode takes exactly one start URL; use --only to audit a list")
    url = args.urls[0]
    try:
        result = crawl_site(
            url,
            max_pages=args.max_pages,
            max_depth=args.max_depth,
            timeout_ms=args.timeout,
        )
    except Exception:
        # The run is already lost, but the caller still gets a file to look at
        # and a non-zero exit code. The diagnostic stays in the process.
        report = _failure_report(url, args.max_pages, args.max_depth)
        if not _write_report(output_path, report):
            print("Crawler failed and the failure report could not be written.", file=sys.stderr)
            return 1
        print(f"Crawler failed before it produced a report; wrote {output_path}.", file=sys.stderr)
        return 1
    return _finish(output_path, result)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    output_path = Path(args.output)
    if args.only or args.urls_file:
        return _run_list(parser, args, output_path)
    return _run_crawl(parser, args, output_path)
