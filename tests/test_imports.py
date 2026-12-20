from openclaw_crm import importers, queries

from .conftest import counts

PROSPECTS_CSV = """Company,Website,Segment,Tier,Conflict,Next step
Alder Home Care,https://alderhome.example,Home care,A,,Intro via board member
Birch Hospice,birchhospice.example,Hospice,B,Possible competitor to a portfolio company,
Cedar Rehab,cedarrehab.example,Rehab,C,,
Dogwood Therapy,dogwood.example,Therapy,Pass,,
Elm Health,elmhealth.example,Home health,,,
"""

PARTNERS = [
    {"id": "kestrel", "data": {
        "name": "Kestrel Partners", "type": "sponsor", "cadence": 14, "domains": "kestrel.example",
        "last": "2026-12-10", "lastWhat": "Board prep call", "linked": "Northwind Health (placed you)",
        "next": "Send board recap", "notes": "Lead sponsor", "status": "active",
        "contacts": "Ana Ruiz, B. Cole",
        "people": [{"email": "aruiz@kestrel.example", "name": "Ana Ruiz", "last": "2026-12-10", "title": "Partner"},
                   {"email": "bcole@kestrel.example", "name": "B. Cole", "last": "2026-11-02"}]}},
    {"id": "osprey", "data": {
        "name": "Osprey Equity", "type": "client", "cadence": 60, "domains": "osprey.example, ospreyeq.example",
        "last": "2026-09-01", "lastWhat": "", "linked": "", "next": "", "notes": "", "qbName": "Osprey Equity LLC",
        "contacts": "Dee Fox", "people": []}},
]


def test_orgs_import_dry_run_writes_nothing(crm):
    rows = importers.load_rows(text=PROSPECTS_CSV)
    before = counts(crm)
    res = importers.run_import(crm, "orgs", rows, caller="owner", dry_run=True,
                               options={"default_kind": "company"})
    assert counts(crm) == before, "a dry run writes nothing"
    assert res["dry_run"] and res["rows"] == 5 and res["actions"] == {"created": 5}
    assert res["changes_by_table"]["crm_orgs"]["insert"] == 5
    assert res["changes_by_table"]["crm_relationships"]["insert"] == 2


def test_orgs_import_apply_tiers_and_conflicts(crm):
    rows = importers.load_rows(text=PROSPECTS_CSV)
    res = importers.run_import(crm, "orgs", rows, caller="owner", dry_run=False, options={"default_kind": "company"})
    assert res["batch_id"]
    alder = queries.get_org(crm.conn, name="Alder Home Care")
    assert alder["relationship"]["type"] == "prospect" and alder["relationship"]["tier"] == "A"
    assert alder["relationship"]["cadence_days"] == 90
    assert alder["relationship"]["next_step"] == "Intro via board member"
    assert alder["org"]["domains"] == ["alderhome.example"] and alder["org"]["segment"] == "Home care"
    birch = queries.get_org(crm.conn, name="Birch Hospice")
    assert birch["org"]["conflict_flag"] and "competitor" in birch["org"]["conflict_note"]
    assert queries.get_org(crm.conn, name="Cedar Rehab")["relationship"] is None  # C stays in the sheet only
    # A second import matches by domain instead of duplicating.
    again = importers.run_import(crm, "orgs", rows, caller="owner", dry_run=False, options={"default_kind": "company"})
    assert again["actions"] == {"updated": 5}
    assert crm.conn.execute("SELECT COUNT(*) FROM crm_orgs").fetchone()[0] == 5
    # The import can be undone as a whole.
    crm.undo(res["batch_id"], "owner", force=True)
    assert crm.conn.execute("SELECT COUNT(*) FROM crm_orgs").fetchone()[0] == 0


def test_dashboard_partners_import(crm):
    with crm.write("owner", "t") as tx:
        from openclaw_crm import core
        core.upsert_org(tx, name="Northwind Health", kind="company", domains=["northwind.example"])
    res = importers.run_import(crm, "dashboard_partners", PARTNERS, caller="owner", dry_run=False)
    assert res["errors"] == []
    kestrel = queries.get_org(crm.conn, name="Kestrel Partners")
    rel = kestrel["relationship"]
    assert (rel["type"], rel["cadence_days"], rel["next_step"]) == ("sponsor", 14, "Send board recap")
    assert {p["name"] for p in kestrel["people"]} == {"Ana Ruiz", "B. Cole"}  # contacts deduped against people
    assert kestrel["last_touch"]["date"] == "2026-12-10"
    assert kestrel["portfolio"][0]["org"]["name"] == "Northwind Health"
    links = {(l["kind"], l["org"]["name"]) for l in kestrel["links"]}
    assert links == {("owns", "Northwind Health"), ("placed_owner", "Northwind Health")}
    assert any(l["label"] == "Northwind Health (placed you)" for l in kestrel["links"])
    north = queries.get_org(crm.conn, name="Northwind Health")
    assert north["relationship"]["type"] == "portfolio" and north["relationship"]["owner"]["name"] == "Kestrel Partners"

    osprey = queries.get_org(crm.conn, domain="ospreyeq.example")
    assert osprey["org"]["name"] == "Osprey Equity" and "Osprey Equity LLC" in osprey["org"]["aliases"]
    assert osprey["people"][0]["name"] == "Dee Fox"
    # Seed touches date the last touch but are not counted as interactions.
    assert sum(kestrel["touch_counts_by_quarter"].values()) == 0

    snap = queries.dashboard_snapshot(crm.conn)
    names = [d["data"]["name"] for d in snap["docs"]]
    assert names == ["Kestrel Partners", "Osprey Equity"]
    k = snap["docs"][0]
    assert k["id"] == "kestrel" and k["data"]["cadence"] == 14 and k["data"]["last"] == "2026-12-10"
    assert all("phone" not in p for p in k["data"]["people"])

    before = counts(crm)
    importers.run_import(crm, "dashboard_partners", PARTNERS, caller="owner", dry_run=False)
    assert counts(crm) == before


def test_people_and_fireflies_imports(crm):
    people = importers.load_rows(text="Name,Email,Company,Title,Role\nAna Ruiz,aruiz@kestrel.example,Kestrel,Partner,partner\n")
    res = importers.run_import(crm, "people", people, caller="owner", dry_run=False)
    assert res["actions"] == {"created": 1}
    ff = [{"email": "aruiz@kestrel.example"}, {"email": "nobody@kestrel.example"}, {"email": "fred@fireflies.ai"}]
    res = importers.run_import(crm, "fireflies_contacts", ff, caller="sync:fireflies", dry_run=False)
    assert res["actions"] == {"matched": 1, "created": 1, "skipped": 1}
    view = queries.get_org(crm.conn, domain="kestrel.example")
    assert {p["name"] for p in view["people"]} == {"Ana Ruiz", None}
