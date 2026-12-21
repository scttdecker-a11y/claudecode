"""crm ui: a local web app over the CRM, for the owner.

It serves the files in static/ and a small JSON API on 127.0.0.1 only. Reads and writes go through the
same tool functions agents use (tools.build_tools), pinned to one caller (the first human caller by default),
so every change lands in the change log with a batch_id the UI can undo.

Safety: the server binds the loopback address and refuses other Host headers (DNS rebinding). The link it
prints carries a random token; opening it sets an HttpOnly, SameSite=Lax cookie, and every other request
needs that cookie. API calls are POSTs with JSON and an X-CRM-UI header, so another site cannot make them.
Data is only ever placed in the page as text (no innerHTML), under a Content-Security-Policy that allows
this origin's scripts alone. To use it from another computer, forward the port over SSH.
"""

from __future__ import annotations

import hmac
import json
import re
import secrets
import sqlite3
import sys
import threading
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from .. import core, queries
from ..access import redact
from ..db import Conflict, CRMError, Invalid, NotFound, PermissionDenied
from ..service import CRM
from ..tools import build_tools

STATIC = Path(__file__).with_name("static")
TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
         ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml"}
LOOPBACK = ("127.0.0.1", "localhost", "::1")
MAX_BODY = 1 << 20
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; "
       "font-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")

# A logo is shown only as a base64 data URL of an image type a browser draws without running anything.
LOGO = re.compile(r"data:image/(png|jpe?g|gif|webp|svg\+xml);base64,[A-Za-z0-9+/=]+")

# Branding, from crm.toml [ui]. Colours are #rrggbb; anything else is dropped, so nothing but a colour, a
# font list or text reaches the page.
HEX = re.compile(r"#[0-9a-fA-F]{6}")
FONT = re.compile(r"[A-Za-z0-9 ,'\"-]{1,120}")
BRAND_COLORS = ("accent", "accent_2", "background", "paper", "ink", "muted", "line")
LOGO_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
              ".gif": "image/gif", ".svg": "image/svg+xml"}
MAX_LOGO = 1 << 20


def clean_brand(ui: dict | None) -> tuple[dict, tuple[bytes, str] | None, list[str]]:
    """The brand the page may use, the logo's bytes and type (or None), and what was left out and why."""
    ui = ui if isinstance(ui, dict) else {}
    problems = []
    name = " ".join(str(ui.get("name") or "").split())[:40] or "CRM"
    mark = "".join(ch for ch in str(ui.get("mark") or "") if ch.isalnum())[:3] or name[:1].upper()
    brand = {"name": name, "mark": mark}
    for key in BRAND_COLORS:
        value = str(ui.get(key) or "").strip()
        if value and HEX.fullmatch(value):
            brand[key] = value.lower()
        elif value:
            problems.append(f"[ui] {key} is not a #rrggbb colour")
    font = str(ui.get("heading_font") or "").strip()
    if font and FONT.fullmatch(font):
        brand["heading_font"] = font
    elif font:
        problems.append("[ui] heading_font may hold only font names, commas and quotes")
    logo = None
    if ui.get("logo"):
        path = Path(str(ui["logo"])).expanduser()
        kind = LOGO_TYPES.get(path.suffix.lower())
        try:
            if not kind:
                raise ValueError("it must be a .png, .jpg, .webp, .gif or .svg file")
            if path.stat().st_size > MAX_LOGO:
                raise ValueError("it is over 1 MB")
            logo = (path.read_bytes(), kind)
        except (OSError, ValueError) as exc:
            problems.append(f"[ui] logo left out: {exc}")
    brand["logo"] = logo is not None
    return brand, logo, problems


# The tools the UI may call by name. crm_import and the snapshot are left to the CLI and agents.
WRITE_TOOLS = ("crm_upsert_org", "crm_upsert_person", "crm_log_touch", "crm_set_relationship",
               "crm_set_opportunity", "crm_set_conflict", "crm_review_queue", "crm_undo")


class UI:
    """The API behind the page: named reads, and the write tools, all as one caller."""

    def __init__(self, crm: CRM, caller: str, logos: dict[str, str] | None = None):
        self.crm = crm
        self.caller = caller
        self.access = crm.access_for(caller)
        self.logos = clean_logos(logos)
        self.brand, self.logo, self.brand_problems = clean_brand(crm.config.ui)
        self.tools = {fn.__name__: fn for fn, _ in build_tools(crm)}
        self.reads = {"boot": self.boot, "home": self.home, "orgs": self.orgs, "people": self.people,
                      "org": self.org, "person": self.person, "pipeline": self.pipeline,
                      "opportunities": self.opportunities, "review": self.review, "changes": self.changes,
                      "search": self.search, "network": self.network}

    def call(self, name: str, args: dict[str, Any]) -> Any:
        if name in self.reads:
            return self.reads[name](**args)
        if name in WRITE_TOOLS:
            args = {k: v for k, v in args.items() if k != "caller"}
            return self.tools[name](caller=self.caller, **args)
        raise NotFound(f"no API call named {name!r}")

    def _query(self, fn, **kw):
        with self.crm.read() as conn:
            return redact(fn(conn, access=self.access, **kw), self.access)

    # --- reads -------------------------------------------------------------------------------------------

    def boot(self) -> dict:
        cfg = self.crm.config
        with self.crm.read() as conn:
            cats = [{"key": r["key"], "label": r["label"]} for r in conn.execute(
                "SELECT key, label FROM crm_categories ORDER BY sort, label")]
            review = conn.execute("SELECT COUNT(*) FROM crm_review_queue WHERE status = 'open'").fetchone()[0]
        rels = self._query(queries.relationship_rows)
        from .. import timeutil
        return {
            "caller": self.caller, "human": cfg.is_human(self.caller), "access": self.access.describe(),
            "brand": self.brand,
            "today": timeutil.today().isoformat(),
            "badges": {"due": sum(1 for r in rels if r["due"]), "review": review},
            "enums": {"org_kinds": list(core.ORG_KINDS), "rel_types": list(core.REL_TYPES),
                      "person_rel_types": list(core.PERSON_REL_TYPES), "tiers": list(core.TIERS),
                      "stages": list(core.STAGES), "channels": list(core.CHANNELS),
                      "opp_stages": list(core.OPP_STAGES), "offers": list(cfg.offers),
                      "opp_sources": list(cfg.opportunity_sources), "conflict_kinds": list(core.CONFLICT_KINDS),
                      "audiences": list(core.AUDIENCES), "categories": cats},
        }

    def home(self) -> dict:
        due = self.tools["crm_due"](caller=self.caller, people_per_org=2)
        pipe = self.tools["crm_pipeline"](caller=self.caller)
        with self.crm.read() as conn:
            review = conn.execute("SELECT COUNT(*) FROM crm_review_queue WHERE status = 'open'").fetchone()[0]
        return {"due": due, "pipeline": {k: pipe[k] for k in ("total", "by_stage", "by_type", "opportunities")},
                "activity": self._query(queries.activity, limit=25), "review_open": review}

    def orgs(self) -> dict:
        return {"rows": self._query(queries.org_rows)}

    def people(self) -> dict:
        return {"rows": self._query(queries.person_rows)}

    def org(self, id: int) -> dict:
        out = self.tools["crm_get_org"](org_id=int(id), recent_touches=60, caller=self.caller)
        out["paths"] = self._paths(org_id=int(id))
        return out

    def person(self, id: int) -> dict:
        out = self.tools["crm_get_person"](person_id=int(id), recent_touches=60, caller=self.caller)
        out["paths"] = self._paths(person_id=int(id))
        try:
            out["can_contact"] = self.tools["crm_can_contact"](person_id=int(id), trigger="event",
                                                               caller=self.caller)
        except CRMError as exc:
            out["can_contact"] = {"error": str(exc)}
        return out

    def _paths(self, **kw) -> dict:
        try:
            return self.tools["crm_paths"](limit=8, caller=self.caller, **kw)
        except CRMError as exc:
            return {"error": str(exc), "paths": []}

    def pipeline(self) -> dict:
        return {"rows": self._query(queries.relationship_rows)}

    def opportunities(self) -> dict:
        return {"rows": self._query(queries.opportunity_rows)}

    def review(self) -> dict:
        return self.tools["crm_review_queue"](action="list", limit=50, caller=self.caller)

    def changes(self) -> dict:
        return self.tools["crm_undo"](caller=self.caller, limit=60)

    def search(self, q: str = "", record_type: str = "any", limit: int = 8) -> dict:
        if not (q or "").strip():
            return {"count": 0, "results": []}
        return self.tools["crm_search"](query=q.strip(), record_type=record_type, limit=limit, caller=self.caller)

    def network(self) -> dict:
        """The network map: firms and people with a group, their people and the ties between them, plus
        the logos (from --logos) of the domains on it."""
        out = self._query(queries.network_rows)
        domains = {f["domain"].lower() for f in out["firms"] if f.get("domain")}
        out["logos"] = {d: self.logos[d] for d in sorted(domains) if d in self.logos}
        return out


def clean_logos(logos) -> dict[str, str]:
    """{domain: data URL}, keeping only image data URLs LOGO allows. Takes a dict, or the {rows: [{domain,
    logo}]} file `crm map-logos` writes."""
    if isinstance(logos, dict) and isinstance(logos.get("rows"), list):
        logos = {r.get("domain"): r.get("logo") for r in logos["rows"] if isinstance(r, dict)}
    out = {}
    for dom, url in (logos or {}).items() if isinstance(logos, dict) else ():
        if isinstance(dom, str) and dom.strip() and isinstance(url, str) and LOGO.fullmatch(url):
            out[dom.strip().lower()] = url
    return out


def load_logos(path: str | Path | None) -> dict[str, str]:
    """Read a `crm map-logos` file; a missing path gives no logos."""
    if not path:
        return {}
    return clean_logos(json.loads(Path(path).expanduser().read_text(encoding="utf-8")))


def _status_of(exc: Exception) -> HTTPStatus:
    if isinstance(exc, NotFound):
        return HTTPStatus.NOT_FOUND
    if isinstance(exc, PermissionDenied):
        return HTTPStatus.FORBIDDEN
    if isinstance(exc, Conflict):
        return HTTPStatus.CONFLICT
    return HTTPStatus.BAD_REQUEST


class Handler(BaseHTTPRequestHandler):
    server: "UIServer"
    server_version = "crm-ui"
    sys_version = ""

    # --- plumbing ----------------------------------------------------------------------------------------

    def log_message(self, fmt, *args):  # quiet unless asked; never logs bodies
        if self.server.verbose:
            sys.stderr.write("crm ui: " + (fmt % args) + "\n")

    def _headers(self, status: int, ctype: str, length: int, extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()

    def _send(self, status: int, body: bytes, ctype: str, extra: dict | None = None) -> None:
        self._headers(status, ctype, len(body), extra)
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, obj) -> None:
        self._send(status, json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _text(self, status: int, text: str) -> None:
        self._send(status, text.encode("utf-8"), "text/plain; charset=utf-8")

    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        port = self.server.server_address[1]
        return host in {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"} or host in self.server.hosts

    def _cookie_ok(self) -> bool:
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie") or "")
        except Exception:
            return False
        morsel = cookie.get(self.server.cookie_name)
        return bool(morsel) and hmac.compare_digest(morsel.value, self.server.token)

    # --- routes ------------------------------------------------------------------------------------------

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        if not self._host_ok():
            return self._text(HTTPStatus.MISDIRECTED_REQUEST, "Open the CRM at the address crm ui printed.")
        url = urlsplit(self.path)
        if url.path == "/":
            # Max-Age (400 days, Chrome's cap): the sign-in survives a browser restart and each visit renews it.
            cookie = {"Set-Cookie": f"{self.server.cookie_name}={self.server.token}; Path=/; Max-Age=34560000; "
                                    "HttpOnly; SameSite=Lax"}
            token = (parse_qs(url.query).get("token") or [""])[0]
            if token and hmac.compare_digest(token, self.server.token):
                return self._send(HTTPStatus.SEE_OTHER, b"", "text/plain", {"Location": "/", **cookie})
            if not self._cookie_ok():
                return self._text(HTTPStatus.UNAUTHORIZED,
                                  "Open the link crm ui printed (it carries this session's token).")
            return self._file("index.html", cookie)  # sent again, so an older cookie takes today's settings
        if url.path.startswith("/static/"):
            if not self._cookie_ok():
                return self._text(HTTPStatus.UNAUTHORIZED, "Not signed in.")
            return self._file(url.path[len("/static/"):])
        if url.path == "/brand/logo":
            if not self._cookie_ok():
                return self._text(HTTPStatus.UNAUTHORIZED, "Not signed in.")
            if not self.server.ui.logo:
                return self._text(HTTPStatus.NOT_FOUND, "No logo is set.")
            body, kind = self.server.ui.logo
            return self._send(HTTPStatus.OK, body, kind)
        if url.path == "/favicon.ico":
            return self._send(HTTPStatus.NO_CONTENT, b"", "text/plain")
        return self._text(HTTPStatus.NOT_FOUND, "Not found.")

    def _file(self, name: str, extra: dict | None = None) -> None:
        path = (STATIC / name).resolve()
        if STATIC.resolve() not in path.parents or path.suffix not in TYPES or not path.is_file():
            return self._text(HTTPStatus.NOT_FOUND, "Not found.")
        self._send(HTTPStatus.OK, path.read_bytes(), TYPES[path.suffix], extra)

    def do_POST(self):
        if not self._host_ok():
            return self._json(HTTPStatus.MISDIRECTED_REQUEST, {"error": "bad_host"})
        if not self._cookie_ok() or self.headers.get("X-CRM-UI") != "1":
            return self._json(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized",
                                                        "message": "open the link crm ui printed"})
        url = urlsplit(self.path)
        if not url.path.startswith("/api/"):
            return self._json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
        if not (self.headers.get("Content-Type") or "").startswith("application/json"):
            return self._json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"error": "json_only"})
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0 or length > MAX_BODY:
            return self._json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "too_large"})
        try:
            args = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(args, dict):
                raise ValueError("the body must be a JSON object")
        except ValueError as exc:
            return self._json(HTTPStatus.BAD_REQUEST, {"error": "bad_json", "message": str(exc)})
        name = url.path[len("/api/"):]
        try:
            result = self.server.ui.call(name, args)
        except CRMError as exc:
            return self._json(_status_of(exc), {"error": getattr(exc, "code", "error"), "message": str(exc)})
        except TypeError as exc:  # unknown or missing arguments
            return self._json(HTTPStatus.BAD_REQUEST, {"error": "bad_arguments", "message": str(exc)})
        except (ValueError, sqlite3.Error) as exc:
            return self._json(HTTPStatus.BAD_REQUEST, {"error": "invalid", "message": str(exc)})
        except Exception as exc:  # pragma: no cover - logged, never shown
            sys.stderr.write(f"crm ui: {name} failed: {type(exc).__name__}: {exc}\n")
            return self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "server_error",
                                                                  "message": "the server hit an error; see its log"})
        self._json(HTTPStatus.OK, result)


class UIServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, crm: CRM, caller: str, *, host: str = "127.0.0.1", port: int = 8765,
                 token: str | None = None, verbose: bool = False, logos: dict[str, str] | None = None):
        if host not in LOOPBACK:
            raise Invalid("crm ui listens on this machine only (127.0.0.1); forward the port over SSH to "
                          "use it from another computer")
        if host == "::1":
            import socket
            self.address_family = socket.AF_INET6
        super().__init__((host, port), Handler)
        self.ui = UI(crm, caller, logos)
        self.token = token or secrets.token_urlsafe(24)
        self.cookie_name = f"crm_ui_{self.server_address[1]}"
        self.verbose = verbose
        # [ui] hosts: names a proxy on this machine forwards with (e.g. tailscale serve); still loopback only.
        hosts = crm.config.ui.get("hosts") if isinstance(crm.config.ui, dict) else None
        self.hosts = {str(h).strip().lower() for h in hosts if str(h).strip()} if isinstance(hosts, list) else set()

    @property
    def url(self) -> str:
        host, port = self.server_address[:2]
        host = f"[{host}]" if ":" in host else host
        return f"http://{host}:{port}/?token={self.token}"


def serve_in_thread(server: UIServer) -> threading.Thread:
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return t


__all__ = ["UI", "UIServer", "WRITE_TOOLS", "clean_brand", "clean_logos", "load_logos", "serve_in_thread"]
