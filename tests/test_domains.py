"""Subdomains fold into their org's main domain; ignored domains create no org, person or touch.

All names and domains are fictional: this repository is public."""

from openclaw_crm import Config, core, queries
from openclaw_crm import identity as ident
from openclaw_crm.sync import ListProvider, run_job

from .conftest import OWNER, counts


def test_org_domain_folds_subdomains_to_the_main_domain():
    assert ident.org_domain("emails.vendor.example") == "vendor.example"
    assert ident.org_domain("a.b.vendor.example") == "vendor.example"
    assert ident.org_domain("vendor.example") == "vendor.example"
    assert ident.org_domain("https://www.mail.vendor.example/x") == "vendor.example"
    assert ident.org_domain(None) is None


def test_org_domain_keeps_two_part_country_endings():
    assert ident.org_domain("mail.acme.co.uk") == "acme.co.uk"
    assert ident.org_domain("acme.co.uk") == "acme.co.uk"
    assert ident.org_domain("news.acme.com.au") == "acme.com.au"


def test_org_domain_leaves_shared_hosts_alone():
    # Each subdomain of a shared host is a different firm.
    assert ident.org_domain("acme.github.io") == "acme.github.io"
    assert ident.org_domain("acme.onmicrosoft.com") == "acme.onmicrosoft.com"
    assert ident.org_domain("mail.acme.onmicrosoft.com") == "acme.onmicrosoft.com"


def test_classify_address_marks_ignored_domains_and_their_subdomains():
    ignored = ["travel.example"]
    assert ident.classify_address("rewards@email.travel.example", "Hotel Rewards",
                                  ignored_domains=ignored) == "ignored"
    assert ident.classify_address("pat@travel.example", "Pat Lee", ignored_domains=ignored) == "ignored"
    # A label boundary, not a string suffix.
    assert ident.classify_address("pat@nottravel.example", "Pat Lee", ignored_domains=ignored) == "person"
    assert ident.classify_address("pat@travel.example", "Pat Lee") == "person"


def test_subdomains_of_an_auto_created_org_share_one_org(crm):
    with crm.write("assistant", "test") as tx:
        a = core.ensure_org_for_domain(tx, "emails.vendor.example", source="mail")
        b = core.ensure_org_for_domain(tx, "rentals.vendor.example", source="mail")
        c = core.ensure_org_for_domain(tx, "vendor.example", source="mail")
        assert a == b == c
        assert core.org_domains(tx, a) == ["vendor.example"]


def test_an_org_given_a_subdomain_on_purpose_stays_separate(crm):
    with crm.write("assistant", "test") as tx:
        unit = core.upsert_org(tx, name="Big Advisory", domains=["advisory.big.example"])["org_id"]
        parent = core.upsert_org(tx, name="Big", domains=["big.example"])["org_id"]
        assert unit != parent
        assert core.find_org_by_domain(tx, "advisory.big.example") == unit
        assert core.find_org_by_domain(tx, "mail.big.example") == parent


def test_touches_sent_from_a_subdomain_join_the_org_created_later(crm):
    mail = [{"id": "s1", "at": "2026-12-01T09:00:00-08:00", "from": OWNER,
             "to": [{"email": "jane@team.acme.example", "name": "Jane Doe"}], "subject": "Hello"}]
    run_job(crm, "mail", provider=ListProvider(mail))
    org = queries.get_org(crm.conn, domain="acme.example")
    assert org is not None and {p["name"] for p in org["people"]} == {"Jane Doe"}


IGNORED_MAIL = [
    {"id": "t1", "at": "2026-12-01T09:00:00-08:00",
     "from": {"email": "rewards@email.travel.example", "name": "Hotel Rewards"}, "to": [OWNER],
     "subject": "Your stay"},
    {"id": "t2", "at": "2026-12-02T09:00:00-08:00", "from": {"email": "pat@travel.example", "name": "Pat Lee"},
     "to": [OWNER], "subject": "Booking"},
]


def test_mail_from_ignored_domains_creates_no_org_person_or_touch(crm):
    crm.config.ignored_domains = ["travel.example"]
    before = counts(crm)
    first = run_job(crm, "mail", provider=ListProvider(IGNORED_MAIL))
    assert first["stats"].get("skipped_ignored") == 2
    after = counts(crm)
    for table in ("crm_orgs", "crm_org_domains", "crm_people", "crm_person_emails", "crm_touches"):
        assert after[table] == before[table], table
    run_job(crm, "mail", provider=ListProvider(IGNORED_MAIL))
    assert counts(crm)["crm_people"] == before["crm_people"], "a rerun adds nothing either"


def test_ignored_domain_never_becomes_an_org(crm):
    crm.config.ignored_domains = ["travel.example"]
    with crm.write("assistant", "test") as tx:
        assert core.ensure_org_for_domain(tx, "travel.example", source="mail") is None
        assert core.ensure_org_for_domain(tx, "reservations.travel.example", source="mail") is None


def test_a_person_at_an_ignored_domain_can_still_be_added_on_purpose(crm):
    crm.config.ignored_domains = ["travel.example"]
    with crm.write("owner", "test") as tx:
        res = core.upsert_person(tx, full_name="Pat Lee", emails=["pat@travel.example"])
    assert res["person_id"] is not None


def test_config_reads_ignored_domains_lowercased(tmp_path):
    path = tmp_path / "crm.toml"
    path.write_text('[crm]\nignored_domains = ["Travel.Example", "notify.vendor.example"]\n')
    assert Config.load(path).ignored_domains == ["travel.example", "notify.vendor.example"]
