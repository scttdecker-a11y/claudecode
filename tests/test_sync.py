import sqlite3

from openclaw_crm import core, queries
from openclaw_crm.sync import ListProvider, run_job
from openclaw_crm.sync.apple import AppleMessagesProvider

from .conftest import OWNER, counts

MAIL = [
    {"id": "m1", "at": "2026-12-01T09:00:00-08:00", "from": {"email": "jane.doe@acme.example", "name": "Jane Doe"},
     "to": [OWNER], "cc": ["Kai Moss <kai@acme.example>", "notes@acme.example"], "subject": "Q4 review"},
    {"id": "m2", "at": "2026-12-02T09:00:00-08:00", "from": OWNER,
     "to": [{"email": "jane.doe@acme.example"}, {"email": "ap@acme.example"}], "subject": "Invoice 1042"},
    {"id": "m3", "at": "2026-12-03T09:00:00-08:00", "from": "news@list.example", "to": [OWNER],
     "subject": "Weekly digest", "labels": ["CATEGORY_PROMOTIONS"]},
    {"id": "m4", "at": "2026-12-04T09:00:00-08:00", "from": {"email": "pal@webmail.example", "name": "Old Pal"},
     "to": [OWNER], "subject": "Dinner"},
]


def test_mail_sync_creates_people_orgs_touches_and_rerun_adds_nothing(crm):
    first = run_job(crm, "mail", provider=ListProvider(MAIL))
    s = first["stats"]
    assert s["skipped_bulk"] == 1 and s["skipped_role"] == 1 and s["billing_mailboxes"] == 1
    org = queries.get_org(crm.conn, domain="acme.example")
    assert {p["name"] for p in org["people"]} == {"Jane Doe", "Kai Moss"}
    assert org["org"]["billing_emails"] == ["ap@acme.example"]
    assert org["org"]["kind"] == "other"
    jane = queries.get_person(crm.conn, email="jane.doe@acme.example")
    assert [t["direction"] for t in jane["recent_touches"]] == ["out", "in"]
    # Webmail: a person but no org.
    assert queries.get_person(crm.conn, email="pal@webmail.example")["affiliations"] == []

    before = counts(crm)
    second = run_job(crm, "mail", provider=ListProvider(MAIL))
    assert counts(crm) == before, "a rerun adds zero rows"
    assert second["stats"]["touches_existing"] >= 4


def test_excluded_account_and_mass_mail(crm, config):
    config.excluded_accounts = ["old@consult.example"]
    big = {"id": "m9", "at": "2026-12-05T09:00:00-08:00", "from": OWNER, "subject": "Holiday note",
           "to": [f"p{i}@many.example" for i in range(30)]}
    skipped = {"id": "m8", "at": "2026-12-05T09:00:00-08:00", "from": "x@acme.example", "to": [OWNER],
               "account": "old@consult.example"}
    res = run_job(crm, "mail", provider=ListProvider([big, skipped]))
    assert res["stats"]["skipped_mass_mail"] == 1 and res["stats"]["skipped_excluded_account"] == 1
    assert crm.conn.execute("SELECT COUNT(*) FROM crm_touches").fetchone()[0] == 0


EVENT = {"id": "evt1", "ical_uid": "uid-1@google.com", "start": "2026-12-08T10:00:00-08:00",
         "summary": "Acme / Owner sync", "attendees": [
             {"email": OWNER, "self": True}, {"email": "jane.doe@acme.example", "name": "Jane Doe"},
             {"email": "room-4@resource.calendar.google.com", "resource": True},
             {"email": "declined@acme.example", "response": "declined"}]}
TRANSCRIPT = {"id": "ff1", "title": "Acme / Owner sync", "date": "2026-12-08T10:03:00-08:00",
              "attendees": [{"email": "jane.doe@acme.example"}, {"email": OWNER}]}


def test_fireflies_and_calendar_count_as_one_touch(crm):
    run_job(crm, "calendar", provider=ListProvider([EVENT]))
    run_job(crm, "fireflies", provider=ListProvider([TRANSCRIPT]))
    touches = crm.conn.execute("SELECT * FROM crm_touches WHERE channel = 'meeting'").fetchall()
    assert len(touches) == 1
    jane = queries.get_person(crm.conn, email="jane.doe@acme.example")
    assert jane["recent_touches"][0]["also_from"] == ["fireflies"]
    before = counts(crm)
    run_job(crm, "fireflies", provider=ListProvider([TRANSCRIPT]))
    run_job(crm, "calendar", provider=ListProvider([EVENT]))
    assert counts(crm) == before


def test_fireflies_first_then_calendar_also_dedupes(crm):
    run_job(crm, "fireflies", provider=ListProvider([TRANSCRIPT]))
    run_job(crm, "calendar", provider=ListProvider([EVENT]))
    assert crm.conn.execute("SELECT COUNT(*) FROM crm_touches").fetchone()[0] == 1


def test_back_to_back_calendar_meetings_stay_separate(crm):
    second = dict(EVENT, id="evt2", ical_uid="uid-2@google.com", start="2026-12-08T10:30:00-08:00")
    run_job(crm, "calendar", provider=ListProvider([EVENT, second]))
    assert crm.conn.execute("SELECT COUNT(*) FROM crm_touches").fetchone()[0] == 2


def test_calendar_skips_all_day_declined_and_future(crm):
    events = [dict(EVENT, id="a", start="2026-12-09", all_day=True),
              dict(EVENT, id="b", self_response="declined"),
              dict(EVENT, id="c", start="2099-01-01T10:00:00-08:00")]
    res = run_job(crm, "calendar", provider=ListProvider(events))
    assert res["stats"]["skipped_all_day"] == 1 and res["stats"]["skipped_declined"] == 1
    assert res["stats"]["skipped_future"] == 1


def _chat_db(path, rows):
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE handle (ROWID INTEGER PRIMARY KEY, id TEXT);
        CREATE TABLE message (ROWID INTEGER PRIMARY KEY, guid TEXT, text TEXT, date INTEGER, is_from_me INTEGER,
                              handle_id INTEGER);
    """)
    conn.execute("INSERT INTO handle VALUES (1, '+15550102000')")
    conn.execute("INSERT INTO handle VALUES (2, '+15550109999')")
    for rowid, handle, apple_ns, from_me in rows:
        conn.execute("INSERT INTO message VALUES (?, ?, 'secret body text', ?, ?, ?)",
                     (rowid, f"g{rowid}", apple_ns, from_me, handle))
    conn.commit()
    conn.close()


def _address_book(base):
    src = base / "Sources" / "ABC"
    src.mkdir(parents=True)
    conn = sqlite3.connect(src / "AddressBook-v22.abcddb")
    conn.executescript("""
        CREATE TABLE ZABCDRECORD (Z_PK INTEGER PRIMARY KEY, ZFIRSTNAME TEXT, ZLASTNAME TEXT, ZORGANIZATION TEXT);
        CREATE TABLE ZABCDEMAILADDRESS (ZOWNER INTEGER, ZADDRESS TEXT);
        CREATE TABLE ZABCDPHONENUMBER (ZOWNER INTEGER, ZFULLNUMBER TEXT);
        INSERT INTO ZABCDRECORD VALUES (1, 'Dana', 'Reyes', 'Northwind');
        INSERT INTO ZABCDEMAILADDRESS VALUES (1, 'dana@northwind.example');
        INSERT INTO ZABCDPHONENUMBER VALUES (1, '(555) 010-2000');
    """)
    conn.commit()
    conn.close()


def test_messages_link_through_contacts_and_roll_up_by_day(crm, tmp_path):
    with crm.write("owner", "t") as tx:
        core.upsert_person(tx, full_name="Dana Reyes", emails=["dana@northwind.example"])
    ns = lambda unix: int((unix - 978307200) * 1e9)  # noqa: E731
    day = 1796220000  # 2026-12-01 in Pacific time
    _chat_db(tmp_path / "chat.db", [(1, 1, ns(day), 0), (2, 1, ns(day + 600), 1), (3, 2, ns(day), 0)])
    _address_book(tmp_path / "ab")
    provider = AppleMessagesProvider(tmp_path / "chat.db", tmp_path / "ab")
    records, cursor = provider.fetch(None)
    assert cursor == "3"
    assert all("secret" not in str(r) for r in records), "message text is never read"
    res = run_job(crm, "messages", provider=provider)
    assert res["stats"]["skipped_unknown_handle"] == 1, "no person is created from a phone alone"
    dana = queries.get_person(crm.conn, email="dana@northwind.example")
    assert dana["person"]["phones"] == ["+15550102000"]
    assert [(t["channel"], t["direction"]) for t in dana["recent_touches"]] == [("text", "both")]
    before = counts(crm)
    run_job(crm, "messages", provider=AppleMessagesProvider(tmp_path / "chat.db", tmp_path / "ab"))
    assert counts(crm) == before


def test_quickbooks_links_customers_and_records_invoices(crm):
    with crm.write("owner", "t") as tx:
        core.upsert_org(tx, name="Leading Light", kind="company", domains=["leadinglight.example"])
    records = [
        {"type": "customer", "id": "11", "display_name": "Leading Light", "email": "ap@leadinglight.example"},
        {"type": "customer", "id": "12", "display_name": "LeadingLight Inc.", "email": "cfo@leadinglight.example",
         "given_name": "Robin", "family_name": "Hale"},
        {"type": "customer", "id": "13", "display_name": "Sample Customer"},
        {"type": "invoice", "id": "900", "customer_id": "12", "txn_date": "2026-11-30", "doc_number": "1042"},
    ]
    res = run_job(crm, "quickbooks", provider=ListProvider(records))
    assert res["stats"]["customers_skipped"] == 1
    org = queries.get_org(crm.conn, name="Leading Light")
    assert sorted(org["relationship"]["qb_customer_ids"]) == ["11", "12"]
    assert org["relationship"]["type"] == "client" and org["relationship"]["cadence_days"] == 60
    assert org["org"]["billing_emails"] == ["ap@leadinglight.example"]
    assert org["people"][0]["name"] == "Robin Hale" and org["people"][0]["role"] == "billing"
    assert org["last_touch"]["channel"] == "invoice" and org["last_touch"]["subject"] == "Invoice 1042"
    before = counts(crm)
    run_job(crm, "quickbooks", provider=ListProvider(records))
    assert counts(crm) == before


def test_due_and_pipeline(crm):
    with crm.write("owner", "t") as tx:
        s = core.upsert_org(tx, name="Sponsor One", kind="pe_firm", domains=["s1.example"])["org_id"]
        c = core.upsert_org(tx, name="Client One", kind="pe_firm", domains=["c1.example"])["org_id"]
        p = core.upsert_org(tx, name="Prospect One", kind="company")["org_id"]
        q = core.upsert_org(tx, name="Prospect Two", kind="company", conflict_note="Possible competitor")["org_id"]
        core.set_relationship(tx, s, type="sponsor")
        core.set_relationship(tx, c, type="client", next_step="Send recap", next_step_due="2026-12-10")
        core.set_relationship(tx, p, type="prospect", tier="C", stage="target")
        core.set_relationship(tx, q, type="prospect", tier="A", stage="contacted")
        pid = core.resolve_person(tx, emails=["x@s1.example"], name="Xi Yu", source="mail")["person_id"]
        core.record_touch(tx, person_id=pid, channel="email", at="2026-12-01T09:00:00-08:00", source="mail",
                          source_ref="z1", via="x@s1.example")
        cid = core.resolve_person(tx, emails=["y@c1.example"], name="Yo Lin", source="mail")["person_id"]
        core.record_touch(tx, person_id=cid, channel="email", at="2026-11-01T09:00:00-08:00", source="mail",
                          source_ref="z2", via="y@c1.example")
    d = queries.due(crm.conn, as_of="2026-12-18")
    assert [g["type"] for g in d["groups"]] == ["sponsor", "prospect"]
    assert d["groups"][0]["orgs"][0]["overdue_by_days"] == 3
    assert d["groups"][0]["orgs"][0]["people"][0]["email"] == "x@s1.example"
    prospect = d["groups"][1]["orgs"][0]
    assert prospect["name"] == "Prospect Two" and prospect["conflict_flag"] and prospect["cadence_days"] == 90
    assert [n["name"] for n in d["next_steps_due"]] == ["Client One"]
    assert "Client One" not in [o["name"] for g in d["groups"] for o in g["orgs"]]  # 47 days < 60
    pipe = queries.pipeline(crm.conn, rel_type="prospect")
    assert pipe["by_stage"] == {"target": 1, "contacted": 1} and pipe["by_tier"] == {"C": 1, "A": 1}

    with crm.write("daily-brief", "t") as tx:
        core.set_relationship(tx, p, tier="B")
    assert queries.get_org(crm.conn, org_id=p)["relationship"]["cadence_days"] == 90


def test_messages_export_for_another_host(crm, config, tmp_path):
    """When the CRM runs away from the Mac, the Mac exports rollups and the CRM host syncs the file."""
    from openclaw_crm.cli import export_messages
    with crm.write("owner", "t") as tx:
        core.upsert_person(tx, full_name="Dana Reyes", emails=["dana@northwind.example"])
    ns = lambda unix: int((unix - 978307200) * 1e9)  # noqa: E731
    _chat_db(tmp_path / "chat.db", [(1, 1, ns(1796220000), 0)])
    _address_book(tmp_path / "ab")
    config.messages_chat_db, config.addressbook_dir = tmp_path / "chat.db", tmp_path / "ab"
    out = export_messages(config, str(tmp_path / "messages.jsonl"), days=36500)
    assert out["records"] == 1
    assert "secret" not in (tmp_path / "messages.jsonl").read_text()
    res = run_job(crm, "messages", input_path=str(tmp_path / "messages.jsonl"))
    assert res["stats"]["phones_added"] == 1
    before = counts(crm)
    run_job(crm, "messages", input_path=str(tmp_path / "messages.jsonl"))
    assert counts(crm) == before
