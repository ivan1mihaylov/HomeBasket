"""Persistent storage of barcode → product mappings."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    KIND_DEPARTMENTS,
    SOURCE_IMPORT,
    SOURCE_MANUAL,
    STORAGE_KEY,
    STORAGE_VERSION,
)

# Sentinel for "leave this field as it is", so that passing None can mean
# "clear this field" - the card needs both.
KEEP = object()

# A product is stored under its first barcode. Any further barcode for the
# same product is stored as {"alias_of": "<first barcode>"}, so the same
# yoghurt in a 400 g and a 900 g tub can share one entry.
ALIAS_KEY = "alias_of"

# Not everything you buy has a barcode you ever scan - a loaf from the bakery,
# a shopping list line someone typed. Such a product is stored under a key of
# its own instead, which is not a barcode and is never shown as one. A real
# barcode added later is attached to it like any other, so the product keeps
# its name, picture and shop, and scanning finds it.
LOCAL_PREFIX = "local:"

# Scan counters change on every scan and matter little, so they are written a
# little later, together, rather than rewriting the whole dictionary on every
# beep. Home Assistant writes anything still waiting when it stops.
SAVE_DELAY = 30

# A product no database knew is asked about again after this many days - one
# may have learnt it since - rather than on every scan.
KIND_RECHECK_DAYS = 30


def is_local(code: Any) -> bool:
    """Return whether a code is a product's own key rather than a barcode."""
    return normalize_code(code).startswith(LOCAL_PREFIX)


def barcodes_of(product: dict[str, Any]) -> list[str]:
    """Return a product's real barcodes, without its own key."""
    return [code for code in product.get("codes", []) if not is_local(code)]


def _slug(name: str) -> str:
    """Return a short, readable piece of a name to build a key from."""
    kept = [
        character if character.isalnum() else "-"
        for character in str(name or "").strip().casefold()
    ]
    return "".join(kept).strip("-")[:40] or "product"


def normalize_code(code: Any) -> str:
    """Return a canonical representation of a scanned code."""
    return str(code or "").strip()


def code_variants(code: str) -> list[str]:
    """Return the ways the same physical barcode can be reported.

    A UPC-A label is twelve digits, and the very same label read as EAN-13
    comes back with a leading zero. Which one you get depends on the scanner,
    so a product saved from one reading must still be found by the other -
    otherwise scanning a product you already have creates a second one.
    """
    code = normalize_code(code)
    if not code.isdigit():
        return [code]
    if len(code) == 13 and code.startswith("0"):
        return [code, code[1:]]
    if len(code) == 12:
        return [code, f"0{code}"]
    return [code]


class MappingStore:
    """Keeps the barcode dictionary and the list of not-yet-named codes."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialise the store."""
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, STORAGE_KEY, private=True
        )
        self._mappings: dict[str, dict[str, Any]] = {}
        self._pending: dict[str, dict[str, Any]] = {}
        self._unsaved = False

    async def async_load(self) -> None:
        """Load the stored data from disk."""
        data = await self._store.async_load() or {}
        self._mappings = dict(data.get("mappings") or {})
        self._pending = dict(data.get("pending") or {})

    def _data(self) -> dict[str, Any]:
        # Called whenever the file is written, delayed or not: what it returns
        # is on its way to disk.
        self._unsaved = False
        return {"mappings": self._mappings, "pending": self._pending}

    async def _async_save(self) -> None:
        await self._store.async_save(self._data())

    def _async_save_later(self) -> None:
        """Write soon, together with whatever else changes meanwhile."""
        self._unsaved = True
        self._store.async_delay_save(self._data, SAVE_DELAY)

    async def async_flush(self) -> None:
        """Write now what is waiting to be written, before the entry goes away.

        A reload would otherwise read the file before the delayed write lands,
        and the next save would drop the scans in between.
        """
        if self._unsaved:
            await self._async_save()

    @property
    def mappings(self) -> dict[str, dict[str, Any]]:
        """Return all known mappings, keyed by code."""
        return self._mappings

    @property
    def pending(self) -> dict[str, dict[str, Any]]:
        """Return codes that were scanned but could not be identified."""
        return self._pending

    def resolve(self, code: str) -> tuple[str, dict[str, Any]] | None:
        """Return the (primary code, product) a barcode belongs to."""
        for candidate in code_variants(code):
            if (entry := self._mappings.get(candidate)) is None:
                continue
            if (primary := entry.get(ALIAS_KEY)) is None:
                return candidate, entry

            target = self._mappings.get(primary)
            if target is not None and ALIAS_KEY not in target:
                return primary, target
            # A dangling alias behaves like an unknown code, but the other
            # spelling of the same barcode may still lead somewhere.
        return None

    def get(self, code: str) -> dict[str, Any] | None:
        """Return the product a barcode belongs to, or None when unknown."""
        resolved = self.resolve(code)
        return resolved[1] if resolved else None

    def codes_for(self, primary: str) -> list[str]:
        """Return every barcode of a product, its first one first."""
        primary = normalize_code(primary)
        aliases = sorted(
            code
            for code, entry in self._mappings.items()
            if entry.get(ALIAS_KEY) == primary
        )
        return [primary, *aliases]

    def as_list(self) -> list[dict[str, Any]]:
        """Return the products as a list suitable for the frontend."""
        return [
            {"code": code, "codes": self.codes_for(code), **entry}
            for code, entry in self._mappings.items()
            if ALIAS_KEY not in entry
        ]

    def pending_as_list(self) -> list[dict[str, Any]]:
        """Return the pending codes as a list suitable for the frontend."""
        return [{"code": code, **entry} for code, entry in self._pending.items()]

    async def async_save_mapping(
        self,
        code: str,
        name: str,
        *,
        brand: str | None = None,
        category: str | None | object = KEEP,
        image: str | None | object = KEEP,
        kind: str | None | object = KEEP,
        department: str | None | object = KEEP,
        source: str = SOURCE_MANUAL,
    ) -> dict[str, Any]:
        """Create or update a product and drop the code from the pending list."""
        scanned = normalize_code(code)
        code = resolved[0] if (resolved := self.resolve(scanned)) else scanned
        now = dt_util.utcnow().isoformat()
        existing = self._mappings.get(code, {})

        entry = {
            **existing,
            "name": name.strip(),
            "brand": brand or existing.get("brand"),
            "category": existing.get("category") if category is KEEP else category,
            "image": existing.get("image") if image is KEEP else image,
            # Food or not, as far as the databases are concerned.
            "kind": existing.get("kind") if kind is KEEP else kind,
            # Which kind of shop it is bought in.
            "department": (
                existing.get("department") if department is KEEP else department
            ),
            "source": source,
            "created": existing.get("created", now),
            "updated": now,
            "scan_count": existing.get("scan_count", 0),
        }
        _default_department(entry)
        self._mappings[code] = entry
        self._pending.pop(code, None)
        self._pending.pop(scanned, None)
        await self._async_save()
        return {"code": code, "codes": self.codes_for(code), **entry}

    async def async_create_local(
        self,
        name: str,
        *,
        brand: str | None = None,
        category: str | None = None,
        image: str | None = None,
        kind: str | None = None,
        department: str | None = None,
        source: str = SOURCE_MANUAL,
    ) -> dict[str, Any]:
        """Create a product that has no barcode, and return it.

        The key is its own, not a barcode; a real one can be attached later.
        """
        base = f"{LOCAL_PREFIX}{_slug(name)}"
        code = base
        suffix = 2
        while code in self._mappings:
            code = f"{base}-{suffix}"
            suffix += 1

        return await self.async_save_mapping(
            code,
            name,
            brand=brand,
            category=category,
            image=image,
            kind=kind,
            department=department,
            source=source,
        )

    def find_by_name(self, name: str) -> tuple[str, dict[str, Any]] | None:
        """Return the product with exactly this name, if there is one.

        Only an exact match counts - a near one would quietly attach the wrong
        product to the wrong line.
        """
        wanted = str(name or "").strip().casefold()
        if not wanted:
            return None
        for code, entry in self._mappings.items():
            if ALIAS_KEY in entry:
                continue
            if str(entry.get("name") or "").strip().casefold() == wanted:
                return code, entry
        return None

    async def async_set_name(self, code: str, name: str) -> bool:
        """Rename a product, leaving everything else about it alone.

        Unlike saving a mapping, this does not restamp where the product came
        from - a rename is not a new answer about what it is.
        """
        if (resolved := self.resolve(code)) is None:
            return False
        if not (name := str(name or "").strip()):
            return False

        primary, entry = resolved
        if entry.get("name") == name:
            return False

        entry["name"] = name
        entry["updated"] = dt_util.utcnow().isoformat()
        self._mappings[primary] = entry
        await self._async_save()
        return True

    async def async_set_department(self, code: str, department: str | None) -> bool:
        """Record which kind of shop a product is bought in."""
        if (resolved := self.resolve(code)) is None:
            return False
        primary, entry = resolved
        if entry.get("department") == department:
            return False

        entry["department"] = department
        self._mappings[primary] = entry
        await self._async_save()
        return True

    async def async_set_kind(self, code: str, kind: str | None) -> bool:
        """Record what a product turned out to be, leaving the rest alone.

        A product named by hand has no kind until something looks it up, and
        that lookup should not rewrite the name or the source.
        """
        if (resolved := self.resolve(code)) is None or not kind:
            return False
        primary, entry = resolved
        if entry.get("kind") == kind:
            return False

        entry["kind"] = kind
        _default_department(entry)
        self._mappings[primary] = entry
        await self._async_save()
        return True

    async def async_remove_mapping(self, code: str) -> list[str]:
        """Remove a product and every barcode of it.

        Returns the codes that were removed, so their photos and cached
        records can be cleaned up too.
        """
        scanned = normalize_code(code)
        removed: list[str] = []

        if (resolved := self.resolve(scanned)) is not None:
            for entry_code in self.codes_for(resolved[0]):
                self._mappings.pop(entry_code, None)
                self._pending.pop(entry_code, None)
                removed.append(entry_code)
        elif self._mappings.pop(scanned, None) is not None:
            removed.append(scanned)  # A dangling alias.

        if self._pending.pop(scanned, None) is not None and scanned not in removed:
            removed.append(scanned)

        if removed:
            await self._async_save()
        return removed

    async def async_add_alias(self, code: str, primary: str) -> str | None:
        """Attach a barcode to an existing product.

        When the barcode is itself a product, its own barcodes come along and
        its entry is dropped. Returns the product's first barcode, or None
        when the target does not exist.
        """
        code = normalize_code(code)
        if (resolved := self.resolve(primary)) is None:
            return None

        target = resolved[0]
        if code == target or not code:
            return target

        for other, entry in list(self._mappings.items()):
            if entry.get(ALIAS_KEY) == code:
                self._mappings[other] = {ALIAS_KEY: target}

        self._mappings[code] = {ALIAS_KEY: target}
        self._pending.pop(code, None)
        await self._async_save()
        return target

    async def async_remove_alias(self, code: str) -> bool:
        """Detach a barcode from its product, leaving the product alone."""
        code = normalize_code(code)
        if ALIAS_KEY not in (self._mappings.get(code) or {}):
            return False
        del self._mappings[code]
        await self._async_save()
        return True

    async def async_remove_pending(self, code: str) -> bool:
        """Drop a code from the pending list, leaving any mapping alone."""
        if self._pending.pop(normalize_code(code), None) is None:
            return False
        await self._async_save()
        return True

    async def async_record_scan(self, code: str) -> None:
        """Increase the scan counter of a known product."""
        if (resolved := self.resolve(code)) is None:
            return
        entry = resolved[1]
        entry["scan_count"] = entry.get("scan_count", 0) + 1
        entry["last_scanned"] = dt_util.utcnow().isoformat()
        self._async_save_later()

    async def async_add_pending(self, code: str, *, lookup_failed: bool = False) -> None:
        """Remember a code we could not identify so the card can ask for a name.

        `lookup_failed` says the databases could not be asked, rather than
        that they do not know it: such a code is asked about again later.
        """
        code = normalize_code(code)
        if self.resolve(code) is not None:
            return
        entry = self._pending.get(code, {"scan_count": 0})
        entry["scan_count"] = entry.get("scan_count", 0) + 1
        entry["last_scanned"] = dt_util.utcnow().isoformat()
        if lookup_failed:
            entry["lookup_failed"] = entry["last_scanned"]
        else:
            entry.pop("lookup_failed", None)
        self._pending[code] = entry
        self._async_save_later()

    def failed_lookups(self) -> list[str]:
        """Return the waiting codes the databases could not be asked about."""
        return [code for code, entry in self._pending.items() if entry.get("lookup_failed")]

    async def async_lookup_answered(self, code: str) -> None:
        """The databases were asked about a waiting code, and none knows it."""
        if (entry := self._pending.get(normalize_code(code))) is None:
            return
        if entry.pop("lookup_failed", None) is not None:
            self._async_save_later()

    def kind_due(self, code: str) -> bool:
        """Return whether a product without a kind is worth asking about now.

        One no database knew - typically named by hand - is asked again only
        after KIND_RECHECK_DAYS, not on every scan.
        """
        if (resolved := self.resolve(code)) is None:
            return False
        entry = resolved[1]
        if entry.get("kind"):
            return False
        checked = dt_util.parse_datetime(entry.get("kind_checked") or "")
        return checked is None or dt_util.utcnow() - checked > timedelta(
            days=KIND_RECHECK_DAYS
        )

    async def async_kind_unknown(self, code: str) -> None:
        """Remember that no database knew what a product is, and when."""
        if (resolved := self.resolve(code)) is None:
            return
        resolved[1]["kind_checked"] = dt_util.utcnow().isoformat()
        self._async_save_later()

    async def async_import(
        self, mappings: dict[str, Any], *, overwrite: bool = False
    ) -> int:
        """Import mappings from another source. Returns the number imported."""
        imported = 0
        now = dt_util.utcnow().isoformat()

        for raw_code, raw_value in mappings.items():
            code = normalize_code(raw_code)
            if not code:
                continue
            if code in self._mappings and not overwrite:
                continue

            if isinstance(raw_value, dict):
                name = raw_value.get("name") or raw_value.get("product")
                brand = raw_value.get("brand") or raw_value.get("brands")
                category = raw_value.get("category")
                image = raw_value.get("image")
            else:
                name = raw_value
                brand = category = image = None

            if not name:
                continue

            self._mappings[code] = {
                "name": str(name).strip(),
                "brand": brand,
                "category": category,
                "image": image,
                "source": SOURCE_IMPORT,
                "created": now,
                "updated": now,
                "scan_count": 0,
            }
            imported += 1

        if imported:
            await self._async_save()
        return imported


def _default_department(entry: dict[str, Any]) -> None:
    """Give a product the shop its database implies, when it has none.

    Only when nothing was chosen: a product moved to the butcher's by hand
    stays there however often it is looked up again.
    """
    if not entry.get("department") and entry.get("kind"):
        entry["department"] = KIND_DEPARTMENTS.get(entry["kind"])
