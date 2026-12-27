"""Verbindung zu LISA (Gebäudepläne): das gewählte Gebäude ist der Grundriss dieses Home Assistants.

LISA verwaltet mehrere Gebäude. In den Optionen wird eines davon ausgewählt; sein Plan landet als Hauptplan in Home Twin
(jede Übernahme ist eine Revision und lässt sich zurückholen). Richtung:
  both       Änderungen gehen in beide Richtungen
  from_lisa  LISA führt, Änderungen in Home Assistant werden beim nächsten Abgleich überschrieben
  to_lisa    Home Assistant führt, LISA bekommt jede Änderung
Beide Seiten zählen Revisionen. Haben sich beide seit dem letzten Abgleich geändert, wird nichts überschrieben: Home Twin
meldet das unter „Reparaturen“, entschieden wird in den Optionen („LISA abgleichen“).
Dazu liefert LISA die auf dem Plan platzierten Netzwerkgeräte (aus NINA/DORA) je Etage.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import aiohttp

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DEFAULT_PLAN_ID, DOMAIN
from .db import ConflictError

_LOGGER = logging.getLogger(__package__)

CONF_LISA = "lisa"
WAYS = ("both", "from_lisa", "to_lisa")
POLL_S = 60
PUSH_DELAY_S = 3
SIGNAL_LISA = f"{DOMAIN}_lisa"
STORE_KEY = f"{DOMAIN}.lisa"
ISSUE = "lisa_conflict"


class LisaError(Exception):
    """key = Fehlerschlüssel der Übersetzungen, text = Einzelheiten"""

    def __init__(self, key: str, text: str = "") -> None:
        super().__init__(text or key)
        self.key, self.text = key, text


def clean_url(url: str) -> str:
    url = (url or "").strip().rstrip("/")
    if url and "://" not in url:
        url = "http://" + url
    return url if url.startswith(("http://", "https://")) else ""


async def async_call(hass: HomeAssistant, conf: dict, method: str, path: str, body: Any = None, params: dict | None = None) -> dict:
    """ein Aufruf der LISA-API; der Schlüssel steht nie in Fehlertexten"""
    headers = {"Authorization": f"Bearer {conf['key']}", "X-LI": "1"}
    session = async_get_clientsession(hass, verify_ssl=conf.get("verify", True))
    try:
        async with session.request(method, conf["url"] + path, json=body, params=params, headers=headers, allow_redirects=False,
                                   timeout=aiohttp.ClientTimeout(total=60, connect=10)) as resp:
            if resp.status in (401, 403):
                raise LisaError("lisa_denied", f"HTTP {resp.status}")
            if resp.status == 409:
                raise LisaError("lisa_conflict")
            if resp.status == 404:
                raise LisaError("lisa_missing", path)
            if resp.status != 200:
                raise LisaError("lisa_failed", f"HTTP {resp.status}")
            data = await resp.json(content_type=None)
    except (aiohttp.ClientError, TimeoutError, OSError) as err:
        raise LisaError("lisa_unreachable", type(err).__name__) from err
    except ValueError as err:
        raise LisaError("lisa_no_lisa") from err
    if not isinstance(data, dict):
        raise LisaError("lisa_no_lisa")
    return data


async def async_buildings(hass: HomeAssistant, conf: dict) -> tuple[dict, list[dict]]:
    """(Auskunft, Gebäude) – eigene Gebäude stehen vorn"""
    info = await async_call(hass, conf, "GET", "/api/v1/info")
    if info.get("product") != "LISA":
        raise LisaError("lisa_no_lisa")
    if "home-twin" not in (info.get("features") or []):
        raise LisaError("lisa_too_old", str(info.get("version") or ""))
    return info, (await async_call(hass, conf, "GET", "/api/v1/buildings")).get("buildings") or []


def make_conf(cur: dict, url: str, key: str, verify: bool) -> dict:
    """Zugang prüfen; ohne neuen Schlüssel gilt der gespeicherte – aber nur für dieselbe Adresse"""
    url = clean_url(url)
    if not url:
        raise LisaError("lisa_url")
    key = (key or "").strip() or (cur.get("key") if url == cur.get("url") else "")
    if not key:
        raise LisaError("lisa_key")
    return {"url": url, "key": key, "verify": bool(verify)}


def choose(conf: dict, buildings: list[dict], can_write: bool, building: str, way: str, start: str) -> dict:
    """fertige Einstellung für das ausgewählte Gebäude"""
    b = next((x for x in buildings if x["uuid"] == building), None)
    if b is None:
        raise LisaError("lisa_missing")
    if way != "from_lisa" and not can_write:
        raise LisaError("lisa_read_only")
    if start == "ha" and way == "from_lisa":
        raise LisaError("lisa_start")
    return {**conf, "building": b["uuid"], "name": b.get("name") or "", "way": way, "start": start}


async def async_apply(hass: HomeAssistant, mgr: Any, conf: dict | None) -> None:
    """Verbindung im laufenden Betrieb wechseln (ohne Home Twin neu zu laden)"""
    if mgr.lisa is not None:
        mgr.lisa.async_stop()
        mgr.lisa = None
    if conf and conf.get("building"):
        mgr.lisa = LisaLink(hass, mgr, dict(conf))
        await mgr.lisa.async_start()
    async_dispatcher_send(hass, SIGNAL_LISA)


class LisaLink:
    """Abgleich des Hauptplans mit einem LISA-Gebäude"""

    def __init__(self, hass: HomeAssistant, mgr: Any, conf: dict) -> None:
        self.hass, self.mgr, self.conf = hass, mgr, conf
        self.store: Store = Store(hass, 1, STORE_KEY)
        self.state: dict = {}
        self.network: dict[str, list[dict]] = {}
        self.error: str | None = None
        self.conflict = False
        self.last_ok: str | None = None
        self._lock = asyncio.Lock()
        self._unsubs: list[Callable[[], None]] = []
        self._delayed: Callable[[], None] | None = None
        self._warned = False

    # ------------------------------------------------------------ Lebenszyklus
    async def async_start(self) -> None:
        saved = await self.store.async_load() or {}
        # gilt nur für genau dieses Gebäude in genau dieser LISA
        self.state = saved if saved.get("building") == self.conf["building"] and saved.get("url") == self.conf["url"] else {}

        async def tick(_now: Any = None) -> None:
            await self.async_sync()

        self._unsubs.append(async_at_started(self.hass, tick))
        self._unsubs.append(async_track_time_interval(self.hass, tick, timedelta(seconds=POLL_S), name="home_twin lisa"))
        self._unsubs.append(self.mgr.async_subscribe(DEFAULT_PLAN_ID, self._plan_changed))

    @callback
    def async_stop(self) -> None:
        for u in self._unsubs:
            u()
        self._unsubs.clear()
        if self._delayed:
            self._delayed()
            self._delayed = None
        ir.async_delete_issue(self.hass, DOMAIN, ISSUE)

    @callback
    def _plan_changed(self, snap: dict) -> None:
        """in Home Assistant gespeichert → bald nach LISA (kurz warten: der Editor speichert oft mehrmals)"""
        if snap.get("revision") == self.state.get("revision"):
            return
        if self._delayed:
            self._delayed()

        async def later(_now: Any) -> None:
            self._delayed = None
            await self.async_sync()

        self._delayed = async_call_later(self.hass, PUSH_DELAY_S, later)

    # ------------------------------------------------------------ Abgleich
    @property
    def _path(self) -> str:
        return f"/api/v1/buildings/{self.conf['building']}/home-twin"

    async def async_sync(self, prefer: str | None = None) -> None:
        """prefer = "lisa" | "ha": Entscheidung bei Änderungen auf beiden Seiten"""
        async with self._lock:
            before = self.status()
            try:
                await self._sync(prefer)
                self.error, self.last_ok, self._warned = None, dt_util.utcnow().isoformat(), False
            except LisaError as err:
                if err.key == "lisa_conflict":
                    self._set_conflict(True)
                    self.error = None
                else:
                    self.error = f"{err.key}: {err.text}" if err.text else err.key
                    if not self._warned:
                        _LOGGER.warning("Home Twin: Abgleich mit LISA nicht möglich (%s)", self.error)
                        self._warned = True
            except ConflictError:
                _LOGGER.debug("Home Twin: Plan wurde während des Abgleichs gespeichert – nächster Versuch folgt")
            except Exception as err:  # noqa: BLE001 - z. B. Datenbank weg; der Takt versucht es wieder
                self.error = type(err).__name__
                if not self._warned:
                    _LOGGER.warning("Home Twin: Abgleich mit LISA fehlgeschlagen (%s: %s)", type(err).__name__, err)
                    self._warned = True
            if {**self.status(), "last_ok": None} != {**before, "last_ok": None}:
                async_dispatcher_send(self.hass, SIGNAL_LISA)

    async def _sync(self, prefer: str | None) -> None:
        if not self.mgr.db_ok:
            raise LisaError("lisa_no_db")
        way = self.conf.get("way") or "both"
        snap = self.mgr.snapshot(DEFAULT_PLAN_ID)
        local, plan = snap["revision"], snap["plan"]
        first = "rev" not in self.state
        if first and not prefer:
            prefer = self.conf.get("start") or "lisa"
        res = await async_call(self.hass, self.conf, "GET", self._path, params={"rev": str(self.state.get("rev", -1))})
        self.network = res.get("network") or {}
        remote_new = not res.get("unchanged")
        local_new = bool(plan) and local != self.state.get("revision")
        if first and not plan:
            prefer = "lisa"

        if prefer is None and remote_new and local_new:
            if way == "both":
                raise LisaError("lisa_conflict")
            prefer = "lisa" if way == "from_lisa" else "ha"
        if prefer == "ha" or (prefer is None and local_new and way != "from_lisa"):
            await self._push(plan, local, res.get("rev"), force=prefer == "ha")
        elif prefer == "lisa" or (prefer is None and (remote_new and way != "to_lisa" or local_new and way == "from_lisa")):
            if not remote_new:         # LISA führt, hier wurde geändert: ganzen Plan noch einmal holen
                res = await async_call(self.hass, self.conf, "GET", self._path)
            await self._pull(res, local)
        elif remote_new:               # Home Assistant führt: LISA-Stand nur merken
            await self._remember(res["rev"], local)
        self._set_conflict(False)

    async def _pull(self, res: dict, local: int) -> None:
        plan = res.get("plan")
        if not isinstance(plan, dict) or not plan.get("floors"):
            raise LisaError("lisa_empty")
        saved = await self.mgr.async_save(DEFAULT_PLAN_ID, plan, base_revision=local, user_name="LISA",
                                          note=f"Aus LISA: {res.get('name') or self.conf.get('name') or ''}"[:200])
        await self._remember(res["rev"], saved["revision"])
        _LOGGER.info("Home Twin: Plan aus LISA übernommen (LISA %s → Revision %s)", res["rev"], saved["revision"])
        try:
            ack = await async_call(self.hass, self.conf, "POST", self._path + "/ack", {"rev": res["rev"], "revision": saved["revision"]})
            if not ack.get("ok"):
                _LOGGER.debug("Home Twin: LISA hat sich während der Übernahme geändert – folgt beim nächsten Abgleich")
        except LisaError as err:       # Schlüssel nur zum Lesen: dann eben ohne Bestätigung
            if err.key != "lisa_denied" or self.conf.get("way") != "from_lisa":
                raise

    async def _push(self, plan: dict | None, local: int, rev: int | None, force: bool) -> None:
        if not plan:
            return
        ans = await async_call(self.hass, self.conf, "PUT", self._path,
                               {"plan": plan, "base_rev": self.state.get("rev", rev), "revision": local, "force": force})
        await self._remember(ans["rev"], local)
        _LOGGER.info("Home Twin: Plan an LISA gesendet (Revision %s → LISA %s)", local, ans["rev"])

    async def _remember(self, rev: int, revision: int) -> None:
        self.state = {"url": self.conf["url"], "building": self.conf["building"], "rev": rev, "revision": revision}
        await self.store.async_save(self.state)

    @callback
    def _set_conflict(self, on: bool) -> None:
        self.conflict = on
        if on:
            ir.async_create_issue(self.hass, DOMAIN, ISSUE, is_fixable=False, is_persistent=False, severity=ir.IssueSeverity.WARNING,
                                  translation_key=ISSUE, translation_placeholders={"building": self.conf.get("name") or "LISA"})
        else:
            ir.async_delete_issue(self.hass, DOMAIN, ISSUE)

    # ------------------------------------------------------------ Auskunft
    def status(self) -> dict:
        return {"connected": self.error is None and self.last_ok is not None, "error": self.error, "conflict": self.conflict,
                "building": self.conf["building"], "name": self.conf.get("name"), "url": self.conf["url"], "way": self.conf.get("way") or "both",
                "rev": self.state.get("rev"), "revision": self.state.get("revision"), "last_ok": self.last_ok, "network": self.network}
