"""Read Apple Messages and Apple Contacts on the Mac, read-only.

Only message metadata is read (handle, date, sent or received); the text and attachment
columns are never selected. Messages are rolled up into one record per handle per local day.
Grant Full Disk Access to the process that runs this job, or chat.db cannot be opened.
"""

from __future__ import annotations

import glob
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from .. import identity as ident
from .. import timeutil

APPLE_EPOCH = 978307200  # 2001-01-01T00:00:00Z


def apple_time_to_unix(value: int | float) -> float:
    """chat.db dates are seconds since 2001, or nanoseconds since 2001 on newer macOS."""
    value = float(value or 0)
    if value > 1e11:
        value = value / 1e9
    return value + APPLE_EPOCH


def _ro(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def load_contacts(addressbook_dir: str | Path) -> dict[str, dict]:
    """Index Apple Contacts cards by E.164 phone and by lower-case email."""
    base = Path(addressbook_dir).expanduser()
    paths = [Path(p) for p in glob.glob(str(base / "Sources" / "*" / "AddressBook-v22.abcddb"))]
    if (base / "AddressBook-v22.abcddb").exists():
        paths.append(base / "AddressBook-v22.abcddb")
    index: dict[str, dict] = {}
    for path in paths:
        try:
            conn = _ro(path)
        except sqlite3.Error:
            continue
        try:
            cards: dict[int, dict] = {}
            for r in conn.execute("SELECT Z_PK, ZFIRSTNAME, ZLASTNAME, ZORGANIZATION FROM ZABCDRECORD"):
                name = " ".join(p for p in (r["ZFIRSTNAME"], r["ZLASTNAME"]) if p) or None
                cards[r["Z_PK"]] = {"name": name, "organization": r["ZORGANIZATION"], "emails": [], "phones": []}
            for r in conn.execute("SELECT ZOWNER, ZADDRESS FROM ZABCDEMAILADDRESS"):
                e = ident.normalize_email(r["ZADDRESS"])
                if e and r["ZOWNER"] in cards:
                    cards[r["ZOWNER"]]["emails"].append(e)
            for r in conn.execute("SELECT ZOWNER, ZFULLNUMBER FROM ZABCDPHONENUMBER"):
                p = ident.normalize_phone(r["ZFULLNUMBER"])
                if p and r["ZOWNER"] in cards:
                    cards[r["ZOWNER"]]["phones"].append(p)
        except sqlite3.Error:
            continue
        finally:
            conn.close()
        for card in cards.values():
            for key in card["emails"] + card["phones"]:
                index.setdefault(key, card)
    return index


class AppleMessagesProvider:
    """Daily rollups of Apple Messages, newest ROWID kept as the cursor."""

    def __init__(self, chat_db: str | Path, addressbook_dir: str | Path | None = None):
        self.chat_db = Path(chat_db).expanduser()
        self.addressbook_dir = addressbook_dir

    @classmethod
    def from_config(cls, config) -> "AppleMessagesProvider":
        return cls(config.messages_chat_db, config.addressbook_dir)

    def fetch(self, cursor):
        last = int(cursor or 0)
        conn = _ro(self.chat_db)
        try:
            rows = conn.execute(
                "SELECT m.ROWID AS rowid, m.date AS date, m.is_from_me AS is_from_me, h.id AS handle "
                "FROM message m JOIN handle h ON h.ROWID = m.handle_id "
                "WHERE m.ROWID > ? AND m.handle_id > 0 ORDER BY m.ROWID", (last,)).fetchall()
        finally:
            conn.close()
        contacts = load_contacts(self.addressbook_dir) if self.addressbook_dir else {}
        days: dict[tuple[str, str], dict] = {}
        for r in rows:
            last = max(last, r["rowid"])
            ts = apple_time_to_unix(r["date"])
            local = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(timeutil.zone())
            handle = r["handle"]
            key = (handle, local.date().isoformat())
            rec = days.setdefault(key, {"handle": handle, "date": key[1], "at": local.isoformat(),
                                        "directions": set(), "count": 0})
            rec["directions"].add("out" if r["is_from_me"] else "in")
            rec["count"] += 1
            if local.isoformat() > rec["at"]:
                rec["at"] = local.isoformat()
        out = []
        for rec in days.values():
            rec["directions"] = sorted(rec["directions"])
            handle = rec["handle"]
            lookup = ident.normalize_email(handle) if "@" in handle else ident.normalize_phone(handle)
            card = contacts.get(lookup or "")
            if card:
                rec["contact"] = {"name": card["name"], "emails": card["emails"], "phones": card["phones"]}
            out.append(rec)
        return out, str(last)
