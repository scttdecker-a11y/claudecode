"""Normalization and matching rules for identity resolution. Pure functions, no database.

The rules from the brief:

* Exact email match, case-insensitive, is the same person.
* Same domain and same normalized name is the same person; "A. Sefaj" matches
  "Arsi Sefaj" only when no other A. Sefaj is at that domain.
* A phone links to a person only through Apple Contacts, never on its own.
* The same name at different domains goes to a review queue, never an automatic merge.
* A signature or calendar display name beats an email local part; initials-only
  names stay until a better source appears.
* Webmail domains never create an org; an org gets the main domain, not a sender's subdomain.
* Ignored domains (crm.toml) are senders to skip: no org, person or touch.
* Role mailboxes, conference rooms and meeting bots are not people; accounts-payable
  mailboxes are kept on the org as billing contacts.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Iterable

WEBMAIL_DOMAINS = {
    "gmail.com", "googlemail.com", "yahoo.com", "ymail.com", "rocketmail.com", "hotmail.com",
    "outlook.com", "live.com", "msn.com", "icloud.com", "me.com", "mac.com", "aol.com",
    "protonmail.com", "proton.me", "pm.me", "gmx.com", "gmx.net", "mail.com", "fastmail.com",
    "hey.com", "zoho.com", "yandex.com", "comcast.net", "att.net", "sbcglobal.net",
    "verizon.net", "bellsouth.net", "cox.net", "charter.net", "earthlink.net", "optonline.net",
    "frontier.com", "q.com", "msn.cn", "qq.com", "163.com", "126.com",
}

# Local parts that are mailboxes, not people.
ROLE_LOCALPARTS = {
    "notes", "allstaff", "all", "all-staff", "everyone", "staff", "team", "dealteam", "deal-team",
    "deals", "info", "hello", "hi", "contact", "contactus", "support", "help", "helpdesk",
    "admin", "administrator", "office", "noreply", "no-reply", "donotreply", "do-not-reply",
    "notifications", "notification", "notify", "alerts", "alert", "calendar", "calendar-notification",
    "mailer-daemon", "postmaster", "bounce", "bounces", "newsletter", "newsletters", "news",
    "marketing", "sales", "careers", "jobs", "hr", "recruiting", "recruitment", "talent",
    "press", "media", "events", "webinars", "feedback", "service", "customerservice",
    "receipts", "orders", "updates", "digest", "community", "partners", "investors", "ir",
    "legal", "compliance", "privacy", "security", "it", "ops", "operations", "reception",
    "frontdesk", "scheduling", "meetings", "assistant", "inbox", "mail", "email", "webmaster",
    "dse", "docusign", "dropbox", "zoom", "calendly",
}

# Accounts-payable and billing mailboxes: kept on the org, never people.
AP_LOCALPARTS = {
    "ap", "accountspayable", "accounts.payable", "accounts-payable", "accounts_payable",
    "payables", "invoice", "invoices", "billing", "bills", "ar", "accountsreceivable",
    "accounting", "finance", "payments", "payment", "remittance", "remittances", "vendorpayments",
    "vendors", "vendor", "procurement", "purchasing", "expenses",
}

ROLE_PREFIXES = ("noreply", "no-reply", "no_reply", "donotreply", "do-not-reply", "notification",
                 "bounce", "mailer-daemon", "auto-", "automated")

# Meeting recorders and bots, and calendar resources.
BOT_DOMAINS = {
    "fireflies.ai", "otter.ai", "read.ai", "fathom.video", "tldv.io", "fellow.app", "grain.com",
    "gong.io", "chorus.ai", "avoma.com", "sembly.ai", "meetgeek.ai", "krisp.ai", "notta.ai",
    "resource.calendar.google.com", "group.calendar.google.com", "calendar-server.bounces.google.com",
}
BOT_NAME_WORDS = ("notetaker", "note taker", "fireflies", "otter.ai", "read.ai", "fathom",
                  "meeting bot", "recorder", "assistant bot", "conference room", "meeting room",
                  "boardroom", "board room", "zoom room")

HONORIFICS = {"mr", "mrs", "ms", "miss", "mx", "dr", "prof", "sir", "dame", "rev", "hon"}
SUFFIXES = {"jr", "sr", "ii", "iii", "iv", "v", "md", "phd", "dds", "do", "cfa", "cpa", "mba",
            "esq", "jd", "rn", "pe", "cfp", "pmp", "ms", "ma", "bsn", "mph", "facs", "facp"}

ORG_SUFFIXES = {"inc", "incorporated", "llc", "l l c", "lp", "l p", "llp", "ltd", "limited", "co",
                "corp", "corporation", "company", "plc", "gmbh", "ag", "sa", "pllc", "pc", "the"}

# How much a name from each source is trusted. A higher number replaces a lower one.
NAME_SOURCE_QUALITY = {
    "manual": 100,          # a human caller
    "import": 80,           # dashboard partner list, CSV imports
    "openclaw_contacts": 75,
    "signature": 70,
    "agent": 65,            # an automated tool caller
    "calendar": 60,
    "quickbooks": 55,
    "mail": 50,             # a From/To display name
    "openclaw": 50,
    "apple_contacts": 50,
    "fireflies": 40,
    "local_part": 10,       # guessed from the email address
}
INITIAL_PENALTY = 30

_EMAIL_RE = re.compile(r"^[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9-]+)+$")


# --- emails and domains --------------------------------------------------------------

def normalize_email(value: str | None) -> str | None:
    if not value:
        return None
    text = str(value).strip().strip("<>").strip()
    if text.lower().startswith("mailto:"):
        text = text[7:]
    text = text.strip().strip(".,;").lower()
    return text if _EMAIL_RE.match(text) else None


def split_email(email: str) -> tuple[str, str]:
    local, _, domain = email.rpartition("@")
    return local, domain


def email_domain(email: str | None) -> str | None:
    email = normalize_email(email)
    return split_email(email)[1] if email else None


def normalize_domain(value: str | None) -> str | None:
    """Accept a bare domain, an email address or a URL; return the lower-case host without www."""
    if not value:
        return None
    text = str(value).strip().lower()
    if "@" in text and "/" not in text:
        text = text.rpartition("@")[2]
    text = re.sub(r"^[a-z][a-z0-9+.-]*://", "", text)
    text = text.split("/")[0].split("?")[0].split("#")[0].split(":")[0].strip(".")
    if text.startswith("www."):
        text = text[4:]
    return text if re.match(r"^[a-z0-9-]+(\.[a-z0-9-]+)+$", text) else None


# Endings of two labels, where the org's own name is the third label from the right.
TWO_PART_SUFFIXES = {
    "co.uk", "org.uk", "ac.uk", "gov.uk", "me.uk", "ltd.uk", "plc.uk", "com.au", "net.au", "org.au",
    "co.nz", "org.nz", "co.jp", "or.jp", "co.kr", "co.in", "com.br", "com.mx", "com.sg", "com.hk",
    "com.cn", "co.za", "co.il", "com.tr", "com.ar", "co.id", "com.my", "com.ph",
}
# Shared hosts: each subdomain is a different firm, so the org's domain keeps one label more.
SHARED_HOST_SUFFIXES = {
    "onmicrosoft.com", "github.io", "herokuapp.com", "vercel.app", "netlify.app", "pages.dev", "web.app",
    "firebaseapp.com", "azurewebsites.net", "blogspot.com", "wixsite.com", "myshopify.com",
    "squarespace.com", "substack.com", "wordpress.com", "notion.site",
}


def org_domain(value: str | None) -> str | None:
    """The main domain an org owns: emails.vendor.com and rentals.vendor.com both give vendor.com.

    Two-part country endings (acme.co.uk) and shared hosts (acme.github.io) keep one label more."""
    domain = normalize_domain(value)
    if not domain:
        return None
    labels = domain.split(".")
    keep = 2
    if ".".join(labels[-2:]) in TWO_PART_SUFFIXES or ".".join(labels[-2:]) in SHARED_HOST_SUFFIXES:
        keep = 3
    return ".".join(labels[-keep:])


def domain_in(domain: str | None, domains: Iterable[str]) -> bool:
    """True when the domain is one of these or a subdomain of one (at a label boundary)."""
    return bool(domain) and any(domain == d or domain.endswith("." + d) for d in domains if d)


def is_webmail(domain: str | None, extra: Iterable[str] = ()) -> bool:
    return bool(domain) and (domain in WEBMAIL_DOMAINS or domain in set(extra))


def _local_core(local: str) -> str:
    return local.split("+")[0]


def is_ap_mailbox(email: str) -> bool:
    local = _local_core(split_email(email)[0])
    return local in AP_LOCALPARTS or local.replace(".", "") in AP_LOCALPARTS


def classify_address(email: str | None, name: str | None = None, *,
                     extra_role_localparts: Iterable[str] = (), ignored_domains: Iterable[str] = ()) -> str:
    """Return 'person', 'ap', 'role', 'bot', 'ignored' or 'invalid'.

    ignored: the address is at one of ignored_domains or a subdomain of one (vendors' and travel senders)."""
    email = normalize_email(email)
    if not email:
        return "invalid"
    local, domain = split_email(email)
    if domain_in(domain, ignored_domains):
        return "ignored"
    core = _local_core(local)
    if domain in BOT_DOMAINS or domain.endswith(".calendar.google.com"):
        return "bot"
    lname = (name or "").lower()
    if any(word in lname for word in BOT_NAME_WORDS):
        return "bot"
    if is_ap_mailbox(email):
        return "ap"
    roles = ROLE_LOCALPARTS | set(extra_role_localparts)
    if core in roles or core.replace(".", "") in roles or core.startswith(ROLE_PREFIXES):
        return "role"
    if re.search(r"(conf(erence)?[-_.]?room|meeting[-_.]?room|boardroom)", core):
        return "role"
    return "person"


# --- phones ---------------------------------------------------------------------------

def normalize_phone(value: str | None, default_country: str = "1") -> str | None:
    """Return an E.164 phone number, or None. US/Canada numbers may omit the country code."""
    if not value:
        return None
    text = str(value).strip()
    if text.lower().startswith("tel:"):
        text = text[4:]
    text = re.split(r"(?:ext\.?|x|#)\s*\d+$", text, flags=re.I)[0]
    plus = text.startswith("+") or text.startswith("00")
    digits = re.sub(r"\D", "", text)
    if text.startswith("00"):
        digits = digits[2:]
    if not digits:
        return None
    if plus:
        return "+" + digits if 8 <= len(digits) <= 15 else None
    if len(digits) == 10 and default_country == "1":
        return "+1" + digits
    if len(digits) == 11 and digits.startswith("1"):
        return "+" + digits
    if 8 <= len(digits) <= 15:
        return "+" + digits
    return None


# --- names ----------------------------------------------------------------------------

def _strip_accents(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))


def clean_display_name(name: str | None) -> str | None:
    """Tidy a display name as it appears in a header or attendee list; None if it is not a name."""
    if not name:
        return None
    text = str(name).strip().strip("'\"").strip()
    text = re.sub(r"\s*\((?:guest|external|via [^)]*|he/him|she/her|they/them)\)\s*", " ", text, flags=re.I)
    text = re.sub(r"\s*\[[^\]]*\]\s*", " ", text)
    text = re.sub(r"\s+", " ", text).strip(" ,;-")
    if not text or "@" in text:
        return None
    if "," in text:
        parts = [p.strip() for p in text.split(",")]
        tail = [p for p in parts[1:] if p.lower().strip(".") not in SUFFIXES]
        if len(parts) == 2 and tail and " " not in parts[0]:
            text = f"{tail[0]} {parts[0]}"  # "Sefaj, Arsi" -> "Arsi Sefaj"
        else:
            text = " ".join(p for p in parts if p.lower().strip(".") not in SUFFIXES)
    if not re.search(r"[A-Za-z\u00C0-\u024F]", text):
        return None
    if text.isupper() or text.islower():
        text = " ".join(w.capitalize() if len(w) > 2 else w.upper() if len(w) == 1 else w.capitalize()
                        for w in text.split())
    return text


def name_tokens(name: str | None) -> list[str]:
    """Lower-case, accent-free name tokens without honorifics or suffixes."""
    if not name:
        return []
    text = _strip_accents(str(name)).lower()
    text = re.sub(r"\([^)]*\)", " ", text)
    text = re.sub(r"[\"“”]([^\"“”]*)[\"“”]", " ", text)  # nicknames in quotes
    text = text.replace("’", "'")
    if "," in text:
        first, _, rest = text.partition(",")
        rest_words = [w for w in re.split(r"[\s.]+", rest) if w]
        if rest_words and all(w in SUFFIXES for w in rest_words):
            text = first
        elif rest_words and " " not in first.strip():
            text = rest + " " + first
    raw = re.split(r"[\s.]+", text)
    tokens = []
    for tok in raw:
        tok = re.sub(r"[^a-z'\-]", "", tok).strip("-'")
        if not tok:
            continue
        if tok in HONORIFICS or tok in SUFFIXES:
            continue
        tokens.append(tok)
    return tokens


def name_parts(name: str | None) -> tuple[str, str] | None:
    """(first, last) of a name, or None when it has fewer than two tokens."""
    tokens = name_tokens(name)
    if len(tokens) < 2:
        return None
    return tokens[0], tokens[-1]


def has_initial_first(name: str | None) -> bool:
    parts = name_parts(name)
    return bool(parts) and len(parts[0]) == 1


def is_initials_only(name: str | None) -> bool:
    tokens = name_tokens(name)
    return bool(tokens) and all(len(t) == 1 for t in tokens)


def names_match(a: str | None, b: str | None) -> str | None:
    """'exact' when first and last names agree, 'initial' when one first name is the other's
    initial and the last names agree, else None. Middle names are ignored."""
    pa, pb = name_parts(a), name_parts(b)
    if not pa or not pb or pa[1] != pb[1]:
        return None
    fa, fb = pa[0], pb[0]
    if fa == fb:
        return "exact" if len(fa) > 1 else "initial"
    if (len(fa) == 1 and fb.startswith(fa)) or (len(fb) == 1 and fa.startswith(fb)):
        return "initial"
    return None


def name_quality(name: str | None, source: str) -> int:
    if not name:
        return 0
    base = NAME_SOURCE_QUALITY.get(source, 50)
    if is_initials_only(name) or len(name_tokens(name)) < 2:
        return max(1, base - INITIAL_PENALTY - 10)
    if has_initial_first(name):
        return max(1, base - INITIAL_PENALTY)
    return base


def name_from_local_part(email: str | None) -> str | None:
    """Guess "Arsi Sefaj" from "arsi.sefaj@..."; None when the local part does not split into words."""
    email = normalize_email(email)
    if not email:
        return None
    local = _local_core(split_email(email)[0])
    parts = [p for p in re.split(r"[._-]+", local) if p]
    if len(parts) < 2 or len(parts) > 3 or any(re.search(r"\d", p) for p in parts):
        return None
    if all(len(p) == 1 for p in parts):
        return None
    return " ".join(p.capitalize() for p in parts)


# --- orgs ------------------------------------------------------------------------------

def org_name_key(name: str | None) -> str:
    """A key for comparing organization names: accents, punctuation and legal suffixes removed."""
    if not name:
        return ""
    text = _strip_accents(str(name)).lower().replace("&", " and ")
    text = re.sub(r"\([^)]*\)", " ", text)
    text = re.sub(r"[^a-z0-9 ]+", " ", text)
    words = [w for w in text.split() if w]
    while words and words[-1] in ORG_SUFFIXES:
        words.pop()
    while words and words[0] == "the":
        words.pop(0)
    return "".join(words)  # "Blue Harbor" and "BlueHarbor Inc." share a key


def org_name_from_domain(domain: str) -> str:
    """A placeholder name for an org known only by its domain: 'acmecapital.com' -> 'acmecapital.com'."""
    return domain


ORG_KIND_FROM_SUGGESTED = {
    "pe_firm": "pe_firm", "pe": "pe_firm", "private_equity": "pe_firm", "vc": "pe_firm",
    "venture": "pe_firm", "investor": "pe_firm", "fund": "pe_firm",
    "company": "company", "portfolio": "company", "portco": "company", "target": "company",
    "prospect": "company", "client": "company", "startup": "company",
    "search_firm": "search_firm", "search": "search_firm", "recruiter": "search_firm",
    "executive_search": "search_firm",
    "bank_consultant": "bank_consultant", "bank": "bank_consultant", "banker": "bank_consultant",
    "investment_bank": "bank_consultant", "consultant": "bank_consultant", "consulting": "bank_consultant",
    "advisor": "bank_consultant", "advisory": "bank_consultant",
    "expert_network": "expert_network",
}


def map_org_kind(value: str | None) -> str | None:
    if not value:
        return None
    key = re.sub(r"[^a-z_]+", "_", str(value).strip().lower()).strip("_")
    return ORG_KIND_FROM_SUGGESTED.get(key)
