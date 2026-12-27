"""LISA link against a running LISA, with the real Home Assistant core (no mocks for HTTP or the database).

Needs: homeassistant installed; LISA_APP = path to the app folder of lisa_unraid; LISA_PYTHON = Python with its requirements.
Start: python tests/test_lisa.py"""
import asyncio
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import types
import urllib.error
import urllib.request

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
TMP = tempfile.mkdtemp(prefix="twin-lisa-")
import aiohttp  # noqa: E402
from homeassistant import loader  # noqa: E402
from homeassistant.core import CoreState, HomeAssistant  # noqa: E402
from homeassistant.exceptions import Unauthorized  # noqa: E402
from homeassistant.helpers import aiohttp_client, issue_registry as ir  # noqa: E402

from custom_components import home_twin  # noqa: E402
from custom_components.home_twin import config_flow, lisa, websocket as tws  # noqa: E402
from custom_components.home_twin.const import DOMAIN  # noqa: E402
from custom_components.home_twin.manager import TwinManager  # noqa: E402

with socket.socket() as so:
    so.bind(("127.0.0.1", 0))
    PORT = so.getsockname()[1]
URL = f"http://127.0.0.1:{PORT}"
COOKIES = urllib.request.build_opener(urllib.request.HTTPCookieProcessor())
PLAN = {"floors": [{"id": "eg", "name": "Ground floor", "level": 0, "rooms": [
            {"id": "living", "name": "Living", "points": [[0, 0], [5, 0], [5, 4], [0, 4]], "label_color": "#abcdef"},
            {"id": "hall", "name": "Hall", "points": [[5, 0], [7, 0], [7, 4], [5, 4]]}],
        "walls": [], "openings": [{"id": "d1", "type": "door", "x": 5, "y": 2, "rotate": 90, "length": 0.9, "entity": "binary_sensor.door"}],
        "devices": [{"id": "l1", "type": "light", "entity": "light.living", "x": 2, "y": 2}], "furniture": [], "areas": []}],
        "views": [{"id": "all", "name": "All"}]}
n = 0


def ok(cond, what):
    global n
    n += 1
    if not cond:
        raise AssertionError(what)
    print("ok", what)


def call(method, path, body=None, **extra):
    req = urllib.request.Request(URL + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"X-LI": "1", "Content-Type": "application/json", **extra})
    try:
        return json.loads(COOKIES.open(req, timeout=20).read())
    except urllib.error.HTTPError as err:
        raise SystemExit(f"{method} {path}: {err.code} {err.read()[:300]}") from err


async def run():
    loop = asyncio.get_running_loop()
    api = lambda *a, **k: loop.run_in_executor(None, lambda: call(*a, **k))  # noqa: E731
    setup = {"x-li-setup": "test-setup"}
    await api("POST", "/api/setup/db", {"type": "sqlite"}, **setup)
    await api("POST", "/api/setup/finish", {"user": "admin", "password": "test-Passwort-1", "display_name": "Test"}, **setup)
    await api("POST", "/api/login", {"user": "admin", "password": "test-Passwort-1"})
    cust = await api("POST", "/api/customers", {"name": "Customer A"})
    site = (await api("GET", f"/api/customers/{cust['id']}"))["sites"][0]["id"]
    other = (await api("POST", "/api/buildings", {"site_id": site, "name": "Other house"}))["id"]
    of = (await api("GET", f"/api/buildings/{other}/model"))["floors"][0]["id"]
    await api("POST", f"/api/floors/{of}/ensure-scale", {})
    await api("POST", "/api/rooms", {"floor_id": of, "name": "Shop", "points": [[50, 50], [250, 50], [250, 250], [50, 250]]})
    await api("POST", "/api/library/new", {"customer": "own", "name": "My house"})
    key = (await api("POST", "/api/api-keys", {"name": "HA", "role": "editor"}))["token"]
    reader = (await api("POST", "/api/api-keys", {"name": "HA read", "role": "reader"}))["token"]

    hass = HomeAssistant(TMP)
    hass.config.skip_pip = True
    loader.async_setup(hass)
    hass.set_state(CoreState.running)
    await ir.async_load(hass)
    aiohttp_client._async_make_resolver = lambda _hass: aiohttp.ThreadedResolver()      # no zeroconf in the test
    link = None
    mgr = TwinManager(hass, {"db_url": "sqlite:///" + os.path.join(TMP, "twin.db").replace("\\", "/"), "import_dashboard": "x", "keep_revisions": 50})
    await mgr.async_start()
    ok(mgr.db_ok, "database")
    hass.data[DOMAIN] = mgr
    await mgr.async_save("main", PLAN, base_revision=None)

    # ---- options flow
    entry = types.SimpleNamespace(options={"keep_revisions": 50}, data={}, entry_id="x")

    class Flow(config_flow.HomeTwinOptionsFlow):
        config_entry = entry

    def flow():
        f = Flow()
        f.hass, f.handler, f.flow_id = hass, "x", "f"
        return f
    f = flow()
    r = await f.async_step_init()
    ok("lisa" in r["menu_options"] and "lisa_sync" not in r["menu_options"], "menu offers LISA")
    r = await f.async_step_lisa({"url": URL, "key": "li_wrong", "verify": True})
    ok(r["errors"]["base"] == "lisa_denied", "wrong key")
    r = await f.async_step_lisa({"url": "http://127.0.0.1:9", "key": key, "verify": True})
    ok(r["errors"]["base"] == "lisa_unreachable" and key not in json.dumps(r["description_placeholders"]), "wrong address")
    r = await f.async_step_lisa({"url": URL + "/", "key": reader, "verify": True})
    r = await f.async_step_lisa_building({"building": f._buildings[0]["uuid"], "way": "both", "start": "lisa"})
    ok(r["errors"]["way"] == "lisa_read_only", "read-only key cannot write")
    f = flow()
    r = await f.async_step_lisa({"url": URL, "key": key, "verify": True})
    names = [b["name"] for b in f._buildings]
    ok(r["step_id"] == "lisa_building" and names == ["My house", "Other house"], "own building first")
    my, oth = (b["uuid"] for b in f._buildings)
    r = await f.async_step_lisa_building({"building": my, "way": "both", "start": "ha"})
    conf = r["data"]["lisa"]
    ok(r["data"]["keep_revisions"] == 50 and conf["building"] == my, "building chosen, other options kept")

    async def connect(c):
        nonlocal link
        if link:
            link.async_stop()
        link = mgr.lisa = lisa.LisaLink(hass, mgr, dict(c))
        await link.async_start()
        await hass.async_block_till_done()
        await link.async_sync()
        return link.status()

    # ---- first sync: send the plan from here
    st = await connect(conf)
    ok(st["connected"] and not st["error"], f"connected {st['error']}")
    lib = {b["uuid"]: b for b in (await api("GET", "/api/library"))["buildings"]}
    ok(lib[my]["rooms"] == 2, "plan arrived in LISA")
    ok(mgr.snapshot("main")["revision"] == 1, "nothing written back")
    model = await api("GET", f"/api/buildings/{lib[my]['id']}/model")
    fl = next(x for x in model["floors"] if x["name"] == "Ground floor")

    # ---- change in LISA → here
    room = next(x for x in fl["rooms"] if x["name"] == "Hall")
    await api("POST", "/api/rooms", {"id": room["id"], "name": "Entrance", "points": room["points"]})
    await link.async_sync()
    p = mgr.snapshot("main")
    rooms = {x["id"]: x for x in p["plan"]["floors"][0]["rooms"]}
    ok(p["revision"] == 2 and p["updated_by"] == "LISA" and rooms["hall"]["name"] == "Entrance", "LISA change arrives")
    ok(rooms["living"]["label_color"] == "#abcdef" and p["plan"]["floors"][0]["devices"] == PLAN["floors"][0]["devices"] and
       p["plan"]["floors"][0]["openings"][0]["entity"] == "binary_sensor.door" and p["plan"]["views"] == PLAN["views"], "entities, colours, views untouched")
    for _ in range(3):
        await link.async_sync()
    ok(mgr.snapshot("main")["revision"] == 2, "no ping-pong")

    # ---- change here → LISA (pushed on its own a few seconds after saving)
    plan = json.loads(json.dumps(p["plan"]))
    plan["floors"][0]["rooms"][0]["name"] = "Lounge"
    await mgr.async_save("main", plan, base_revision=2)
    for _ in range(60):
        await asyncio.sleep(.1)
        if link.state["revision"] == 3:
            break
    model = await api("GET", f"/api/buildings/{lib[my]['id']}/model")
    fl = next(x for x in model["floors"] if x["name"] == "Ground floor")
    ok({x["name"] for x in fl["rooms"]} == {"Lounge", "Entrance"}, "own change is sent after saving")

    # ---- both sides changed
    await api("POST", "/api/rooms", {"id": room["id"], "name": "Foyer", "points": room["points"]})
    plan["floors"][0]["rooms"][0]["name"] = "Salon"
    await mgr.async_save("main", plan, base_revision=3)
    await link.async_sync()
    ok(link.conflict and ir.async_get(hass).async_get_issue(DOMAIN, "lisa_conflict") and mgr.snapshot("main")["revision"] == 4, "conflict: reported, nothing overwritten")
    f = flow()
    ok("lisa_sync" in (await f.async_step_init())["menu_options"], "menu offers the decision")
    r = await f.async_step_lisa_sync({"prefer": "lisa"})
    p = mgr.snapshot("main")
    ok(r["reason"] == "lisa_synced" and not link.conflict and {x["name"] for x in p["plan"]["floors"][0]["rooms"]} == {"Lounge", "Foyer"}, "decided for LISA")
    ok(ir.async_get(hass).async_get_issue(DOMAIN, "lisa_conflict") is None, "issue gone")
    ok((await mgr.async_get_revision("main", 4))["plan"]["floors"][0]["rooms"][0]["name"] == "Salon", "own version stays in the revisions")

    # ---- network devices placed on the plan
    own = lib[my]["customer"]["id"]
    k = (await api("POST", f"/api/customers/{own}/local-devices", {"type": "netzwerk", "name": "Switch", "ip": "192.0.2.5"}))["key"]
    await api("PUT", "/api/placements", {"key": k, "floor_id": fl["id"], "x": 100, "y": 100})
    await link.async_sync()
    ok(link.status()["network"]["eg"][0]["name"] == "Switch", "network devices per floor")

    # ---- restart keeps the common state; another building
    rev = mgr.snapshot("main")["revision"]
    await connect(conf)
    ok(mgr.snapshot("main")["revision"] == rev, "reload does not transfer again")
    st = await connect({**conf, "building": oth, "name": "Other house", "start": "lisa"})
    ok([x["name"] for x in mgr.snapshot("main")["plan"]["floors"][0]["rooms"]] == ["Shop"], f"other building is shown {st['error']}")
    await connect({**conf, "start": "lisa"})
    p = mgr.snapshot("main")["plan"]["floors"][0]
    ok({x["name"] for x in p["rooms"]} == {"Lounge", "Foyer"} and p["devices"][0]["entity"] == "light.living", "back to my house, entities still there")

    # ---- the same from the floor plan panel (websocket commands of the card)
    link.async_stop()
    link = mgr.lisa = None
    panel = types.SimpleNamespace(options={"keep_revisions": 50}, data={}, entry_id="p")
    mgr.loaded_with = home_twin._without_lisa(panel)

    def update_entry(e, options):
        e.options = options
        hass.async_create_task(home_twin._reload(hass, e))
    hass.config_entries = types.SimpleNamespace(async_loaded_entries=lambda _d: [panel], async_update_entry=update_entry)

    async def ws(handler, admin=True, **msg):
        fut = loop.create_future()
        con = types.SimpleNamespace(user=types.SimpleNamespace(is_admin=admin), context=lambda _m: None,
                                    send_result=lambda _i, res=None: fut.set_result(res), send_error=lambda _i, code, text: fut.set_result({"code": code, "text": text}),
                                    async_handle_exception=lambda _m, err: fut.set_exception(err))
        msg = {"id": 1, "type": handler._ws_command, **msg}
        handler(hass, con, handler._ws_schema(msg) if handler._ws_schema else msg)
        res = await asyncio.wait_for(fut, 20)
        await hass.async_block_till_done()
        return res
    try:
        await ws(tws.ws_lisa_buildings, admin=False, url=URL, key=key)
    except Unauthorized:
        ok(True, "panel: only admins may connect")
    ok((await ws(tws.ws_lisa_buildings, url=URL))["code"] == "lisa_key" and (await ws(tws.ws_lisa_buildings, url=URL, key="li_x"))["code"] == "lisa_denied", "panel: missing or wrong key")
    res = await ws(tws.ws_lisa_buildings, url=URL + "/", key=key)
    ok([b["name"] for b in res["buildings"]] == ["My house", "Other house"] and res["can_write"] and key not in json.dumps(res), "panel: choice of buildings")
    ok((await ws(tws.ws_lisa_connect, url=URL, key=reader, building=oth))["code"] == "lisa_read_only", "panel: read-only key")
    ok(await ws(tws.ws_lisa_connect, url=URL, key=key, building=oth, way="both", start="lisa") is None and mgr.lisa is not None, "panel: connected without reload")
    await ws(tws.ws_lisa_sync)
    ok([x["name"] for x in mgr.snapshot("main")["plan"]["floors"][0]["rooms"]] == ["Shop"] and panel.options["keep_revisions"] == 50, "panel: chosen building is shown")
    ok(len((await ws(tws.ws_lisa_buildings, url=URL))["buildings"]) == 2, "panel: saved key is used for the same address")
    ok((await ws(tws.ws_lisa_buildings, url="http://127.0.0.1:9"))["code"] == "lisa_key", "panel: saved key never goes to another address")
    await ws(tws.ws_lisa_connect, url=URL, building=my, start="lisa")
    res = await ws(tws.ws_lisa_sync)
    ok(res["name"] == "My house" and not res["error"] and key not in json.dumps(res), "panel: switched back")
    await ws(tws.ws_lisa_disconnect)
    ok(mgr.lisa is None and "lisa" not in panel.options and mgr.snapshot("main")["plan"]["floors"][0]["rooms"], "panel: disconnected, plan stays")

    # ---- LISA leads, read-only key
    st = await connect({**conf, "key": reader, "way": "from_lisa", "start": "lisa"})
    rev = mgr.snapshot("main")
    changed = json.loads(json.dumps(rev["plan"]))
    changed["floors"][0]["rooms"][0]["name"] = "X"
    await mgr.async_save("main", changed, base_revision=rev["revision"])
    await link.async_sync()
    ok(not link.error and "X" not in {x["name"] for x in mgr.snapshot("main")["plan"]["floors"][0]["rooms"]}, f"LISA leads {link.error}")

    # ---- LISA away: plan stays usable
    PROC.terminate()
    PROC.wait(10)
    await link.async_sync()
    ok(link.error and link.error.startswith("lisa_unreachable") and mgr.snapshot("main")["plan"], "LISA away: plan stays")
    link.async_stop()
    await mgr.async_unload()
    await hass.async_stop(force=True)

env = os.environ | {"LISA_DATA": os.path.join(TMP, "data"), "LISA_FILES": os.path.join(TMP, "files"), "LISA_SETUP_TOKEN": "test-setup",
                    "LISA_PORT": str(PORT), "LISA_HOST": "127.0.0.1"}
for d in ("data", "files"):
    os.makedirs(os.path.join(TMP, d))
PROC = subprocess.Popen([os.environ.get("LISA_PYTHON", sys.executable), os.path.join(os.environ["LISA_APP"], "main.py")], env=env,
                        stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
try:
    for _ in range(150):
        try:
            urllib.request.urlopen(URL + "/health", timeout=1)
            break
        except OSError:
            time.sleep(.1)
    asyncio.run(run(), loop_factory=asyncio.SelectorEventLoop)
    print(n, "checks passed")
finally:
    PROC.kill()
