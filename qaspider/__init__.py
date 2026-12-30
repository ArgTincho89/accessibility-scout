"""Standalone Playwright-based website inventory: crawl a site or audit a URL list."""

from .crawl import build_element_index, crawl_site
from .inventory import INVENTORY_KEYS, empty_inventory
from .url_list import audit_urls, normalize_requests, requested_identities
from .urls import normalize_redirect_url, normalize_url, same_origin

__all__ = [
    "INVENTORY_KEYS",
    "audit_urls",
    "build_element_index",
    "crawl_site",
    "empty_inventory",
    "normalize_redirect_url",
    "normalize_requests",
    "normalize_url",
    "requested_identities",
    "same_origin",
]
