"""Home Twin – digitales Abbild des Hauses (Grundriss, Geräte, BLE-Ortung).

Einrichtung über Einstellungen → Geräte & Dienste → „Home Twin“:
  · Hinzufügen: Datenbank-URL (mit Verbindungstest)
  · Neu konfigurieren: Datenbank-URL ändern
  · Konfigurieren: Übersicht (Plan, Etagen, Räume, BLE-Geräte, Personen), Import-Dashboard/Revisionen,
    BLE-Geräte hinzufügen/bearbeiten/Personen zuordnen/entfernen

Ein alter Block in configuration.yaml (home_twin: db_url: …) wird beim Start übernommen:
fehlt dem vorhandenen Eintrag die Datenbank-URL, kommen die YAML-Werte hinein (Eintrag, Geräte
und Entitäten bleiben dieselben); gibt es noch keinen Eintrag, legt der Import-Flow ihn an.
"""

from __future__ import annotations

import logging

import voluptuous as vol

from homeassistant.config_entries import SOURCE_IGNORE, SOURCE_IMPORT, ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv, device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.typing import ConfigType

from . import websocket
from .ble import BleTracker
from .ble_tags import SIGNAL_TAGS, TagStore
from .const import (
    CONF_DB_URL,
    CONF_IMPORT_DASHBOARD,
    CONF_KEEP_REVISIONS,
    DEFAULT_IMPORT_DASHBOARD,
    DEFAULT_KEEP_REVISIONS,
    DOMAIN,
)
from .lisa import CONF_LISA, async_apply
from .manager import TwinManager
from .persons import PersonPresence

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.DEVICE_TRACKER, Platform.SENSOR]

# YAML wird nur noch zum Übernehmen gelesen (altes Schema, damit alte Configs weiter validieren)
CONFIG_SCHEMA = vol.Schema(
    {
        DOMAIN: vol.Schema({
            vol.Required(CONF_DB_URL): cv.string,
            vol.Optional(CONF_IMPORT_DASHBOARD, default=DEFAULT_IMPORT_DASHBOARD): cv.string,
            vol.Optional(CONF_KEEP_REVISIONS, default=DEFAULT_KEEP_REVISIONS): vol.All(
                vol.Coerce(int), vol.Range(min=1, max=10000)
            ),
        })
    },
    extra=vol.ALLOW_EXTRA,
)


def _mgr(hass: HomeAssistant) -> TwinManager:
    mgr = hass.data.get(DOMAIN)
    if mgr is None:
        raise ServiceValidationError("Home Twin ist nicht eingerichtet oder deaktiviert")
    return mgr


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Einmalig beim Start: WebSocket-Befehle, Dienst, ggf. YAML übernehmen."""
    websocket.async_register(hass)

    async def _ble_status(_call: ServiceCall) -> ServiceResponse:
        """Live-Stand aller hinzugefügten BLE-Geräte (für Skripte, z. B. Tür nur bei Nähe öffnen)."""
        mgr = _mgr(hass)
        return {"tags": mgr.ble.tag_status(), "persons": mgr.persons.public()}

    hass.services.async_register(DOMAIN, "ble_status", _ble_status, supports_response=SupportsResponse.ONLY)

    if DOMAIN in config:
        conf = config[DOMAIN] or {}
        data = {CONF_DB_URL: conf[CONF_DB_URL]}
        options = {
            CONF_IMPORT_DASHBOARD: conf.get(CONF_IMPORT_DASHBOARD, DEFAULT_IMPORT_DASHBOARD),
            CONF_KEEP_REVISIONS: conf.get(CONF_KEEP_REVISIONS, DEFAULT_KEEP_REVISIONS),
        }
        entries = [e for e in hass.config_entries.async_entries(DOMAIN) if e.source != SOURCE_IGNORE]
        if entries:
            # Vorhandenen (bis 0.6 leeren) Eintrag weiterverwenden – Geräte/Entitäten hängen daran.
            # Läuft vor async_setup_entry, deshalb reicht ein direktes Update (kein Neuladen nötig).
            entry = entries[0]
            if not entry.data.get(CONF_DB_URL):
                hass.config_entries.async_update_entry(
                    entry, data={**entry.data, **data}, options={**options, **entry.options}
                )
                _LOGGER.info("Home Twin: Einstellungen aus configuration.yaml in den Integrationseintrag übernommen")
        else:
            hass.async_create_task(hass.config_entries.flow.async_init(
                DOMAIN, context={"source": SOURCE_IMPORT}, data={**data, **options}
            ))
        ir.async_create_issue(
            hass, DOMAIN, "yaml_uebernommen", is_fixable=False, is_persistent=False,
            severity=ir.IssueSeverity.WARNING, translation_key="yaml_uebernommen")
    else:
        ir.async_delete_issue(hass, DOMAIN, "yaml_uebernommen")
    return True


def _without_lisa(entry: ConfigEntry) -> tuple[dict, dict]:
    return dict(entry.data), {k: v for k, v in entry.options.items() if k != CONF_LISA}


async def _reload(hass: HomeAssistant, entry: ConfigEntry) -> None:
    mgr = hass.data.get(DOMAIN)
    if mgr is not None and mgr.loaded_with == _without_lisa(entry):
        # nur LISA geändert: offene Karten behalten ihre Verbindung
        if (mgr.lisa.conf if mgr.lisa else None) != (entry.options.get(CONF_LISA) or None):
            await async_apply(hass, mgr, entry.options.get(CONF_LISA))
        return
    await hass.config_entries.async_reload(entry.entry_id)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    db_url = entry.data.get(CONF_DB_URL) or ""
    if db_url:
        ir.async_delete_issue(hass, DOMAIN, "keine_db_url")
    else:
        # Ohne URL läuft Home Twin mit der lokalen Kopie weiter (BLE, Personen), Plan nur lesbar
        ir.async_create_issue(
            hass, DOMAIN, "keine_db_url", is_fixable=False, is_persistent=False,
            severity=ir.IssueSeverity.ERROR, translation_key="keine_db_url")

    mgr = TwinManager(hass, {
        CONF_DB_URL: db_url,
        CONF_IMPORT_DASHBOARD: entry.options.get(CONF_IMPORT_DASHBOARD) or DEFAULT_IMPORT_DASHBOARD,
        CONF_KEEP_REVISIONS: int(entry.options.get(CONF_KEEP_REVISIONS) or DEFAULT_KEEP_REVISIONS),
    })
    mgr.ble = BleTracker(hass)
    mgr.tags = TagStore(hass, mgr)
    mgr.ble.tagstore = mgr.tags
    mgr.ble.mgr = mgr
    mgr.persons = PersonPresence(hass, mgr)
    hass.data[DOMAIN] = mgr
    await mgr.async_start()
    await mgr.tags.async_load()

    mgr.loaded_with = _without_lisa(entry)
    await async_apply(hass, mgr, entry.options.get(CONF_LISA))

    # BLE-Erfassung erst nach dem Start (Bluetooth-Scanner/Proxys sind dann verbunden);
    # beim Neuladen eines laufenden HA sofort
    @callback
    def _start_ble(_hass: HomeAssistant) -> None:
        if hass.data.get(DOMAIN) is not mgr:
            return
        mgr.ble.async_start()
        mgr.persons.async_start()

    entry.async_on_unload(async_at_started(hass, _start_ble))

    @callback
    def _tags_changed() -> None:
        """Geräte entfernter Tags löschen, umbenannte nachziehen, Live-Karten aktualisieren."""
        reg = dr.async_get(hass)
        persons = mgr.tags.persons()
        for dev in dr.async_entries_for_config_entry(reg, entry.entry_id):
            addr = next((i[1][4:] for i in dev.identifiers if i[0] == DOMAIN and i[1].startswith("ble_")), None)
            if addr is None:
                person = next((i[1][7:] for i in dev.identifiers if i[0] == DOMAIN and i[1].startswith("person_")), None)
                if person is not None and person not in persons:
                    reg.async_remove_device(dev.id)   # Person hat keine BLE-Geräte mehr
                continue
            tag = mgr.tags.tags.get(addr)
            if tag is None:
                reg.async_remove_device(dev.id)
            elif dev.name != tag.get("name"):
                reg.async_update_device(dev.id, name=tag.get("name"))
            mgr.ble.mark_dirty(addr)
        for addr in mgr.tags.tags:
            mgr.ble.mark_dirty(addr)
        mgr.persons._tick()   # Personen-Stand sofort neu (Zuordnung geändert)

    entry.async_on_unload(async_dispatcher_connect(hass, SIGNAL_TAGS, _tags_changed))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    _tags_changed()
    # Datenbank-URL / Optionen geändert → neu laden
    entry.async_on_unload(entry.add_update_listener(_reload))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if ok and (mgr := hass.data.pop(DOMAIN, None)):
        await mgr.async_unload()
    return ok


async def async_remove_config_entry_device(hass: HomeAssistant, entry: ConfigEntry, device: dr.DeviceEntry) -> bool:
    """Gerät in der HA-Oberfläche löschen = Tag entfernen."""
    mgr: TwinManager | None = hass.data.get(DOMAIN)
    if mgr is None:
        return False   # nicht geladen – Tag bliebe gespeichert, Gerät käme wieder
    for ident in device.identifiers:
        if ident[0] == DOMAIN and ident[1].startswith("ble_"):
            # erst nachdem HA das Gerät gelöscht hat, sonst löscht _tags_changed es doppelt
            hass.async_create_task(mgr.tags.async_remove(ident[1][4:]))
        elif ident[0] == DOMAIN and ident[1].startswith("person_"):
            # Personen-Gerät löschen = alle Zuordnungen dieser Person aufheben
            for a in mgr.tags.of_person(ident[1][7:]):
                hass.async_create_task(mgr.tags.async_assign(a, person=None))
    return True
