"""crm ui: the local web app's server and API. All names, firms and addresses are fictional."""

import base64
import http.client
import json

import pytest

from openclaw_crm import CRM, Config, core
from openclaw_crm.db import Invalid
from openclaw_crm.ui.server import UIServer, clean_logos, load_logos, serve_in_thread

TOKEN = "test-token-123"


@pytest.fixture
def seeded(crm):
    with crm.write("owner", "test") as tx:
        harbor = core.upsert_org(tx, name="Harbor Capital", kind="pe_firm", domains=["harbor.example"])["org_id"]
        keel = core.upsert_org(tx, name="Keel Software", kind="company", domains=["keel.example"])["org_id"]
        core.set_relationship(tx, harbor, type="sponsor", tier="A", stage="engaged", next_step="Send recap",
                              next_step_due="2026-12-10")
        core.set_relationship(tx, keel, type="prospect", tier="B", stage="contacted")
        dana = core.upsert_person(tx, full_name="Dana Reyes", emails=["dana@keel.example"], org_id=keel,
                                  role="CEO")["person_id"]
        core.record_touch(tx, person_id=dana, channel="meeting", at="2026-11-02T10:00:00", subject="Intro meeting",
                          source="calendar", source_ref="evt-1")
        core.set_opportunity(tx, org_id=keel, offer="diagnostic", stage="qualified", value=25000)
    return {"harbor": harbor, "keel": keel, "dana": dana}


@pytest.fixture
def server(crm, seeded):
    srv = UIServer(crm, "owner", port=0, token=TOKEN)
    serve_in_thread(srv)
    yield srv
    srv.shutdown()
    srv.server_close()


def request(srv, method, path, body=None, *, cookie=True, ui_header=True, host=None, ctype="application/json"):
    conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
    headers = {}
    if host:
        headers["Host"] = host
    if cookie:
        headers["Cookie"] = f"{srv.cookie_name}={TOKEN}"
    if ui_header:
        headers["X-CRM-UI"] = "1"
    data = None
    if body is not None:
        data = json.dumps(body).encode() if ctype == "application/json" else body
        headers["Content-Type"] = ctype
    conn.request(method, path, body=data, headers=headers)
    res = conn.getresponse()
    raw = res.read()
    conn.close()
    try:
        payload = json.loads(raw) if raw and res.getheader("Content-Type", "").startswith("application/json") else raw
    except ValueError:
        payload = raw
    return res, payload


def api(srv, name, args=None):
    res, payload = request(srv, "POST", "/api/" + name, args or {})
    assert res.status == 200, payload
    return payload


def test_sign_in_with_the_printed_link_only(server):
    res, _ = request(server, "GET", "/", cookie=False)
    assert res.status == 401
    res, _ = request(server, "GET", "/?token=wrong", cookie=False)
    assert res.status == 401
    res, _ = request(server, "GET", f"/?token={TOKEN}", cookie=False)
    assert res.status == 303 and res.getheader("Location") == "/"
    cookie = res.getheader("Set-Cookie")
    assert f"{server.cookie_name}={TOKEN}" in cookie and "HttpOnly" in cookie
    # Lax, not Strict: a link from another page (a dashboard on claude.ai) must land signed in. Another site
    # still cannot read data: that needs a JSON POST with the X-CRM-UI header (test below).
    assert "SameSite=Lax" in cookie and "Strict" not in cookie
    # Opening the app signed in sends the cookie again, so one set before a change to its settings is replaced.
    res, _ = request(server, "GET", "/")
    again = res.getheader("Set-Cookie") or ""
    assert f"{server.cookie_name}={TOKEN}" in again and "HttpOnly" in again and "SameSite=Lax" in again
    # The sign-in outlasts a browser restart (a session cookie left a dashboard link landing on the 401 page),
    # and each visit renews it. A run with a new token still refuses the old cookie.
    assert "Max-Age=34560000" in cookie and "Max-Age=34560000" in again
    res, body = request(server, "GET", "/")
    assert res.status == 200 and b'<script type="module" src="/static/main.js">' in body
    assert "script-src 'self'" in res.getheader("Content-Security-Policy")
    assert res.getheader("X-Frame-Options") == "DENY"
    assert server.url.startswith("http://127.0.0.1:") and server.url.endswith(f"?token={TOKEN}")


def test_requests_from_elsewhere_are_refused(server):
    res, _ = request(server, "GET", "/", host="crm.attacker.example")
    assert res.status == 421
    res, _ = request(server, "POST", "/api/boot", {}, cookie=False)
    assert res.status == 401
    res, _ = request(server, "POST", "/api/boot", {}, ui_header=False)
    assert res.status == 401
    res, _ = request(server, "POST", "/api/boot", b"a=1", ctype="application/x-www-form-urlencoded")
    assert res.status == 415
    res, _ = request(server, "GET", "/api/boot")
    assert res.status == 404
    res, _ = request(server, "GET", "/static/../server.py")
    assert res.status == 404
    res, _ = request(server, "GET", "/static/app.css")
    assert res.status == 200 and res.getheader("Content-Type").startswith("text/css")


def test_only_known_calls(server):
    for name in ("crm_import", "crm_dashboard_snapshot", "nope"):
        res, body = request(server, "POST", "/api/" + name, {})
        assert res.status == 404, name
    res, body = request(server, "POST", "/api/org", {"id": 99999})
    assert res.status == 404 and body["error"] == "not_found"
    res, body = request(server, "POST", "/api/org", {"bogus": 1})
    assert res.status == 400 and body["error"] == "bad_arguments"


def test_reads(server, seeded):
    boot = api(server, "boot")
    assert boot["caller"] == "owner" and boot["human"]
    assert "prospect" in boot["enums"]["rel_types"] and boot["enums"]["stages"][0] == "target"

    orgs = {r["name"]: r for r in api(server, "orgs")["rows"]}
    assert orgs["Keel Software"]["type"] == "prospect" and orgs["Keel Software"]["people"] == 1
    assert orgs["Keel Software"]["open_opportunities"] == 1 and orgs["Keel Software"]["last_touch"] == "2026-11-02"
    assert orgs["Harbor Capital"]["tier"] == "A" and orgs["Harbor Capital"]["domain"] == "harbor.example"

    people = api(server, "people")["rows"]
    assert people[0]["name"] == "Dana Reyes" and people[0]["org"] == "Keel Software"
    assert people[0]["email"] == "dana@keel.example" and people[0]["role"] == "CEO"

    org = api(server, "org", {"id": seeded["keel"]})
    assert org["org"]["name"] == "Keel Software" and org["people"][0]["name"] == "Dana Reyes"
    assert "paths" in org and org["recent_touches"][0]["subject"] == "Intro meeting"
    person = api(server, "person", {"id": seeded["dana"]})
    assert person["person"]["name"] == "Dana Reyes" and "allowed" in person["can_contact"]

    pipe = api(server, "pipeline")["rows"]
    assert {r["key"]: r["stage"] for r in pipe}[f"org-{seeded['keel']}"] == "contacted"
    opps = api(server, "opportunities")["rows"]
    assert opps[0]["org"] == "Keel Software" and opps[0]["value"] == 25000

    home = api(server, "home")
    assert home["pipeline"]["opportunities"]["open"] == 1
    assert home["activity"]["recent"][0]["subject"] == "Intro meeting"
    assert home["activity"]["recent"][0]["orgs"][0]["name"] == "Keel Software"

    found = api(server, "search", {"q": "keel"})
    assert {r["type"] for r in found["results"]} == {"org", "person"}
    assert api(server, "search", {"q": "  "})["results"] == []
    assert api(server, "review")["open"] == 0


def test_writes_are_logged_and_undoable(server, crm, seeded):
    res = api(server, "crm_set_relationship", {"org_id": seeded["keel"], "stage": "meeting", "caller": "someone-else"})
    assert res["batch_id"] and res["record"]["relationship"]["stage"] == "meeting"
    batches = api(server, "changes")["batches"]
    assert batches[0]["batch_id"] == res["batch_id"] and batches[0]["caller"] == "owner"
    history = crm.conn.execute("SELECT to_stage, by FROM crm_stage_history ORDER BY id DESC LIMIT 1").fetchone()
    assert tuple(history) == ("meeting", "owner")

    touch = api(server, "crm_log_touch", {"channel": "call", "subject": "Check-in", "person_ids": [seeded["dana"]]})
    assert touch["touches"][0]["status"] == "added"
    org = api(server, "org", {"id": seeded["keel"]})
    assert org["recent_touches"][0]["subject"] == "Check-in"

    api(server, "crm_undo", {"batch_id": touch["batch_id"]})
    api(server, "crm_undo", {"batch_id": res["batch_id"]})
    assert api(server, "org", {"id": seeded["keel"]})["relationship"]["stage"] == "contacted"

    res, body = request(server, "POST", "/api/crm_set_relationship", {"org_id": seeded["keel"], "stage": "won"})
    assert res.status == 400 and "stage" in body["message"]


def test_a_restricted_caller_sees_only_its_zones(config, seeded):
    config.callers = {"assistant": {"tools": ["*"], "zones": ["yours", "public"]}}
    crm2 = CRM(config)
    with crm2.write("owner", "test") as tx:
        client = core.upsert_org(tx, name="Birch Capital", kind="pe_firm", domains=["birch.example"])["org_id"]
        core.upsert_org(tx, name="Cobalt Care", kind="company", domains=["cobalt.example"], zone="client",
                        zone_org_id=client)
    srv = UIServer(crm2, "assistant", port=0, token=TOKEN)
    serve_in_thread(srv)
    try:
        boot = api(srv, "boot")
        assert not boot["human"] and boot["access"]["zones"] == ["public", "yours"]
        names = {r["name"] for r in api(srv, "orgs")["rows"]}
        assert "Birch Capital" in names and "Cobalt Care" not in names
        assert not [r for r in api(srv, "search", {"q": "cobalt"})["results"]]
    finally:
        srv.shutdown()
        srv.server_close()
        crm2.close()


PNG = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="


def test_the_network_map_and_its_logos(crm, seeded, tmp_path):
    with crm.write("owner", "test") as tx:
        core.set_category(tx, "inv", "Backers", sort=0)
        core.set_category(tx, "co", "Builders", sort=1)
        core.upsert_org(tx, org_id=seeded["harbor"], category="inv")
        core.upsert_org(tx, org_id=seeded["keel"], category="co")
        core.add_org_link(tx, seeded["harbor"], seeded["keel"], kind="owns", label="Majority")
    logos = {"harbor.example": PNG, "keel.example": "javascript:alert(1)", "other.example": PNG,
             "bad.example": "data:text/html;base64,PHA+aGk8L3A+"}
    srv = UIServer(crm, "owner", port=0, token=TOKEN, logos=logos)
    serve_in_thread(srv)
    try:
        net = api(srv, "network")
        firms = {f["name"]: f for f in net["firms"]}
        assert set(firms) == {"Harbor Capital", "Keel Software"}
        assert firms["Keel Software"]["meetings"] == 1 and firms["Keel Software"]["people"] == 1
        assert firms["Harbor Capital"]["category_label"] == "Backers"
        assert [p["name"] for p in net["people"]] == ["Dana Reyes"] and "email" not in net["people"][0]
        assert net["links"][0]["code"] == "backs" and net["links"][0]["label"] == "Majority"
        assert net["logos"] == {"harbor.example": PNG}  # unsafe URLs and domains off the map are left out
        assert api(srv, "org", {"id": seeded["harbor"]})["org"]["category"] == "inv"
    finally:
        srv.shutdown()
        srv.server_close()
    assert clean_logos({"rows": [{"domain": " Harbor.Example ", "logo": PNG}, {"domain": "x.example", "logo": 3}]}) \
        == {"harbor.example": PNG}
    f = tmp_path / "logos.json"
    f.write_text(json.dumps({"rows": [{"domain": "keel.example", "logo": PNG + "<svg>"}]}))
    assert load_logos(f) == {} and load_logos(None) == {}


def test_branding_comes_from_the_config(crm, seeded, tmp_path):
    toml = tmp_path / "crm.toml"
    toml.write_text('[crm]\nhuman_callers = ["owner"]\n\n[ui]\nname = "Example Advisors"\naccent = "#1A5C7A"\n'
                    'ink = "navy"\nheading_font = "Georgia, serif"\n')
    assert Config.load(toml).ui["name"] == "Example Advisors"

    logo = tmp_path / "mark.png"
    logo.write_bytes(base64.b64decode(PNG.split(",", 1)[1]))
    crm.config.ui = {**Config.load(toml).ui, "logo": str(logo)}
    srv = UIServer(crm, "owner", port=0, token=TOKEN)
    serve_in_thread(srv)
    try:
        brand = api(srv, "boot")["brand"]
        assert brand == {"name": "Example Advisors", "mark": "E", "accent": "#1a5c7a", "heading_font": "Georgia, serif",
                         "logo": True}  # "navy" is not a #rrggbb colour, so it is left out
        assert srv.ui.brand_problems == ["[ui] ink is not a #rrggbb colour"]
        res, body = request(srv, "GET", "/brand/logo")
        assert res.status == 200 and res.getheader("Content-Type") == "image/png" and body == logo.read_bytes()
        res, _ = request(srv, "GET", "/brand/logo", cookie=False)
        assert res.status == 401
    finally:
        srv.shutdown()
        srv.server_close()

    crm.config.ui = {"logo": str(tmp_path / "mark.html"), "heading_font": "x;}body{color:red"}
    srv = UIServer(crm, "owner", port=0, token=TOKEN)
    serve_in_thread(srv)
    try:
        assert api(srv, "boot")["brand"] == {"name": "CRM", "mark": "C", "logo": False}
        assert len(srv.ui.brand_problems) == 2
        res, _ = request(srv, "GET", "/brand/logo")
        assert res.status == 404
    finally:
        srv.shutdown()
        srv.server_close()


def test_extra_host_names_come_from_crm_toml_only(crm, seeded):
    # A proxy on this machine (tailscale serve) passes the browser's own Host header through.
    crm.config.ui = {"hosts": ["CRM.Tailnet.example"]}
    srv = UIServer(crm, "owner", port=0, token=TOKEN)
    serve_in_thread(srv)
    try:
        res, _ = request(srv, "GET", "/", host="crm.tailnet.example")
        assert res.status == 200
        res, _ = request(srv, "GET", f"/?token={TOKEN}", cookie=False, host="crm.tailnet.example")
        assert res.status == 303
        res, payload = request(srv, "POST", "/api/boot", {}, host="crm.tailnet.example")
        assert res.status == 200 and "brand" in payload
        res, _ = request(srv, "GET", "/", host="crm.tailnet.example", cookie=False)
        assert res.status == 401  # a listed name still needs the token
        res, _ = request(srv, "GET", "/", host="crm.attacker.example")
        assert res.status == 421
        res, _ = request(srv, "GET", "/", host="other.tailnet.example")
        assert res.status == 421
    finally:
        srv.shutdown()
        srv.server_close()


def test_listens_on_this_machine_only(crm):
    with pytest.raises(Invalid):
        UIServer(crm, "owner", host="0.0.0.0", port=0)
