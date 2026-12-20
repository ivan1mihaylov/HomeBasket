"""Checks what a scan does when the product databases are down or know nothing.

    python3 tests/test_offline.py

A product named by hand is asked about once and then left alone for a month;
a barcode the databases could not be asked about waits, and is asked about
again by itself; scan counters are written a little later, not on every beep.
"""

from __future__ import annotations

import asyncio
import datetime
import sys
import types
from pathlib import Path

# --- Home Assistant stubs, before importing the integration ----------------
for name in (
    "homeassistant",
    "homeassistant.core",
    "homeassistant.helpers",
    "homeassistant.helpers.aiohttp_client",
    "homeassistant.helpers.dispatcher",
    "homeassistant.helpers.event",
    "homeassistant.helpers.storage",
    "homeassistant.config_entries",
    "homeassistant.util",
):
    sys.modules.setdefault(name, types.ModuleType(name))

aiohttp = types.ModuleType("aiohttp")
aiohttp.ClientError = type("ClientError", (Exception,), {})
aiohttp.ClientSession = object
aiohttp.ClientTimeout = lambda **kwargs: None
sys.modules["aiohttp"] = aiohttp

CLOCK = {"now": datetime.datetime(2026, 12, 1, tzinfo=datetime.timezone.utc)}

sys.modules["homeassistant.core"].HomeAssistant = object
sys.modules["homeassistant.core"].Event = object
sys.modules["homeassistant.core"].callback = lambda func: func
sys.modules["homeassistant.config_entries"].ConfigEntry = object
sys.modules["homeassistant.helpers.dispatcher"].async_dispatcher_send = lambda *a, **k: None
INTERVALS: list = []
sys.modules["homeassistant.helpers.event"].async_track_time_interval = (
    lambda hass, action, interval: INTERVALS.append((action, interval)) or (lambda: None)
)
sys.modules["homeassistant.util"].dt = types.SimpleNamespace(
    utcnow=lambda: CLOCK["now"],
    parse_datetime=lambda value: datetime.datetime.fromisoformat(value) if value else None,
)

SAVES = {"now": 0, "later": 0}


class _Store:
    def __init__(self, *args, **kwargs) -> None:
        self.data = None

    async def async_load(self):
        return self.data

    async def async_save(self, data) -> None:
        SAVES["now"] += 1
        self.data = data

    def async_delay_save(self, data_func, delay=0) -> None:
        # Like Home Assistant: the data is read when the timer fires, not now.
        SAVES["later"] += 1
        self.waiting = data_func

    def fire(self) -> None:
        """The delay has passed."""
        if getattr(self, "waiting", None):
            self.data, self.waiting = self.waiting(), None


sys.modules["homeassistant.helpers.storage"].Store = _Store

# What the databases answer: a payload per host, or DOWN for no answer.
DOWN = "down"
ANSWERS: dict[str, object] = {}
ASKED: list[str] = []
NOTHING = {"status": 0}


class FakeResponse:
    status = 200

    def __init__(self, payload) -> None:
        self.payload = payload

    def raise_for_status(self) -> None:
        pass

    async def json(self, content_type=None):
        return self.payload


class FakeSession:
    async def get(self, url, **kwargs):
        host = url.split("//", 1)[1].split("/", 1)[0]
        ASKED.append(host)
        answer = ANSWERS.get(host, NOTHING)
        if answer == DOWN:
            raise aiohttp.ClientError("Cannot connect to host")
        return FakeResponse(answer)


sys.modules["homeassistant.helpers.aiohttp_client"].async_get_clientsession = (
    lambda hass: FakeSession()
)

_COMPONENT = Path(__file__).resolve().parent.parent / "custom_components" / "homebasket"
_package = types.ModuleType("homebasket")
_package.__path__ = [str(_COMPONENT)]
sys.modules["homebasket"] = _package

from homebasket.manager import HomeBasketManager  # noqa: E402
from homebasket.store import MappingStore  # noqa: E402

FOOD_HOST = "world.openfoodfacts.org"
HOSTS = [
    FOOD_HOST,
    "world.openbeautyfacts.org",
    "world.openpetfoodfacts.org",
    "world.openproductsfacts.org",
]
MILK = {"status": 1, "product": {"product_name": "Fresh milk", "brands": "Vereya"}}


class FakeBus:
    def async_fire(self, *args, **kwargs) -> None:
        pass

    def async_listen(self, *args, **kwargs):
        return lambda: None


class FakeEntry:
    entry_id = "entry"
    title = "HomeBasket"
    data: dict = {}

    def __init__(self, **options) -> None:
        self.options = {"use_openfoodfacts": True, **options}


class FakeDetails:
    async def async_set(self, code, details) -> None:
        pass


def check(label: str, actual, expected) -> None:
    if actual != expected:
        raise AssertionError(f"{label}: got {actual!r}, expected {expected!r}")
    print(f"  ok  {label}")


def answers(**by_host) -> None:
    ANSWERS.clear()
    ANSWERS.update(by_host)
    ASKED.clear()


def later(**delta) -> None:
    CLOCK["now"] += datetime.timedelta(**delta)


async def make() -> HomeBasketManager:
    hass = types.SimpleNamespace(bus=FakeBus(), data={})
    store = MappingStore(hass)
    await store.async_load()
    images = types.SimpleNamespace(has=lambda code: False, _known=set())
    manager = HomeBasketManager(hass, FakeEntry(), store, images, FakeDetails())
    await manager.async_setup()
    return manager


async def main() -> None:
    # --- a product named by hand, which no database knows --------------------
    m = await make()
    await m.store.async_save_mapping("4801234567890", "Домашен мед")

    answers()
    scanned = await m.async_handle_code("4801234567890", add_to_list=False)
    check("a product named by hand is recognised", scanned["status"], "known")
    check("...the databases are asked once what it is", ASKED, HOSTS)

    answers()
    await m.async_handle_code("4801234567890", add_to_list=False)
    await m.async_handle_code("4801234567890", add_to_list=False)
    check("...and not on the next scans", ASKED, [])

    later(days=31)
    answers(**{FOOD_HOST: MILK})
    scanned = await m.async_handle_code("4801234567890", add_to_list=False)
    check("...a month on they are asked again", ASKED, HOSTS)
    check("...and a database that has learnt it since says what it is", scanned["kind"], "food")
    check("...which is kept", m.store.get("4801234567890")["kind"], "food")

    # --- the databases do not answer -----------------------------------------
    m = await make()
    answers(**{FOOD_HOST: DOWN})
    scanned = await m.async_handle_code("3800000000017", add_to_list=False)
    check("an unknown barcode while a database is down stays unknown", scanned["status"], "unknown")
    check("...and the scan says the lookup failed", scanned["lookup_failed"], True)
    check(
        "...so the waiting code is marked to be asked about again",
        bool(m.store.pending["3800000000017"].get("lookup_failed")),
        True,
    )
    check("...which the diagnostics can see", m.lookups["last_error"].startswith(FOOD_HOST), True)

    answers()
    scanned = await m.async_handle_code("3800000000024", add_to_list=False)
    check("a barcode nobody knows is not marked as failed", scanned["lookup_failed"], False)
    check("...it simply waits for a name", m.store.pending["3800000000024"].get("lookup_failed"), None)

    # A product named by hand is not asked about while the databases are down.
    await m.store.async_save_mapping("4800000000016", "Сирене от село")
    answers(**{FOOD_HOST: DOWN})
    await m.async_handle_code("4800000000013", add_to_list=False)  # fails again
    answers()
    await m.async_handle_code("4800000000016", add_to_list=False)
    check("right after a failure, a detail like the kind is not asked for", ASKED, [])
    later(minutes=11)
    answers()
    await m.async_handle_code("4800000000016", add_to_list=False)
    check("...ten minutes on it is", ASKED, HOSTS)

    # --- asking again by itself ----------------------------------------------
    m = await make()
    retry, interval = INTERVALS[-1]
    check("a retry is scheduled", interval, datetime.timedelta(minutes=30))

    answers(**{FOOD_HOST: DOWN})
    await m.async_handle_code("3800000000031", add_to_list=False)
    await m.async_handle_code("3800000000048", add_to_list=False)
    check("two codes wait to be asked about again", sorted(m.store.failed_lookups()), ["3800000000031", "3800000000048"])

    answers(**{FOOD_HOST: DOWN})
    await retry()
    check("while the database is still down, the retry stops at the first", ASKED, HOSTS)
    check("...and both keep waiting", len(m.store.failed_lookups()), 2)

    answers(**{FOOD_HOST: MILK})
    await retry()
    check("once it answers, the codes it knows become products", m.store.get("3800000000031")["name"], "Vereya Fresh milk")
    check("...and leave the waiting list", "3800000000031" in m.store.pending, False)
    check("...as if found when scanned", m.store.get("3800000000031")["source"], "openfoodfacts")

    m = await make()
    retry = INTERVALS[-1][0]
    answers(**{FOOD_HOST: DOWN})
    await m.async_handle_code("3800000000055", add_to_list=False)
    answers()
    await retry()
    check("one nobody knows keeps waiting for a name", "3800000000055" in m.store.pending, True)
    check("...but is not asked about again", m.store.failed_lookups(), [])

    # --- writing to disk -----------------------------------------------------
    m = await make()
    await m.store.async_save_mapping("4800000000023", "Хляб")
    SAVES.update(now=0, later=0)
    answers()
    for _ in range(5):
        await m.async_handle_code("4800000000023", add_to_list=False)
    check("five scans of a known product do not rewrite the dictionary at once", SAVES["now"], 0)
    check("...the counters are written later", SAVES["later"] > 0, True)
    check("...and still counted", m.store.get("4800000000023")["scan_count"], 5)
    await m.async_unload()
    written = m.store._store.data["mappings"]  # noqa: SLF001
    check("unloading writes what was waiting, so a reload does not lose it", SAVES["now"], 1)
    check("...counters included", [v.get("scan_count") for v in written.values()], [5])
    await m.async_unload()
    check("...and writes nothing when nothing waits", SAVES["now"], 1)
    await m.async_handle_code("4800000000023", add_to_list=False)
    m.store._store.fire()  # noqa: SLF001
    await m.async_unload()
    check("...nor once the delayed write has landed", SAVES["now"], 1)

    # --- diagnostics ---------------------------------------------------------
    from homebasket import diagnostics
    from homebasket.const import DOMAIN

    m.hass.data[DOMAIN] = {"entry": m}
    report = await diagnostics.async_get_config_entry_diagnostics(m.hass, m.entry)
    check("diagnostics count the products", report["products"]["count"], 1)
    check("...without their names", "Хляб" in repr(report), False)
    check("...and show the last scans", report["recent_scans"][0]["code"], "4800000000023")
    check("...and whether HomeBasket Lists is there", report["homebasket_lists"], None)

    print("\nall offline checks passed")


if __name__ == "__main__":
    asyncio.run(main())
