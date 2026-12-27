"""Einrichtung, Datenbank, Optionen und BLE-Geräte von Home Twin über die HA-Oberfläche.

Integrationseintrag
  · Hinzufügen: Datenbank-URL (Verbindungstest, legt fehlende Tabellen an), Import-Dashboard, Revisionen
  · Neu konfigurieren: Datenbank-URL ändern (mit Verbindungstest)
  · Konfigurieren → Menü mit Übersicht (Datenbank, Plan, Etagen, Räume, BLE-Geräte, Personen):
      Einstellungen (Import-Dashboard, Revisionen) · LISA (Gebäude auswählen, abgleichen, trennen) · BLE-Gerät hinzufügen · BLE-Gerät bearbeiten
      (Name, Art, Symbol, Person, Anwesenheit/Ortung) · BLE-Gerät entfernen
Der YAML-Import (configuration.yaml) läuft über async_step_import bzw. direkt in __init__.async_setup.
"""

from __future__ import annotations

import re
from typing import Any

import voluptuous as vol
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.selector import (
    BooleanSelector,
    EntitySelector,
    EntitySelectorConfig,
    IconSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .ble_tags import KINDS
from .const import (
    CONF_DB_URL,
    CONF_IMPORT_DASHBOARD,
    CONF_KEEP_REVISIONS,
    DEFAULT_IMPORT_DASHBOARD,
    DEFAULT_KEEP_REVISIONS,
    DEFAULT_PLAN_ID,
    DOMAIN,
    TITLE,
)
from .db import TwinDB, _pts, poly_area
from .lisa import CONF_LISA, WAYS, LisaError, async_buildings, choose, make_conf

# gleiche Prüfungen wie die WebSocket-Befehle (websocket.py)
RE_ADDRESS = re.compile(r"^([0-9A-Fa-f]{2}(:[0-9A-Fa-f]{2}){5}|IRK-[0-9A-Fa-f]{12})$")
RE_ICON = re.compile(r"^mdi:[a-z0-9-]+$")


# ====================================================================== kleine Bausteine
def _password() -> TextSelector:
    return TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))


def _sugg(val: Any) -> dict:
    return {"suggested_value": val} if val not in (None, "", []) else {}


def _kind_select() -> SelectSelector:
    return SelectSelector(SelectSelectorConfig(options=list(KINDS), translation_key="art",
                                               mode=SelectSelectorMode.DROPDOWN))


def _keep_select() -> NumberSelector:
    return NumberSelector(NumberSelectorConfig(min=1, max=10000, step=1, mode=NumberSelectorMode.BOX))


def _dashboard_select(hass: HomeAssistant, current: str) -> SelectSelector:
    """Vorhandene Dashboards zur Auswahl, eigener Wert möglich."""
    names: list[str] = []
    try:
        ld = hass.data.get("lovelace")
        dashboards = getattr(ld, "dashboards", None)
        if dashboards is None and isinstance(ld, dict):
            dashboards = ld.get("dashboards")
        names = sorted(k for k in (dashboards or {}) if isinstance(k, str) and k)
    except Exception:  # noqa: BLE001 – nur Komfort
        names = []
    if current and current not in names:
        names.insert(0, current)
    return SelectSelector(SelectSelectorConfig(options=names, custom_value=True, mode=SelectSelectorMode.DROPDOWN))


def mask_url(url: str | None) -> str:
    """DB-URL ohne Passwort zum Anzeigen."""
    if not url:
        return "–"
    try:
        return make_url(url).render_as_string(hide_password=True)
    except Exception:  # noqa: BLE001
        return "(nicht lesbar)"


def _clean_error(err: Any, url: str | None) -> str:
    """Fehlertext ohne URL/Passwort (SQLAlchemy nennt bei Parse-Fehlern die ganze URL)."""
    msg = str(err) if isinstance(err, str) else f"{type(err).__name__}: {err}"
    msg = (msg.splitlines() or [""])[0][:300]
    hide = {url} if url else set()
    try:
        pw = make_url(url).password if url else None
        if pw:
            hide.add(str(pw))
    except Exception:  # noqa: BLE001
        pass
    for s in sorted(hide, key=len, reverse=True):
        msg = msg.replace(s, "***")
    return msg


def _test_db(url: str) -> int:
    """Verbinden, Tabellen anlegen falls nötig (wie beim Start), Schema-Version zurück."""
    db = TwinDB(url)
    try:
        db.connect()
        return db.init_schema()
    finally:
        db.close()


async def _async_test_db(hass: HomeAssistant, url: str) -> tuple[str | None, str]:
    """(Fehlerschlüssel, Text) – (None, "") wenn die Verbindung klappt."""
    try:
        await hass.async_add_executor_job(_test_db, url)
    except ArgumentError as err:          # URL nicht lesbar / Treiber unbekannt
        return "ungueltige_url", _clean_error(err, url)
    except Exception as err:  # noqa: BLE001 – jeder Verbindungsfehler
        return "cannot_connect", _clean_error(err, url)
    return None, ""


def _md(v: Any) -> str:
    return str(v if v not in (None, "") else "–").replace("|", "\\|").replace("\n", " ")


def _age(s: float | None) -> str:
    if s is None:
        return "–"
    if s < 90:
        return f"{int(s)} s"
    if s < 5400:
        return f"{int(s // 60)} min"
    return f"{s / 3600:.1f} h"


# ====================================================================== Übersicht
def _lisa_text(link: Any) -> str:
    if link is None:
        return "_Kein Gebäude ausgewählt – der Plan liegt nur in Home Assistant._"
    st = link.status()
    way = {"both": "in beide Richtungen", "from_lisa": "LISA → Home Assistant", "to_lisa": "Home Assistant → LISA"}[st["way"]]
    mark = "🟠 beide Seiten geändert, bitte abgleichen" if st["conflict"] else f"🔴 {_md(st['error'])}" if st["error"] else \
        "🟢 abgeglichen" if st["connected"] else "⚪ noch nicht abgeglichen"
    n = sum(len(v) for v in st["network"].values())
    return f"{mark} · Gebäude **{_md(st['name'])}** · {way} · {_md(st['url'])}" + (f" · {n} Netzwerkgeräte auf dem Plan" if n else "")


async def _overview(hass: HomeAssistant, entry: ConfigEntry, mgr: Any) -> dict[str, str]:
    url = entry.data.get(CONF_DB_URL)
    opts = (f"Import-Dashboard: `{entry.options.get(CONF_IMPORT_DASHBOARD) or DEFAULT_IMPORT_DASHBOARD}` · "
            f"Revisionen behalten: {entry.options.get(CONF_KEEP_REVISIONS) or DEFAULT_KEEP_REVISIONS}")
    if mgr is None:
        return {"db": f"⚪ Home Twin ist nicht geladen · `{mask_url(url)}`\n\n{opts}", "plan": "–",
                "etagen": "–", "raeume": "–", "tags": "–", "personen": "–", "lisa": "–"}

    # -- Datenbank
    if mgr.db_ok:
        db = f"🟢 verbunden (Schema {mgr.schema}) · `{mask_url(url)}`"
        try:
            st = await hass.async_add_executor_job(mgr.db.stats, DEFAULT_PLAN_ID)
            db += f" · {st.get('ht_revision', 0)} Revisionen gespeichert"
        except Exception:  # noqa: BLE001 – nur Anzeige
            pass
    else:
        db = f"🔴 nicht verbunden – lokale Kopie, Plan nur lesbar · `{mask_url(url)}`"
        if mgr.db_error:
            db += f"\n\nFehler: {_md(_clean_error(mgr.db_error, url))}"
    db += f"\n\n{opts}"

    # -- Plan, Etagen, Räume
    snap = mgr.snapshot(DEFAULT_PLAN_ID)
    plan = snap.get("plan") or {}
    if not plan:
        plan_txt = "_Noch kein Plan gespeichert._"
    else:
        plan_txt = (f"Revision {snap.get('revision')} · geändert {_md(snap.get('updated_at'))} "
                    f"von {_md(snap.get('updated_by'))} · Quelle: {'Datenbank' if snap.get('source') == 'db' else 'lokale Kopie'}")
        views = [v.get("name") or v.get("id") for v in plan.get("views") or [] if isinstance(v, dict)]
        if views:
            plan_txt += f"\n\nAusschnitte ({len(views)}): {_md(', '.join(str(v) for v in views))}"
        extra = [k for k in plan if k not in ("floors", "views", "grid", "wall", "style")]
        if extra:
            plan_txt += f"\n\nWeitere Teile: {_md(', '.join(extra))}"
    fl_rows = ["| Etage | Ebene | Räume | Fläche | Geräte | Öffnungen | Möbel | Außenbereiche |",
               "|---|---|---|---|---|---|---|---|"]
    rm_rows = ["| Etage | Raum | ID | Fläche | Teil von |", "|---|---|---|---|---|"]
    for fl in plan.get("floors") or []:
        if not isinstance(fl, dict):
            continue
        total = 0.0
        rooms = [r for r in fl.get("rooms") or [] if isinstance(r, dict)]
        for r in rooms:
            pts = _pts(r.get("points"))
            a = poly_area(pts) if len(pts) >= 3 else None
            if a is not None and not r.get("part_of"):
                total += a
            rm_rows.append(f"| {_md(fl.get('name'))} | {_md(r.get('name'))} | `{_md(r.get('id'))}` | "
                           f"{f'{a:.1f} m²' if a is not None else '–'} | {_md(r.get('part_of'))} |")
        fl_rows.append(
            f"| {_md(fl.get('name'))} | {_md(fl.get('level'))} | {len(rooms)} | {total:.1f} m² | "
            f"{len(fl.get('devices') or [])} | {len(fl.get('openings') or [])} | {len(fl.get('furniture') or [])} | "
            f"{len(fl.get('areas') or [])} |")
    etagen = "\n".join(fl_rows) if len(fl_rows) > 2 else "_Keine Etagen._"
    raeume = "\n".join(rm_rows) if len(rm_rows) > 2 else "_Keine Räume._"

    # -- BLE-Geräte
    tags = mgr.tags.public_list() if mgr.tags is not None else []
    if tags:
        rows = ["| Gerät | Art | Adresse | Person | Anwesenheit / Ort | Raum | zuletzt |", "|---|---|---|---|---|---|---|"]
        for t in tags:
            info = mgr.ble.tag_info(t["address"]) if mgr.ble is not None else {}
            person = mgr.persons.person_name(t["person"]) if t.get("person") else None
            rows.append(
                f"| {_md(t.get('name'))} | {_md(KINDS.get(t.get('kind') or '', (t.get('kind'),))[0])} | "
                f"`{_md(t['address'])}`{' (IRK)' if t.get('irk') else ''} | {_md(person)} | "
                f"{'✅' if t.get('presence') else '❌'} / {'✅' if t.get('locate') else '❌'} | "
                f"{_md(info.get('room'))} | {_age(info.get('age'))} |")
        tags_txt = "\n".join(rows)
    else:
        tags_txt = "_Noch keine BLE-Geräte hinzugefügt._"

    # -- Personen
    persons = sorted(mgr.tags.persons()) if mgr.tags is not None else []
    if persons:
        live = mgr.persons.public()
        rows = ["| Person | Geräte | zuhause | Raum | Entitäten |", "|---|---|---|---|---|"]
        for p in persons:
            st = live.get(p) or {}
            slug = p.split(".", 1)[-1]
            devs = ", ".join((mgr.tags.tags.get(a) or {}).get("name") or a for a in mgr.tags.of_person(p))
            home = "–" if not st else ("🏠 ja" if st.get("home") else "nein")
            rows.append(f"| {_md(mgr.persons.person_name(p))} | {_md(devs)} | {home} | {_md(st.get('room'))} | "
                        f"`device_tracker.haus_sys_ble_{slug}`, `sensor.haus_sys_ble_{slug}_room` |")
        pers_txt = "\n".join(rows)
    else:
        pers_txt = "_Keinem BLE-Gerät ist eine Person zugeordnet._"

    return {"db": db, "plan": plan_txt, "etagen": etagen, "raeume": raeume, "tags": tags_txt, "personen": pers_txt,
            "lisa": _lisa_text(mgr.lisa)}


# ====================================================================== Integrationseintrag
class HomeTwinConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> HomeTwinOptionsFlow:
        return HomeTwinOptionsFlow()

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()
        errors: dict[str, str] = {}
        ph = {"fehler": ""}
        vals = user_input or {}
        if user_input is not None:
            url = (user_input.get(CONF_DB_URL) or "").strip()
            if not url:
                errors[CONF_DB_URL] = "url_fehlt"
            else:
                err, ph["fehler"] = await _async_test_db(self.hass, url)
                if err:
                    errors["base"] = err
                else:
                    return self.async_create_entry(title=TITLE, data={CONF_DB_URL: url}, options={
                        CONF_IMPORT_DASHBOARD: (user_input.get(CONF_IMPORT_DASHBOARD) or DEFAULT_IMPORT_DASHBOARD).strip(),
                        CONF_KEEP_REVISIONS: int(user_input.get(CONF_KEEP_REVISIONS) or DEFAULT_KEEP_REVISIONS),
                    })
        return self.async_show_form(step_id="user", errors=errors, description_placeholders=ph, data_schema=vol.Schema({
            vol.Required(CONF_DB_URL, description=_sugg(vals.get(CONF_DB_URL))): _password(),
            vol.Required(CONF_IMPORT_DASHBOARD, default=vals.get(CONF_IMPORT_DASHBOARD) or DEFAULT_IMPORT_DASHBOARD):
                _dashboard_select(self.hass, vals.get(CONF_IMPORT_DASHBOARD) or DEFAULT_IMPORT_DASHBOARD),
            vol.Required(CONF_KEEP_REVISIONS, default=vals.get(CONF_KEEP_REVISIONS) or DEFAULT_KEEP_REVISIONS):
                _keep_select(),
        }))

    async def async_step_import(self, import_data: dict[str, Any]) -> ConfigFlowResult:
        """configuration.yaml übernehmen, wenn es noch keinen Eintrag gibt (sonst macht das async_setup)."""
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()
        return self.async_create_entry(title=TITLE, data={CONF_DB_URL: import_data.get(CONF_DB_URL) or ""}, options={
            CONF_IMPORT_DASHBOARD: import_data.get(CONF_IMPORT_DASHBOARD) or DEFAULT_IMPORT_DASHBOARD,
            CONF_KEEP_REVISIONS: int(import_data.get(CONF_KEEP_REVISIONS) or DEFAULT_KEEP_REVISIONS),
        })

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Datenbank-URL ändern (leer lassen = aktuelle URL behalten und nur neu verbinden)."""
        entry = self._get_reconfigure_entry()
        cur = entry.data.get(CONF_DB_URL) or ""
        errors: dict[str, str] = {}
        ph = {"fehler": "", "aktuell": mask_url(cur)}
        if user_input is not None:
            url = (user_input.get(CONF_DB_URL) or "").strip() or cur
            if not url:
                errors[CONF_DB_URL] = "url_fehlt"
            else:
                err, ph["fehler"] = await _async_test_db(self.hass, url)
                if err:
                    errors["base"] = err
                else:
                    hass = self.hass
                    changed = hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_DB_URL: url})
                    # geladen + geändert → Update-Listener lädt neu; sonst selbst neu laden (neu verbinden)
                    if not changed or entry.state is not ConfigEntryState.LOADED:
                        hass.config_entries.async_schedule_reload(entry.entry_id)
                    return self.async_abort(reason="reconfigure_successful")
        return self.async_show_form(step_id="reconfigure", errors=errors, description_placeholders=ph,
                                    data_schema=vol.Schema({vol.Optional(CONF_DB_URL): _password()}))


# ====================================================================== Optionen
class HomeTwinOptionsFlow(OptionsFlow):
    """Übersicht, Einstellungen und BLE-Geräte (über dieselben Methoden wie die WebSocket-Befehle)."""

    _addr: str | None = None
    _lisa: dict | None = None
    _can_write: bool = False
    _buildings: list[dict] | None = None

    @property
    def _mgr(self) -> Any:
        return self.hass.data.get(DOMAIN)

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        mgr = self._mgr
        menu = ["einstellungen", "lisa"]
        if mgr is not None and mgr.lisa is not None:
            menu += ["lisa_sync", "lisa_remove"]
        if mgr is not None and mgr.tags is not None:
            menu.append("tag_neu")
            if mgr.tags.tags:
                menu += ["tag_waehlen", "tag_loeschen"]
        return self.async_show_menu(step_id="init", menu_options=menu,
                                    description_placeholders=await _overview(self.hass, self.config_entry, mgr))

    # ------------------------------------------------------------------ Einstellungen
    async def async_step_einstellungen(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        opts = self.config_entry.options
        if user_input is not None:
            # unverändert → kein Neuladen; geändert → Update-Listener lädt neu
            return self.async_create_entry(data={
                **opts,
                CONF_IMPORT_DASHBOARD: (user_input.get(CONF_IMPORT_DASHBOARD) or DEFAULT_IMPORT_DASHBOARD).strip(),
                CONF_KEEP_REVISIONS: int(user_input.get(CONF_KEEP_REVISIONS) or DEFAULT_KEEP_REVISIONS),
            })
        dash = opts.get(CONF_IMPORT_DASHBOARD) or DEFAULT_IMPORT_DASHBOARD
        return self.async_show_form(step_id="einstellungen", data_schema=vol.Schema({
            vol.Required(CONF_IMPORT_DASHBOARD, default=dash): _dashboard_select(self.hass, dash),
            vol.Required(CONF_KEEP_REVISIONS, default=opts.get(CONF_KEEP_REVISIONS) or DEFAULT_KEEP_REVISIONS):
                _keep_select(),
        }))

    # ------------------------------------------------------------------ LISA
    async def async_step_lisa(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Adresse und Schlüssel; danach wird das Gebäude ausgewählt"""
        cur = self.config_entry.options.get(CONF_LISA) or {}
        errors: dict[str, str] = {}
        ph = {"fehler": ""}
        vals = user_input or cur
        if user_input is not None:
            try:
                conf = make_conf(cur, user_input.get("url") or "", user_input.get("key") or "", user_input.get("verify", True))
                info, self._buildings = await async_buildings(self.hass, conf)
            except LisaError as err:
                errors[{"lisa_url": "url", "lisa_key": "key"}.get(err.key, "base")], ph["fehler"] = err.key, err.text
            else:
                if self._buildings:
                    self._lisa, self._can_write = conf, bool(info.get("can_write"))
                    return await self.async_step_lisa_building()
                errors["base"] = "lisa_no_buildings"
        return self.async_show_form(step_id="lisa", errors=errors, description_placeholders=ph, data_schema=vol.Schema({
            vol.Required("url", description=_sugg(vals.get("url"))): TextSelector(TextSelectorConfig(type=TextSelectorType.URL)),
            vol.Optional("key"): _password(),
            vol.Required("verify", default=vals.get("verify", True)): BooleanSelector(),
        }))

    async def async_step_lisa_building(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """welches Gebäude ist meines, in welche Richtung, womit wird begonnen"""
        conf, items = self._lisa, self._buildings or []
        if conf is None:
            return self.async_abort(reason="nicht_geladen")
        opts = self.config_entry.options
        cur = opts.get(CONF_LISA) or {}
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                new = choose(conf, items, self._can_write, user_input["building"], user_input["way"], user_input["start"])
            except LisaError as err:
                errors[{"lisa_missing": "building", "lisa_read_only": "way"}.get(err.key, "start")] = err.key
            else:
                return self.async_create_entry(data={**opts, CONF_LISA: new})
        vals = user_input or cur
        ids = [x["uuid"] for x in items]
        known = vals.get("building") if vals.get("building") in ids else ids[0]
        return self.async_show_form(step_id="lisa_building", errors=errors, description_placeholders={"fehler": ""}, data_schema=vol.Schema({
            vol.Required("building", default=known): SelectSelector(SelectSelectorConfig(mode=SelectSelectorMode.LIST, options=[
                SelectOptionDict(value=x["uuid"], label=f"{'🏠 ' if x.get('own') else ''}{x.get('name')} – "
                                                        f"{x.get('customer') or ''} ({x.get('floors', 0)} Etagen)") for x in items])),
            vol.Required("way", default=vals.get("way") or ("both" if self._can_write else "from_lisa")): SelectSelector(
                SelectSelectorConfig(options=list(WAYS), translation_key="lisa_way", mode=SelectSelectorMode.LIST)),
            vol.Required("start", default=vals.get("start") or "lisa"): SelectSelector(
                SelectSelectorConfig(options=["lisa", "ha"], translation_key="lisa_start", mode=SelectSelectorMode.LIST)),
        }))

    async def async_step_lisa_sync(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """jetzt abgleichen; bei Änderungen auf beiden Seiten entscheidet der Benutzer"""
        link = self._mgr.lisa if self._mgr is not None else None
        if link is None:
            return self.async_abort(reason="nicht_geladen")
        if user_input is not None:
            prefer = user_input["prefer"]
            await link.async_sync(None if prefer == "auto" else prefer)
            text = _lisa_text(link)
            return self.async_abort(reason="lisa_synced", description_placeholders={"status": text})
        return self.async_show_form(step_id="lisa_sync", description_placeholders={"status": _lisa_text(link)}, data_schema=vol.Schema({
            vol.Required("prefer", default="auto"): SelectSelector(
                SelectSelectorConfig(options=["auto", "lisa", "ha"], translation_key="lisa_prefer", mode=SelectSelectorMode.LIST))}))

    async def async_step_lisa_remove(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input.get("bestaetigen"):
                return self.async_create_entry(data={k: v for k, v in self.config_entry.options.items() if k != CONF_LISA})
            errors["bestaetigen"] = "lisa_confirm"
        return self.async_show_form(step_id="lisa_remove", errors=errors, data_schema=vol.Schema({
            vol.Required("bestaetigen", default=False): BooleanSelector()}))

    # ------------------------------------------------------------------ BLE-Geräte
    def _tag_select(self) -> SelectSelector:
        tags = self._mgr.tags.public_list()
        return SelectSelector(SelectSelectorConfig(
            options=[SelectOptionDict(value=t["address"], label=f"{t.get('name') or t['address']} ({t['address']})")
                     for t in tags],
            mode=SelectSelectorMode.LIST))

    async def async_step_tag_neu(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        mgr = self._mgr
        if mgr is None:
            return self.async_abort(reason="nicht_geladen")
        errors: dict[str, str] = {}
        ph = {"fehler": ""}
        vals = user_input or {}
        if user_input is not None:
            addr = (user_input.get("adresse") or "").strip()
            irk = (user_input.get("irk") or "").strip()
            name = (user_input.get("name") or "").strip()
            kind = user_input.get("art") or "gegenstand"
            person = user_input.get("person") or None
            if bool(addr) == bool(irk):
                errors["base"] = "adresse_oder_irk"
            elif addr and not RE_ADDRESS.match(addr):
                errors["adresse"] = "adresse_ungueltig"
            elif addr and mgr.tags.norm(addr) in mgr.tags.tags:
                errors["adresse"] = "tag_vorhanden"
            elif not name or len(name) > 100:
                errors["name"] = "name_ungueltig"
            else:
                try:
                    if irk:
                        tag = await mgr.tags.async_set_irk(irk, name, kind)
                    else:
                        tag = await mgr.tags.async_set(addr, name, kind)
                    if person:
                        await mgr.tags.async_assign(tag["address"], person=person)
                except ValueError as err:
                    errors["base"], ph["fehler"] = "ungueltig", str(err)
                else:
                    return self.async_abort(reason="tag_gespeichert", description_placeholders={"name": name})
        return self.async_show_form(step_id="tag_neu", errors=errors, description_placeholders=ph, data_schema=vol.Schema({
            vol.Optional("adresse", description=_sugg(vals.get("adresse"))): TextSelector(),
            vol.Optional("irk"): _password(),
            vol.Required("name", default=vals.get("name") or ""): TextSelector(),
            vol.Required("art", default=vals.get("art") or "gegenstand"): _kind_select(),
            vol.Optional("person", description=_sugg(vals.get("person"))): EntitySelector(EntitySelectorConfig(domain="person")),
        }))

    async def async_step_tag_waehlen(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if self._mgr is None:
            return self.async_abort(reason="nicht_geladen")
        if user_input is not None:
            self._addr = user_input["tag"]
            return await self.async_step_tag()
        return self.async_show_form(step_id="tag_waehlen", data_schema=vol.Schema({
            vol.Required("tag"): self._tag_select()}))

    async def async_step_tag(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        mgr = self._mgr
        if mgr is None:
            return self.async_abort(reason="nicht_geladen")
        addr = self._addr or ""
        if addr not in mgr.tags.tags:
            return self.async_abort(reason="tag_fehlt")
        pub = mgr.tags.public(addr)
        t = mgr.tags.tags[addr]
        cur = {"name": pub.get("name") or addr, "art": pub.get("kind") or "gegenstand", "symbol": t.get("icon"),
               "person": pub.get("person"), "anwesenheit": pub.get("presence"), "ortung": pub.get("locate")}
        errors: dict[str, str] = {}
        ph = {"fehler": "", "geraet": f"{cur['name']} ({addr}{', IRK' if pub.get('irk') else ''})"}
        if user_input is not None:
            cur = {**cur, **user_input, "symbol": user_input.get("symbol"), "person": user_input.get("person")}
            name = (user_input.get("name") or "").strip()
            icon = (user_input.get("symbol") or "").strip() or None
            if not name or len(name) > 100:
                errors["name"] = "name_ungueltig"
            elif icon and not RE_ICON.match(icon):
                errors["symbol"] = "symbol_ungueltig"
            else:
                try:
                    await mgr.tags.async_set(addr, name, user_input.get("art"), icon)
                    await mgr.tags.async_assign(addr, person=user_input.get("person") or None,
                                                presence=bool(user_input.get("anwesenheit")),
                                                locate=bool(user_input.get("ortung")))
                except ValueError as err:
                    errors["base"], ph["fehler"] = "ungueltig", str(err)
                else:
                    return self.async_abort(reason="tag_gespeichert", description_placeholders={"name": name})
        return self.async_show_form(step_id="tag", errors=errors, description_placeholders=ph, data_schema=vol.Schema({
            vol.Required("name", default=cur["name"]): TextSelector(),
            vol.Required("art", default=cur["art"]): _kind_select(),
            vol.Optional("symbol", description=_sugg(cur["symbol"])): IconSelector(),
            vol.Optional("person", description=_sugg(cur["person"])): EntitySelector(EntitySelectorConfig(domain="person")),
            vol.Required("anwesenheit", default=bool(cur["anwesenheit"])): BooleanSelector(),
            vol.Required("ortung", default=bool(cur["ortung"])): BooleanSelector(),
        }))

    async def async_step_tag_loeschen(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        mgr = self._mgr
        if mgr is None:
            return self.async_abort(reason="nicht_geladen")
        errors: dict[str, str] = {}
        if user_input is not None:
            if not user_input.get("bestaetigen"):
                errors["bestaetigen"] = "bestaetigen"
            else:
                addr = user_input["tag"]
                name = (mgr.tags.tags.get(addr) or {}).get("name") or addr
                await mgr.tags.async_remove(addr)
                return self.async_abort(reason="tag_geloescht", description_placeholders={"name": name})
        return self.async_show_form(step_id="tag_loeschen", errors=errors, data_schema=vol.Schema({
            vol.Required("tag"): self._tag_select(),
            vol.Required("bestaetigen", default=False): BooleanSelector(),
        }))
