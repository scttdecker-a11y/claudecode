from openclaw_crm import identity as ident


def test_email_and_domain_normalization():
    assert ident.normalize_email("  <Jane.Doe@Acme.EXAMPLE> ") == "jane.doe@acme.example"
    assert ident.normalize_email("mailto:a@b.example") == "a@b.example"
    assert ident.normalize_email("not an email") is None
    assert ident.normalize_domain("https://www.Acme.example/about?x=1") == "acme.example"
    assert ident.normalize_domain("person@acme.example") == "acme.example"
    assert ident.normalize_domain("nonsense") is None


def test_phone_normalization():
    assert ident.normalize_phone("(555) 010-2000") == "+15550102000"
    assert ident.normalize_phone("1-555-010-2000") == "+15550102000"
    assert ident.normalize_phone("+44 20 7946 0000") == "+442079460000"
    assert ident.normalize_phone("123") is None


def test_classify_addresses():
    assert ident.classify_address("jane@acme.example") == "person"
    assert ident.classify_address("notes@acme.example") == "role"
    assert ident.classify_address("allstaff@acme.example") == "role"
    assert ident.classify_address("dealteam@acme.example") == "role"
    assert ident.classify_address("no-reply@acme.example") == "role"
    assert ident.classify_address("ap@acme.example") == "ap"
    assert ident.classify_address("accounts.payable@acme.example") == "ap"
    assert ident.classify_address("fred@fireflies.ai") == "bot"
    assert ident.classify_address("c_123@resource.calendar.google.com") == "bot"
    assert ident.classify_address("x@acme.example", "Acme Notetaker") == "bot"
    assert ident.classify_address("boardroom-3@acme.example") == "role"


def test_name_matching():
    assert ident.names_match("Arsi Sefaj", "arsi sefaj") == "exact"
    assert ident.names_match("Arsi Sefaj", "A. Sefaj") == "initial"
    assert ident.names_match("Sefaj, Arsi", "Arsi Q. Sefaj") == "exact"
    assert ident.names_match("Arsi Sefaj", "Arsi Smith") is None
    assert ident.names_match("Dr. José Núñez Jr.", "Jose Nunez") == "exact"
    assert ident.names_match("Arsi", "Arsi Sefaj") is None


def test_name_quality_prefers_better_sources():
    assert ident.name_quality("Arsi Sefaj", "calendar") > ident.name_quality("Arsi Sefaj", "local_part")
    assert ident.name_quality("Arsi Sefaj", "signature") > ident.name_quality("Arsi Sefaj", "mail")
    # Initials lose to a full name from a lower-ranked source.
    assert ident.name_quality("A. Sefaj", "import") < ident.name_quality("Arsi Sefaj", "calendar")


def test_display_names_and_local_parts():
    assert ident.clean_display_name("Sefaj, Arsi") == "Arsi Sefaj"
    assert ident.clean_display_name("Jane Doe (Guest)") == "Jane Doe"
    assert ident.clean_display_name("jane@acme.example") is None
    assert ident.clean_display_name("JANE DOE") == "Jane Doe"
    assert ident.name_from_local_part("arsi.sefaj@acme.example") == "Arsi Sefaj"
    assert ident.name_from_local_part("asefaj@acme.example") is None


def test_org_name_key():
    assert ident.org_name_key("Leading Light, Inc.") == ident.org_name_key("LeadingLight")
    assert ident.org_name_key("The Acme Group LLC") == ident.org_name_key("acme group")
    assert ident.org_name_key("Smith & Co") == ident.org_name_key("Smith and Co.")


def test_webmail():
    assert ident.is_webmail("gmail.com")
    assert not ident.is_webmail("acme.example")
