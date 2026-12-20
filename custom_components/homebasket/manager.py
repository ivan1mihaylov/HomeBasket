"""Core scan pipeline: barcode → product name → shopping list."""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from . import openfoodfacts
from .const import (
    CONF_ADD_UNKNOWN,
    CONF_EVENT_NAMES,
    CONF_LANGUAGE,
    CONF_LIST_ENTRY,
    CONF_TODO_ENTITY,
    CONF_USE_OPENFOODFACTS,
    DEFAULT_ADD_UNKNOWN,
    DEFAULT_EVENT_NAMES,
    DEFAULT_LANGUAGE,
    DEFAULT_USE_OPENFOODFACTS,
    EVENT_CODE_KEYS,
    EVENT_SCANNED,
    EVENT_UPDATED,
    LISTS_API,
    SIGNAL_UPDATED,
    KIND_DEPARTMENTS,
    KIND_SOURCES,
    SOURCE_OPENFOODFACTS,
    STATUS_KNOWN,
    STATUS_LOOKED_UP,
    STATUS_UNKNOWN,
)
from .details import DetailStore
from .images import ImageStore
from .store import MappingStore, is_local, normalize_code

_LOGGER = logging.getLogger(__name__)

# How many recent scans are kept for the card to show. They live here rather
# than in the card, so a scan made anywhere - the phone, a hardware scanner, a
# shopping list - shows up wherever someone is looking.
RECENT_LIMIT = 8

# Barcodes the databases could not be asked about are asked again this often,
# a few at a time, until the databases answer one way or the other.
RETRY_INTERVAL = timedelta(minutes=30)
RETRY_BATCH = 10

# After the databases fail to answer, lookups that only fill in a detail - what
# kind of thing an already named product is - wait this long, so that scanning
# with no internet does not wait for a timeout on every beep.
QUIET_AFTER_FAILURE = timedelta(minutes=10)


class HomeBasketManager:
    """Owns the mapping store and turns scanned codes into shopping list items."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        store: MappingStore,
        images: ImageStore,
        details: DetailStore,
    ) -> None:
        """Initialise the manager."""
        self.hass = hass
        self.entry = entry
        self.store = store
        self.images = images
        self.details = details
        self.last_scan: dict[str, Any] | None = None
        self.recent: list[dict[str, Any]] = []
        self._unsubscribes: list[Any] = []
        # How the databases have been answering, for diagnostics.
        self.lookups: dict[str, Any] = {
            "last_answer": None,
            "last_failure": None,
            "last_error": None,
        }

    # ------------------------------------------------------------------
    # Options
    # ------------------------------------------------------------------
    def _option(self, key: str, default: Any) -> Any:
        return self.entry.options.get(key, self.entry.data.get(key, default))

    @property
    def todo_entity(self) -> str | None:
        """Return the to-do list scanned products are added to."""
        return self._option(CONF_TODO_ENTITY, None)

    @property
    def use_openfoodfacts(self) -> bool:
        """Return whether unknown codes are looked up online."""
        return self._option(CONF_USE_OPENFOODFACTS, DEFAULT_USE_OPENFOODFACTS)

    @property
    def add_unknown(self) -> bool:
        """Return whether unidentified codes are added to the list as-is."""
        return self._option(CONF_ADD_UNKNOWN, DEFAULT_ADD_UNKNOWN)

    @property
    def language(self) -> str:
        """Return the preferred product name language."""
        return self._option(CONF_LANGUAGE, DEFAULT_LANGUAGE)

    @property
    def event_names(self) -> list[str]:
        """Return the bus events an external scanner may fire."""
        names = self._option(CONF_EVENT_NAMES, DEFAULT_EVENT_NAMES)
        if isinstance(names, str):
            names = [part.strip() for part in names.split(",")]
        return [name for name in names if name]

    # ------------------------------------------------------------------
    # Setup / teardown
    # ------------------------------------------------------------------
    async def async_setup(self) -> None:
        """Start listening for scan events from external scanners."""
        for event_name in self.event_names:
            self._unsubscribes.append(
                self.hass.bus.async_listen(event_name, self._async_handle_event)
            )
            _LOGGER.debug("HomeBasket listening for '%s' events", event_name)
        self._unsubscribes.append(
            async_track_time_interval(
                self.hass, self._async_retry_lookups, RETRY_INTERVAL
            )
        )

    async def async_unload(self) -> None:
        """Stop listening."""
        while self._unsubscribes:
            self._unsubscribes.pop()()
        await self.store.async_flush()

    async def _async_handle_event(self, event: Event) -> None:
        """Handle a scan event fired by an external barcode scanner."""
        data = event.data or {}
        code = next(
            (
                normalize_code(data[key])
                for key in EVENT_CODE_KEYS
                if data.get(key) not in (None, "")
            ),
            "",
        )
        if not code:
            _LOGGER.debug("Ignoring '%s' event without a code: %s", event.event_type, data)
            return
        await self.async_handle_code(code, source=event.event_type)

    # ------------------------------------------------------------------
    # Scan pipeline
    # ------------------------------------------------------------------
    async def async_handle_code(
        self,
        code: str,
        *,
        add_to_list: bool = True,
        source: str = "manual",
    ) -> dict[str, Any]:
        """Resolve a code to a product and optionally put it on the list.

        Known code            → name from the local dictionary
        Unknown code          → Open Food Facts, remembered for next time
        Still unknown         → kept as pending so the card can ask for a name
        """
        code = normalize_code(code)
        result: dict[str, Any] = {
            "code": code,
            "product_code": code,
            "name": None,
            "brand": None,
            "category": None,
            "image": None,
            "kind": None,
            "status": STATUS_UNKNOWN,
            "added": False,
            "already_on_list": False,
            "increased": False,
            "quantity": None,
            "list": None,
            # The databases could not be asked; the code is asked about again.
            "lookup_failed": False,
            "source": source,
            "timestamp": dt_util.utcnow().isoformat(),
        }

        if not code:
            return result

        if (resolved := self.store.resolve(code)) is not None:
            primary, mapping = resolved
            kind = await self.async_kind_of(primary)
            result.update(
                product_code=primary,
                name=mapping.get("name"),
                brand=mapping.get("brand"),
                category=mapping.get("category"),
                image=mapping.get("image"),
                kind=kind,
                status=STATUS_KNOWN,
            )
            await self.store.async_record_scan(code)
        elif self.use_openfoodfacts:
            product, failed = await self.async_lookup_code(code)
            result["lookup_failed"] = failed
            if product is not None:
                await self._async_save_found(code, product)
                await self.store.async_record_scan(code)
                result.update(
                    name=product["label"],
                    brand=product.get("brand"),
                    category=product.get("category"),
                    image=product.get("image"),
                    kind=product.get("kind"),
                    status=STATUS_LOOKED_UP,
                )

        if result["status"] == STATUS_UNKNOWN:
            await self.store.async_add_pending(
                code, lookup_failed=bool(result.get("lookup_failed"))
            )
            if self.add_unknown:
                result["name"] = code

        if add_to_list and result["name"]:
            result.update(
                await self.async_add_to_list(
                    result["name"], code=result["product_code"], kind=result["kind"]
                )
            )

        self.last_scan = result
        self.remember_scan(result)
        self.hass.bus.async_fire(EVENT_SCANNED, result)
        self.async_notify_updated()
        return result

    @property
    def lists_api(self) -> Any | None:
        """Return HomeBasket Lists' API object, when that is installed."""
        return self.hass.data.get(LISTS_API)

    @property
    def list_entry(self) -> str | None:
        """Return which HomeBasket Lists list scans go on, when one was chosen."""
        return self._option(CONF_LIST_ENTRY, None) or None

    def remember_scan(self, result: dict[str, Any]) -> None:
        """Put a scan at the front of the recent list, once per barcode."""
        code = result.get("code")
        self.recent = [
            result,
            *(item for item in self.recent if item.get("code") != code),
        ][:RECENT_LIMIT]

    async def async_forget_scan(self, code: str) -> bool:
        """Drop one scan from the recent list. The product itself stays."""
        code = normalize_code(code)
        kept = [item for item in self.recent if item.get("code") != code]
        if len(kept) == len(self.recent):
            return False

        self.recent = kept
        self.async_notify_updated()
        return True

    async def async_kind_of(self, code: str) -> str | None:
        """Return what a barcode turned out to be, or None for a stranger.

        The kind is the database that knew the barcode: Open Food Facts means
        a grocery, Open Pet Food Facts what the cat eats, Open Beauty Facts a
        cosmetic, Open Products Facts a thing. A product saved before
        HomeBasket told one from the other has none, so it is looked up once
        and keeps the answer.
        """
        if (resolved := self.store.resolve(code)) is None:
            return None

        primary, mapping = resolved
        kind = mapping.get("kind")
        if (
            kind is None
            and self.use_openfoodfacts
            and not self._quiet()
            and self.store.kind_due(primary)
        ):
            details, failed = await self.async_lookup_code(primary)
            if details is not None:
                kind = details.get("kind")
            elif not failed:
                await self.store.async_kind_unknown(primary)
        return kind

    async def async_add_to_list(
        self, name: str, *, code: str | None = None, kind: str | None = None
    ) -> dict[str, Any]:
        """Put a product on the shopping list.

        HomeBasket Lists gets it when that integration is installed and there
        is a list to put it on - and a second scan of the same thing there
        means two of it, not two lines saying it. Without HomeBasket Lists,
        the configured to-do entity gets a line, the way it always has.

        Returns what happened: `added` for a new line, `increased` when the
        count went up, `already_on_list` when it was there and nothing needed
        doing.
        """
        # However this product got here - a scan, the card's basket button, a
        # product just named by hand - it goes on the list as what the
        # database that knew its barcode says it is.
        if kind is None and code:
            kind = await self.async_kind_of(code)

        shop = self.department_of(code) if code else None
        if (
            outcome := await self._async_add_to_lists(name, code, kind, shop)
        ) is not None:
            return outcome
        return await self._async_add_to_todo(name)

    def department_of(self, code: str) -> str | None:
        """Return which kind of shop a product is bought in.

        The product's own answer when it has one, and otherwise the shop its
        database implies - Open Pet Food Facts means the pet shop, the rest of
        them a supermarket until someone says otherwise.
        """
        if (resolved := self.store.resolve(code)) is None:
            return None
        _, mapping = resolved
        return mapping.get("department") or KIND_DEPARTMENTS.get(mapping.get("kind"))

    async def _async_add_to_lists(
        self,
        name: str,
        code: str | None,
        kind: str | None = None,
        department: str | None = None,
    ) -> dict[str, Any] | None:
        """Put a product on a HomeBasket Lists list, if there is one.

        Returns None when that integration is absent, too old to be written
        to, or has no list this could mean - so the caller falls back.
        """
        api = self.lists_api
        if api is None or not hasattr(api, "async_add_item"):
            return None

        try:
            result = await api.async_add_item(
                name,
                entry_id=self.list_entry,
                quantity=1,
                product_code=code,
                # A grocery lands on the list as a grocery; a thing as a thing.
                type=kind,
                # And in the aisle of the shop it is bought in.
                department=department,
            )
        except Exception:  # noqa: BLE001 - fall back to the to-do list
            _LOGGER.exception("HomeBasket Lists would not take '%s'", name)
            return None

        if result is None:
            # No list of that id, or several lists and none chosen.
            return None

        # The list says what it did with it: a new line, one more of what was
        # already there, or nothing because it keeps what it has.
        outcome = result.get("outcome") or (
            "counted" if result.get("increased") else "added"
        )
        return {
            "added": outcome == "added",
            "increased": outcome == "counted",
            "already_on_list": outcome == "kept",
            "quantity": (result.get("item") or {}).get("quantity"),
            "list": result.get("list"),
        }

    async def _async_add_to_todo(self, name: str) -> dict[str, Any]:
        """Add a line to the configured to-do entity."""
        nothing = {
            "added": False,
            "increased": False,
            "already_on_list": False,
            "quantity": None,
            "list": None,
        }

        entity_id = self.todo_entity
        if not entity_id:
            _LOGGER.warning("No shopping list configured, '%s' was not added", name)
            return nothing

        if name.casefold() in {item.casefold() for item in await self.async_list_items()}:
            return {**nothing, "already_on_list": True, "list": entity_id}

        try:
            await self.hass.services.async_call(
                "todo",
                "add_item",
                {"item": name},
                target={"entity_id": entity_id},
                blocking=True,
            )
        except Exception:  # noqa: BLE001 - surfaced to the user, never fatal
            _LOGGER.exception("Failed to add '%s' to %s", name, entity_id)
            return nothing
        return {**nothing, "added": True, "list": entity_id}

    async def async_list_items(self) -> list[str]:
        """Return the open items on the configured to-do list."""
        entity_id = self.todo_entity
        if not entity_id:
            return []

        try:
            response = await self.hass.services.async_call(
                "todo",
                "get_items",
                {"status": ["needs_action"]},
                target={"entity_id": entity_id},
                blocking=True,
                return_response=True,
            )
        except Exception:  # noqa: BLE001 - an empty list is a safe fallback
            _LOGGER.exception("Failed to read the items of %s", entity_id)
            return []

        items = (response or {}).get(entity_id, {}).get("items", [])
        return [item["summary"] for item in items if item.get("summary")]

    async def async_fetch_details(self, code: str) -> dict[str, Any] | None:
        """Ask the databases about a code and cache what comes back.

        A product that has been looked up before says which database knew it,
        so a re-lookup goes straight there instead of asking both again.
        """
        if is_local(code):
            # Not a barcode: a product a shopping list configured, which no
            # database has ever heard of. Asking would be asking about nothing.
            return None

        return (await self.async_lookup_code(code))[0]

    async def async_lookup_code(self, code: str) -> tuple[dict[str, Any] | None, bool]:
        """Ask the databases about a code: (what they know, whether one failed).

        The second value is True when no database knew the code and one of them
        could not be asked - so "not found" may only mean "not found yet".
        """
        if is_local(code):
            return None, False

        known = (self.store.get(code) or {}).get("kind")
        try:
            details = await openfoodfacts.async_fetch(
                self.hass, code, self.language, kind=known
            )
        except openfoodfacts.LookupFailed as err:
            self.lookups["last_failure"] = dt_util.utcnow().isoformat()
            self.lookups["last_error"] = str(err)
            return None, True

        self.lookups["last_answer"] = dt_util.utcnow().isoformat()
        if details is not None:
            await self.details.async_set(code, details)
            # A product named by hand learns what it is the first time it is
            # looked up.
            await self.store.async_set_kind(code, details.get("kind"))
        return details, False

    def _quiet(self) -> bool:
        """Return whether the databases failed so recently that a detail can wait."""
        failed = dt_util.parse_datetime(self.lookups["last_failure"] or "")
        answered = dt_util.parse_datetime(self.lookups["last_answer"] or "")
        if failed is None or (answered is not None and answered > failed):
            return False
        return dt_util.utcnow() - failed < QUIET_AFTER_FAILURE

    async def _async_save_found(self, code: str, product: dict[str, Any]) -> None:
        """Save what the databases know about a barcode as a product."""
        await self.store.async_save_mapping(
            code,
            product["label"],
            brand=product.get("brand"),
            category=product.get("category"),
            image=product.get("image"),
            kind=product.get("kind"),
            source=KIND_SOURCES.get(product.get("kind"), SOURCE_OPENFOODFACTS),
        )

    async def _async_retry_lookups(self, _now: Any = None) -> None:
        """Ask again about barcodes the databases could not be asked about.

        One that is found becomes a product, as if it had been found when it
        was scanned; one that nobody knows stays waiting for a name.
        """
        if not self.use_openfoodfacts:
            return
        changed = False
        for code in self.store.failed_lookups()[:RETRY_BATCH]:
            product, failed = await self.async_lookup_code(code)
            if failed:
                # Still down: the rest would only wait for the same timeouts.
                break
            if product is not None:
                await self._async_save_found(code, product)
                _LOGGER.info("%s is %s after all", code, product["label"])
            else:
                await self.store.async_lookup_answered(code)
            changed = True
        if changed:
            self.async_notify_updated()

    async def async_set_photo(self, code: str, photo: str | None) -> None:
        """Store or clear the picture someone took of a product."""
        if photo:
            await self.images.async_set(code, photo)
        else:
            await self.images.async_delete(code)

    async def async_forget(self, code: str) -> bool:
        """Remove a product, its other barcodes, its photo and its records."""
        removed = await self.store.async_remove_mapping(code)
        for entry_code in removed:
            await self.images.async_delete(entry_code)
            await self.details.async_delete(entry_code)
        return bool(removed)

    async def async_link_code(self, code: str, primary: str) -> str | None:
        """Attach a barcode to an existing product.

        A photo taken for the barcode is kept when the product has none, so
        linking never silently loses a picture.
        """
        code = normalize_code(code)
        target = await self.store.async_add_alias(code, primary)
        if target is None:
            return None

        if code != target and self.images.has(code):
            if not self.images.has(target) and (
                photo := await self.images.async_get(code)
            ):
                await self.images.async_set(target, photo)
            await self.images.async_delete(code)
        return target

    @callback
    def async_notify_updated(self) -> None:
        """Tell entities and the dashboard card that something changed."""
        async_dispatcher_send(self.hass, SIGNAL_UPDATED)
        self.hass.bus.async_fire(EVENT_UPDATED, {})
