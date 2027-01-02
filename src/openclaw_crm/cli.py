"""Command line: the same operations as the tools, plus init, serve, ui, sync, checks and schema inspection.

Every command prints JSON. Imports are dry runs unless --apply is given.
"""

from __future__ import annotations

import argparse
import json
import sys

from . import importers, queries, timeutil
from .db import CRMError
from .service import CRM


def _print(obj) -> None:
    json.dump(obj, sys.stdout, indent=2, ensure_ascii=False, default=str)
    sys.stdout.write("\n")


def _json_arg(text: str | None):
    return json.loads(text) if text else None


def acceptance_checks(crm: CRM, *, expect_dashboard_orgs: int | None = None, expect_contacts: int | None = None,
                      top_n: int = 20) -> dict:
    """Checks from the build brief that need no outside data."""
    from . import identity as ident
    conn = crm.conn
    checks = []

    # Every merged record has a merge log entry.
    missing = []
    for table, rtype in (("crm_people", "person"), ("crm_orgs", "org")):
        for r in conn.execute(f"SELECT id, merged_into_id FROM {table} WHERE merged_into_id IS NOT NULL"):
            if not conn.execute("SELECT 1 FROM crm_merges WHERE record_type = ? AND merged_id = ? AND undone_at IS NULL",
                                (rtype, r["id"])).fetchone():
                missing.append({"record_type": rtype, "id": r["id"]})
    checks.append({"check": "merge log covers every merge", "ok": not missing, "missing": missing[:20]})

    # No duplicate people among the most-contacted addresses.
    top = conn.execute("SELECT via, COUNT(DISTINCT event_key) AS n FROM crm_touches WHERE via LIKE '%@%' "
                       "GROUP BY via ORDER BY n DESC LIMIT ?", (top_n,)).fetchall()
    suspects = []
    for r in top:
        pid = conn.execute("SELECT person_id FROM crm_person_emails WHERE email = ?", (r["via"],)).fetchone()
        if not pid:
            continue
        p = conn.execute("SELECT id, full_name FROM crm_people WHERE id = ?", (pid[0],)).fetchone()
        domain = ident.email_domain(r["via"])
        if not p["full_name"] or not domain:
            continue
        for o in conn.execute("SELECT DISTINCT p.id, p.full_name FROM crm_people p JOIN crm_person_emails e "
                              "ON e.person_id = p.id WHERE p.merged_into_id IS NULL AND p.id != ? AND e.email LIKE ?",
                              (p["id"], f"%@{domain}")):
            if ident.names_match(p["full_name"], o["full_name"]):
                suspects.append({"email": r["via"], "person": dict(p), "possible_duplicate": dict(o)})
    checks.append({"check": f"no duplicate people for the {top_n} most-contacted addresses", "ok": not suspects,
                   "suspects": suspects})

    # Dashboard firms imported.
    n = conn.execute("SELECT COUNT(DISTINCT s.source_ref) FROM crm_sources s JOIN crm_orgs o ON o.id = s.record_id "
                     "WHERE s.record_type = 'org' AND s.source = 'dashboard'").fetchone()[0]
    item = {"check": "dashboard firms exist as orgs", "dashboard_docs_seen": n}
    if expect_dashboard_orgs is not None:
        item["ok"] = n >= expect_dashboard_orgs
        item["expected"] = expect_dashboard_orgs
    checks.append(item)

    # Relationship log imported as person-level relationships with cadence and follow-up dates.
    n = conn.execute("SELECT COUNT(DISTINCT s.source_ref) FROM crm_sources s JOIN crm_people p ON p.id = s.record_id "
                     "WHERE s.record_type = 'person' AND s.source = 'dashboard' AND s.source_ref LIKE 'contacts/%' "
                     "AND p.merged_into_id IS NULL").fetchone()[0]
    rels = conn.execute("SELECT COUNT(*) AS n, SUM(cadence_days IS NULL) AS no_cadence FROM crm_relationships "
                        "WHERE person_id IS NOT NULL").fetchone()
    item = {"check": "relationship log exists as person-level relationships", "contacts_docs_seen": n,
            "person_relationships": rels["n"], "without_cadence": rels["no_cadence"] or 0}
    if expect_contacts is not None:
        item["ok"] = n >= expect_contacts and rels["n"] >= expect_contacts and not rels["no_cadence"]
        item["expected"] = expect_contacts
    checks.append(item)

    # Every relationship and opportunity has a stage history entry for its current stage.
    gaps = conn.execute(
        "SELECT COUNT(*) FROM crm_opportunities o WHERE NOT EXISTS (SELECT 1 FROM crm_stage_history h "
        "WHERE h.record_type = 'opportunity' AND h.record_id = o.id AND h.to_stage = o.stage)").fetchone()[0]
    checks.append({"check": "opportunity stages have history", "ok": gaps == 0, "missing": gaps})

    checks.append({"check": "open review items", "count": conn.execute(
        "SELECT COUNT(*) FROM crm_review_queue WHERE status = 'open'").fetchone()[0]})
    return {"ok": all(c.get("ok", True) for c in checks), "checks": checks}


def export_messages(config, out_path: str, days: int = 7) -> dict:
    """On the Mac: write the last ``days`` of Apple Messages daily rollups (metadata only) as JSONL, for
    ``crm sync messages --input`` on whichever host runs the CRM. Re-exporting a day is harmless."""
    from datetime import timedelta
    from pathlib import Path

    from . import timeutil
    from .sync.apple import AppleMessagesProvider
    records, _ = AppleMessagesProvider.from_config(config).fetch(None)
    since = (timeutil.today() - timedelta(days=max(1, days))).isoformat()
    kept = [r for r in records if r["date"] >= since]
    path = Path(out_path).expanduser()
    with path.open("w", encoding="utf-8") as f:
        for r in kept:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    return {"path": str(path), "records": len(kept), "since": since}


# The page's datasets: file name, dataset id, and the queries whose code goes in the file's meta.
PAGE_FILES = (("relationships.json", "relationships"), ("network_firms.json", "network_firms"),
              ("network_people.json", "network_people"), ("network_links.json", "network_links"))


def _page_meta(as_of: str, rule: str, fns) -> list[dict]:
    """meta for a page file: the date, the rule, and the code that made the rows, read from the installed
    module so a reader can check it."""
    import inspect
    meta = [{"label": "Made by", "value": "crm export-page"}, {"label": "As of", "value": as_of},
            {"label": "Rule", "value": rule}]
    for fn in fns:
        meta.append({"label": f"queries.{fn.__name__}", "value": inspect.getsource(fn), "type": "code",
                     "lang": "python"})
    return meta


def export_page(crm: CRM, out: str, as_of: str | None = None) -> dict:
    """Write the CRM page's data as flat {rows, meta} JSON files.

    out ending in .json: relationships only, to that file. Otherwise out is a folder, and it gets
    relationships.json, network_firms.json, network_people.json and network_links.json; the result lists them
    with their dataset ids, for the scheduled task that uploads them to the page."""
    from pathlib import Path
    as_of_day = (timeutil.parse_date(as_of) if as_of else timeutil.today()).isoformat()
    rels = queries.relationship_rows(crm.conn, as_of=as_of_day)
    rel_doc = {"rows": rels, "meta": _page_meta(
        as_of_day, "due: days since the last touch over cadence_days, or never touched, and not put off",
        (queries.relationship_rows, queries.due_state, queries.is_put_off))}
    path = Path(out).expanduser()
    if path.suffix.lower() == ".json":
        path.write_text(json.dumps(rel_doc, ensure_ascii=False, indent=1), encoding="utf-8")
        return {"path": str(path), "rows": len(rels), "due": sum(1 for r in rels if r["due"])}
    path.mkdir(parents=True, exist_ok=True)
    net = queries.network_rows(crm.conn, as_of=as_of_day)
    net_rule = ("counts: the map's baselines through their date plus the CRM's meetings and sent email after it; "
                "weight = meetings + emails / 3; recency: Active within 60 days, Recent within 183, else Dormant")
    docs = {"relationships": rel_doc}
    for key in ("firms", "people", "links"):
        docs[f"network_{key}"] = {"rows": net[key], "meta": _page_meta(
            as_of_day, net_rule, (queries.network_rows, queries.contact_counts, queries.recency))}
    files = []
    for name, dataset in PAGE_FILES:
        target = path / name
        target.write_text(json.dumps(docs[dataset], ensure_ascii=False, indent=1), encoding="utf-8")
        files.append({"dataset": dataset, "path": str(target), "rows": len(docs[dataset]["rows"])})
    return {"artifact": crm.config.page_artifact, "as_of": as_of_day, "files": files,
            "due": sum(1 for r in rels if r["due"])}


def map_logos(html_path: str, out_path: str) -> dict:
    """Copy the logos out of the saved relationship map page, keyed by domain, for the page's logo dataset.
    Only data:image URLs are kept."""
    from pathlib import Path
    data = importers.map_data_from_html(Path(html_path).expanduser().read_text(encoding="utf-8"))
    rows = []
    for n in data.get("orgs") or []:
        logo, dom = n.get("logo") or "", (n.get("dom") or "").strip().lower()
        if dom and isinstance(logo, str) and logo.startswith("data:image/") and ";base64," in logo[:40]:
            rows.append({"domain": dom, "logo": logo})
    Path(out_path).expanduser().write_text(json.dumps({"rows": rows}, ensure_ascii=False), encoding="utf-8")
    return {"path": out_path, "logos": len(rows)}


def run_ui(config, *, port: int = 8765, caller: str | None = None, open_browser: bool = False,
           verbose: bool = False, logos: str | None = None) -> int:
    """Serve the web app on 127.0.0.1 until interrupted. The printed link carries this run's token;
    CRM_UI_TOKEN fixes the token instead (for a launchd agent with a bookmark). logos: a `crm map-logos`
    file for the network page."""
    import os
    import webbrowser

    from .ui.server import UIServer, load_logos
    caller = (caller or (config.human_callers or ["owner"])[0]).strip()
    try:
        logo_map = load_logos(logos)
    except (OSError, ValueError) as exc:
        _print({"error": "bad_logos", "message": f"cannot read the logos file: {exc}"})
        return 1
    crm = CRM(config, pinned_caller=caller)
    try:
        server = UIServer(crm, caller, port=port, token=os.environ.get("CRM_UI_TOKEN") or None, verbose=verbose,
                          logos=logo_map)
    except (CRMError, OSError) as exc:
        crm.close()
        _print({"error": "cannot_start", "message": str(exc)})
        return 1
    out = {"url": server.url, "caller": caller, "db": str(config.db_path), "logos": len(logo_map),
           "brand": server.ui.brand["name"], "note": "listening on this machine only; Ctrl-C stops it"}
    if server.ui.brand_problems:
        out["brand_problems"] = server.ui.brand_problems
    _print(out)
    sys.stdout.flush()
    if open_browser:
        webbrowser.open(server.url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        crm.close()
    return 0


def openclaw_describe(crm: CRM) -> dict:
    from .entities import columns_of, open_readonly, table_names
    path = crm.config.ie_db_path
    if not path:
        raise CRMError("set CRM_IE_DB_PATH or ie_db_path in crm.toml")
    conn = open_readonly(path)
    try:
        wanted = ["entities", "contacts", "contact_activities", "engagement_observations", "engagement_orgs"]
        tables = table_names(conn)
        out = {}
        for t in wanted:
            if t in tables:
                out[t] = {"columns": columns_of(conn, t),
                          "rows": conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]}
            else:
                out[t] = None
        out["_other_tables"] = sorted(tables - set(wanted))
        return out
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="crm", description="OpenClaw CRM")
    ap.add_argument("--config", help="path to crm.toml")
    ap.add_argument("--db", help="path to crm.db (overrides config)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="create the database")
    sub.add_parser("stats", help="row counts")
    s = sub.add_parser("serve", help="run the MCP server")
    s.add_argument("--transport", default="stdio", choices=["stdio", "streamable-http", "sse"])
    s.add_argument("--caller", dest="pin", metavar="NAME",
                   help="pin every tool call to this caller (one server per agent)")

    s = sub.add_parser("search")
    s.add_argument("query", nargs="?")
    s.add_argument("--type", dest="record_type", default="any")
    s.add_argument("--kind")
    s.add_argument("--rel-type")
    s.add_argument("--tier")
    s.add_argument("--stage")
    s.add_argument("--limit", type=int, default=25)
    s = sub.add_parser("org")
    s.add_argument("ref", help="org id, name or domain")
    s = sub.add_parser("person")
    s.add_argument("ref", help="person id, email or name")
    s = sub.add_parser("due")
    s.add_argument("--as-of")
    s = sub.add_parser("pipeline")
    s.add_argument("--type")
    s = sub.add_parser("snapshot", help="dashboard documents (partners or the contacts relationship log)")
    s.add_argument("--collection", default="partners", choices=["partners", "contacts"])
    s.add_argument("--types", help="comma list; partners default sponsor,client,relationship")
    s = sub.add_parser("can-contact", help="may an agent send this person an unrequested note now?")
    s.add_argument("person", help="person id or email")
    s.add_argument("--agent")
    s.add_argument("--trigger", default="event", choices=["cadence", "event", "request"])
    s.add_argument("--topic")
    s = sub.add_parser("paths", help="warm paths to a person or org")
    s.add_argument("ref", help="person id or email, or org:<id|name|domain>")
    s = sub.add_parser("attribution", help="what prepared notes led to")
    s.add_argument("--start")
    s.add_argument("--end")
    s.add_argument("--agent")
    s.add_argument("--format")
    s.add_argument("--detail", action="store_true")

    s = sub.add_parser("import", help="bulk import (dry run unless --apply)")
    s.add_argument("format", choices=importers.FORMATS)
    s.add_argument("path")
    s.add_argument("--apply", action="store_true")
    s.add_argument("--mapping", help='JSON, e.g. {"name": "Company"}')
    s.add_argument("--options", help='JSON, e.g. {"default_kind": "company"}')
    s.add_argument("--caller", help="defaults to the first human caller in the config")
    s.add_argument("--all-rows", action="store_true", help="show every row result")

    s = sub.add_parser("sync", help="run a sync job")
    s.add_argument("job")
    s.add_argument("--input", help="JSON/JSONL file or directory of records (or ie.db for openclaw)")
    s.add_argument("--dry-run", action="store_true")

    s = sub.add_parser("review", help="list or resolve merge candidates")
    s.add_argument("--resolve", type=int, metavar="ID")
    s.add_argument("--as", dest="resolution", choices=["same", "moved", "different"])
    s.add_argument("--keep", choices=["a", "b"])
    s.add_argument("--caller", help="defaults to the first human caller in the config")

    s = sub.add_parser("undo")
    s.add_argument("batch_id", nargs="?")
    s.add_argument("--force", action="store_true")
    s.add_argument("--caller", help="defaults to the first human caller in the config")

    s = sub.add_parser("check", help="acceptance checks")
    s.add_argument("--expect-dashboard-orgs", type=int)
    s.add_argument("--expect-contacts", type=int, help="number of relationship-log documents imported")
    sub.add_parser("openclaw-describe", help="print ie.db's relevant table schemas")
    s = sub.add_parser("export-page", help="the CRM page's data: a folder of JSON files (or one .json file)")
    s.add_argument("out", help="a folder for all the page's files, or a .json path for relationships only")
    s.add_argument("--as-of")
    s = sub.add_parser("map-logos", help="copy the logos out of the saved relationship map page")
    s.add_argument("html")
    s.add_argument("out")
    s = sub.add_parser("ui", help="the web app, on this machine only (127.0.0.1)")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--caller", dest="ui_caller", metavar="NAME",
                   help="who the app acts as; defaults to the first human caller in the config")
    s.add_argument("--open", action="store_true", help="open it in the browser")
    s.add_argument("--verbose", action="store_true", help="log each request (paths only)")
    s.add_argument("--logos", metavar="FILE", help="logos for the network page: the file crm map-logos writes")
    s = sub.add_parser("export-messages", help="on the Mac: Apple Messages rollups as JSONL for another host")
    s.add_argument("out")
    s.add_argument("--days", type=int, default=7)

    args = ap.parse_args(argv)
    from .config import Config
    config = Config.load(args.config)
    if args.db:
        from pathlib import Path
        config.db_path = Path(args.db)

    if args.cmd == "export-messages":
        _print(export_messages(config, args.out, args.days))
        return 0

    if args.cmd == "ui":
        return run_ui(config, port=args.port, caller=args.ui_caller, open_browser=args.open, verbose=args.verbose,
                      logos=args.logos)

    if args.cmd == "serve":
        from .server import build_server
        build_server(CRM(config, pinned_caller=args.pin)).run(transport=args.transport)
        return 0

    crm = CRM(config)
    if getattr(args, "caller", "unset") is None:
        args.caller = (config.human_callers or ["owner"])[0]
    try:
        conn = crm.conn
        if args.cmd == "init":
            _print({"db": str(config.db_path), **crm.stats()})
        elif args.cmd == "stats":
            _print(crm.stats())
        elif args.cmd == "search":
            _print(queries.search(conn, query=args.query, record_type=args.record_type, kind=args.kind,
                                  rel_type=args.rel_type, tier=args.tier, stage=args.stage, limit=args.limit))
        elif args.cmd == "org":
            ref = args.ref
            kw = {"org_id": int(ref)} if ref.isdigit() else ({"domain": ref} if "." in ref and " " not in ref
                                                               else {"name": ref})
            try:
                _print(queries.get_org(conn, entities=crm.entities, **kw))
            except CRMError:
                if "domain" in kw:
                    _print(queries.get_org(conn, name=ref, entities=crm.entities))
                else:
                    raise
        elif args.cmd == "person":
            ref = args.ref
            kw = {"person_id": int(ref)} if ref.isdigit() else ({"email": ref} if "@" in ref else {"name": ref})
            _print(queries.get_person(conn, **kw))
        elif args.cmd == "due":
            _print(queries.due(conn, as_of=args.as_of))
        elif args.cmd == "pipeline":
            _print(queries.pipeline(conn, rel_type=args.type))
        elif args.cmd == "snapshot":
            _print(queries.dashboard_snapshot(conn, collection=args.collection,
                                              types=args.types.split(",") if args.types else None))
        elif args.cmd == "can-contact":
            from . import outreach
            ref = args.person
            pid = queries.resolve_person_id(conn, **({"person_id": int(ref)} if ref.isdigit() else {"email": ref}))
            _print(outreach.can_contact(conn, config, person_id=pid, agent=args.agent, trigger=args.trigger,
                                        topic=args.topic))
        elif args.cmd == "paths":
            from . import outreach
            ref = args.ref
            if ref.startswith("org:"):
                ref = ref[4:]
                kw = {"org_id": int(ref)} if ref.isdigit() else (
                    {"domain": ref} if "." in ref and " " not in ref else {"name": ref})
                _print(outreach.paths(conn, org_id=queries.resolve_org_id(conn, **kw)))
            else:
                pid = queries.resolve_person_id(conn, **({"person_id": int(ref)} if ref.isdigit() else {"email": ref}))
                _print(outreach.paths(conn, person_id=pid))
        elif args.cmd == "attribution":
            from . import outreach
            _print(outreach.attribution(conn, config, start=args.start, end=args.end, agent=args.agent,
                                        format=args.format, detail=args.detail))
        elif args.cmd == "import":
            rows = importers.load_rows(path=args.path)
            _print(importers.run_import(crm, args.format, rows, caller=args.caller, dry_run=not args.apply,
                                        mapping=_json_arg(args.mapping), options=_json_arg(args.options),
                                        show_rows=len(rows) if args.all_rows else 25))
        elif args.cmd == "sync":
            from .sync import run_job
            _print(run_job(crm, args.job, input_path=args.input, dry_run=args.dry_run))
        elif args.cmd == "review":
            if args.resolve is not None:
                from . import core
                with crm.write(args.caller, "cli:review") as tx:
                    res = core.resolve_review(tx, args.resolve, args.resolution or "same", keep=args.keep)
                    res["batch_id"] = tx.root_batch_id
                _print(res)
            else:
                _print(queries.review_items(conn, limit=50))
        elif args.cmd == "undo":
            if args.batch_id:
                _print(crm.undo(args.batch_id, args.caller, force=args.force))
            else:
                _print(queries.recent_batches(conn))
        elif args.cmd == "check":
            _print(acceptance_checks(crm, expect_dashboard_orgs=args.expect_dashboard_orgs,
                                     expect_contacts=args.expect_contacts))
        elif args.cmd == "export-page":
            _print(export_page(crm, args.out, args.as_of))
        elif args.cmd == "map-logos":
            _print(map_logos(args.html, args.out))
        elif args.cmd == "openclaw-describe":
            _print(openclaw_describe(crm))
    except CRMError as exc:
        _print(exc.to_dict())
        return 1
    finally:
        crm.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
