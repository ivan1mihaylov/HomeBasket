"""Diagnostics for HomeBasket: Settings → Devices & services → ⋮ → Download diagnostics.

What an issue report needs - the settings, how big the dictionary is, how the
product databases have been answering, the last few scans - without the
dictionary itself: counts, not product names.
"""

from __future__ import annotations

from collections import Counter
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import DOMAIN, LISTS_API, VERSION
from .store import ALIAS_KEY, is_local

# What a scan result says about itself; the product name is left out.
SCAN_FIELDS = (
    "code",
    "status",
    "kind",
    "source",
    "timestamp",
    "added",
    "already_on_list",
    "increased",
    "list",
    "lookup_failed",
)


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return what is worth attaching to an issue."""
    manager = hass.data[DOMAIN][entry.entry_id]
    store = manager.store

    products = [entry for entry in store.mappings.values() if ALIAS_KEY not in entry]
    pending = store.pending
    lists_api = hass.data.get(LISTS_API)

    return {
        "version": VERSION,
        "entry": {
            "title": entry.title,
            "data": dict(entry.data),
            "options": dict(entry.options),
        },
        "products": {
            "count": len(products),
            "extra_barcodes": len(store.mappings) - len(products),
            "without_barcode": sum(1 for code in store.mappings if is_local(code)),
            "by_source": dict(Counter(entry.get("source") or "none" for entry in products)),
            "by_kind": dict(Counter(entry.get("kind") or "none" for entry in products)),
            "kind_checked": sum(1 for entry in products if entry.get("kind_checked")),
            "photos": len(manager.images._known),  # noqa: SLF001 - a count only
        },
        "pending": {
            "count": len(pending),
            "lookup_failed": len(store.failed_lookups()),
        },
        "lookups": {
            "enabled": manager.use_openfoodfacts,
            **manager.lookups,
        },
        "recent_scans": [
            {key: scan.get(key) for key in SCAN_FIELDS} for scan in manager.recent
        ],
        "homebasket_lists": (
            None
            if lists_api is None
            else {"api_version": getattr(lists_api, "api_version", None)}
        ),
    }
