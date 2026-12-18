"""Command line: the same operations as the tools, plus init, serve, sync, checks and schema inspection.

Every command prints JSON. Imports are dry runs unless --apply is given.
"""

from __future__ import annotations

import argparse
import json
import sys

from . import importers, queries
from .db import CRMError
from .service import CRM


def _print(obj) -> None:
    json.dump(obj, sys.stdout, indent=2, ensure_ascii=False, default=str)
    sys.stdout.write("\n")


def _json_arg(text: str | None):
    return json.loads(text) if text else None


def acceptance_checks(crm: CRM, *, expect_dashboard_orgs: int | None = None, top_n: int = 20) -> dict:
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

    checks.append({"check": "open review items", "count": conn.execute(
        "SELECT COUNT(*) FROM crm_review_queue WHERE status = 'open'").fetchone()[0]})
    return {"ok": all(c.get("ok", True) for c in checks), "checks": checks}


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
    s = sub.add_parser("snapshot", help="dashboard partner documents")
    s.add_argument("--types", help="comma list, default sponsor,client,relationship")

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
    sub.add_parser("openclaw-describe", help="print ie.db's relevant table schemas")

    args = ap.parse_args(argv)
    from .config import Config
    config = Config.load(args.config)
    if args.db:
        from pathlib import Path
        config.db_path = Path(args.db)

    if args.cmd == "serve":
        from .server import build_server
        build_server(CRM(config)).run(transport=args.transport)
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
            _print(queries.dashboard_snapshot(conn, types=args.types.split(",") if args.types else None))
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
            _print(acceptance_checks(crm, expect_dashboard_orgs=args.expect_dashboard_orgs))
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
