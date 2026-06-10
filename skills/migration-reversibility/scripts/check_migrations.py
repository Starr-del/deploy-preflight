#!/usr/bin/env python3
"""migration-reversibility: flag irreversible or deploy-dangerous SQL migrations.

Offline. Stdlib only. Scans .sql migration files (Supabase, Prisma, Drizzle,
plain) for operations that can't be rolled back or that lock/break a live app:

  DATA_LOSS (irreversible):
    - DROP TABLE / DROP COLUMN without a co-located backup
    - TRUNCATE
    - DELETE FROM without WHERE
    - type narrowing (e.g. TEXT -> VARCHAR(n))
  DEPLOY_BREAKER (breaks running code or locks tables):
    - ADD COLUMN ... NOT NULL without DEFAULT on an existing table
    - RENAME TABLE/COLUMN (old code still queries the old name mid-deploy)
    - CREATE INDEX without CONCURRENTLY (Postgres: locks writes)

Usage:
    python3 check_migrations.py <migrations_dir_or_file> [--json]

Exit codes: 0 clean, 1 findings, 2 usage error.
"""
import json
import os
import re
import sys

CHECKS = [
    {
        "id": "drop_table", "category": "DATA_LOSS", "severity": "critical",
        "pattern": re.compile(r"\bDROP\s+TABLE\s+(?:IF\s+EXISTS\s+)?(\"?[\w.]+\"?)", re.I),
        "title": "DROP TABLE — irreversible",
        "advice": ("Rolling back the deploy will not bring the data back. Before "
                   "running: `CREATE TABLE {t}_backup AS SELECT * FROM {t};` or take "
                   "a snapshot. Prefer a two-step: stop writing to it this release, "
                   "drop it next release."),
    },
    {
        "id": "drop_column", "category": "DATA_LOSS", "severity": "critical",
        "pattern": re.compile(r"\bALTER\s+TABLE\s+(\"?[\w.]+\"?)[\s\S]{0,200}?\bDROP\s+COLUMN\b", re.I),
        "title": "DROP COLUMN — irreversible",
        "advice": ("Column data is gone on rollback. Safer sequence: deploy code "
                   "that stops reading the column → verify → drop in a later "
                   "migration. If you must drop now, back the column up first."),
    },
    {
        "id": "truncate", "category": "DATA_LOSS", "severity": "critical",
        "pattern": re.compile(r"\bTRUNCATE\s+(?:TABLE\s+)?(\"?[\w.]+\"?)", re.I),
        "title": "TRUNCATE — irreversible bulk delete",
        "advice": "Snapshot the table first, or gate this behind an explicit manual step, not an automated deploy migration.",
    },
    {
        "id": "delete_no_where", "category": "DATA_LOSS", "severity": "critical",
        "pattern": re.compile(r"\bDELETE\s+FROM\s+(\"?[\w.]+\"?)\s*(?:;|$)", re.I | re.M),
        "title": "DELETE without WHERE — wipes the table",
        "advice": "If intentional, use TRUNCATE with a snapshot. If not, add the WHERE clause.",
    },
    {
        "id": "not_null_no_default", "category": "DEPLOY_BREAKER", "severity": "high",
        "pattern": re.compile(
            r"\bADD\s+COLUMN\s+(?:IF\s+NOT\s+EXISTS\s+)?\"?\w+\"?\s+[\w()\[\], ]+?\bNOT\s+NULL\b(?![\s\S]{0,80}?\bDEFAULT\b)",
            re.I),
        "title": "ADD COLUMN NOT NULL without DEFAULT",
        "advice": ("Fails instantly if the table has any rows, and even when it "
                   "succeeds, in-flight INSERTs from the old code version break. "
                   "Add a DEFAULT, or add nullable → backfill → set NOT NULL."),
    },
    {
        "id": "rename", "category": "DEPLOY_BREAKER", "severity": "high",
        "pattern": re.compile(r"\b(?:ALTER\s+TABLE\s+\"?[\w.]+\"?\s+)?RENAME\s+(?:TABLE|COLUMN|TO)\b", re.I),
        "title": "RENAME during deploy window",
        "advice": ("Between migration and new code going live, the old code queries "
                   "the old name and 500s. Use expand/contract: add new name, "
                   "dual-write, migrate readers, drop old name later."),
    },
    {
        "id": "index_not_concurrent", "category": "DEPLOY_BREAKER", "severity": "medium",
        "pattern": re.compile(r"\bCREATE\s+(?:UNIQUE\s+)?INDEX\s+(?!CONCURRENTLY)", re.I),
        "title": "CREATE INDEX without CONCURRENTLY",
        "advice": ("On Postgres this takes a lock that blocks writes for the whole "
                   "build — minutes on a big table. Use CREATE INDEX CONCURRENTLY "
                   "(must run outside a transaction)."),
    },
    {
        "id": "type_narrowing", "category": "DATA_LOSS", "severity": "high",
        "pattern": re.compile(
            r"\bALTER\s+COLUMN\s+\"?\w+\"?\s+(?:SET\s+DATA\s+)?TYPE\s+(?:VARCHAR|CHAR)\s*\(\s*\d+\s*\)", re.I),
        "title": "Type narrowed to fixed-length VARCHAR/CHAR",
        "advice": ("Existing values longer than the new limit make the migration "
                   "fail mid-deploy — or silently truncate on some engines. Verify "
                   "max length in production data first: SELECT max(length(col))."),
    },
]

RLS_DISABLE_RE = re.compile(r"\bALTER\s+TABLE\s+(\"?[\w.]+\"?)\s+DISABLE\s+ROW\s+LEVEL\s+SECURITY", re.I)
CREATE_TABLE_RE = re.compile(r"\bCREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:public\.)?(\"?[\w]+\"?)", re.I)
RLS_ENABLE_RE = re.compile(r"\bALTER\s+TABLE\s+(?:ONLY\s+)?(?:public\.)?(\"?[\w]+\"?)\s+ENABLE\s+ROW\s+LEVEL\s+SECURITY", re.I)
SUPABASE_SIGNAL_RE = re.compile(r"(supabase|auth\.uid\(\)|auth\.users|anon\b.*authenticated|grant\s+\w+\s+to\s+anon)", re.I)

BACKUP_HINT = re.compile(r"(_backup|_bak\b|CREATE\s+TABLE\s+\S+\s+AS\s+SELECT|pg_dump)", re.I)


def strip_sql_comments(text):
    text = re.sub(r"--[^\n]*", "", text)
    text = re.sub(r"/\*[\s\S]*?\*/", "", text)
    return text


def analyze_file(path, rel):
    raw = open(path, errors="replace").read()
    text = strip_sql_comments(raw)
    has_backup = bool(BACKUP_HINT.search(text))
    findings = []
    for chk in CHECKS:
        for m in chk["pattern"].finditer(text):
            if chk["category"] == "DATA_LOSS" and has_backup and chk["id"] in ("drop_table", "drop_column"):
                sev = "medium"
                note = " (a backup statement was found in this file — verify it covers this object)"
            else:
                sev, note = chk["severity"], ""
            findings.append({
                "id": chk["id"], "category": chk["category"], "severity": sev,
                "title": chk["title"], "advice": chk["advice"] + note,
                "file": rel, "line": text.count("\n", 0, m.start()) + 1,
                "statement": m.group(0)[:120].strip(),
            })
    return findings


def rls_audit(files, target):
    """Cross-file RLS check, gated on Supabase signals to avoid false positives
    on server-only databases where the DB isn't reachable by clients."""
    created, enabled, disabled = {}, set(), []
    supabase_signal = "supabase" in os.path.abspath(target).lower()
    for path, rel in files:
        text = strip_sql_comments(open(path, errors="replace").read())
        if SUPABASE_SIGNAL_RE.search(text):
            supabase_signal = True
        for m in CREATE_TABLE_RE.finditer(text):
            created.setdefault(m.group(1).strip('"').lower(), rel)
        for m in RLS_ENABLE_RE.finditer(text):
            enabled.add(m.group(1).strip('"').lower())
        for m in RLS_DISABLE_RE.finditer(text):
            disabled.append((m.group(1), rel,
                             text.count("\n", 0, m.start()) + 1))
    findings = []
    for table, rel, line in disabled:
        findings.append({
            "id": "rls_disabled", "category": "SECURITY", "severity": "critical",
            "title": f"ROW LEVEL SECURITY explicitly DISABLED on {table}",
            "advice": ("With RLS off, anyone holding your public/anon API key has "
                       "full read-write access to this table — the root cause of "
                       "the largest vibe-coded data breaches. Re-enable RLS and "
                       "write deny-by-default policies."),
            "file": rel, "line": line, "statement": f"DISABLE ROW LEVEL SECURITY ({table})",
        })
    if supabase_signal:
        missing = {t: f for t, f in created.items() if t not in enabled}
        for table, rel in sorted(missing.items()):
            findings.append({
                "id": "rls_missing", "category": "SECURITY", "severity": "high",
                "title": f"Table '{table}' created without ENABLE ROW LEVEL SECURITY",
                "advice": ("On Supabase/PostgREST the anon key can query any table "
                           "in the public schema; without RLS that means full public "
                           "read-write. Add: ALTER TABLE {t} ENABLE ROW LEVEL SECURITY; "
                           "then explicit policies (start deny-by-default).".replace("{t}", table)),
                "file": rel, "line": 1, "statement": f"CREATE TABLE {table}",
            })
    return findings


def analyze(target):
    findings = []
    if os.path.isfile(target):
        findings = analyze_file(target, os.path.basename(target))
        findings.extend(rls_audit([(target, os.path.basename(target))], target))
        return findings
    files = []
    for dirpath, dirnames, filenames in os.walk(target):
        dirnames[:] = [d for d in dirnames if d not in {"node_modules", ".git"}]
        for fn in sorted(filenames):
            if fn.endswith(".sql"):
                p = os.path.join(dirpath, fn)
                files.append((p, os.path.relpath(p, target)))
    for p, rel in files:
        findings.extend(analyze_file(p, rel))
    findings.extend(rls_audit(files, target))
    return findings


def render(findings):
    if not findings:
        return "Clean: no irreversible or deploy-breaking operations found in migrations."
    order = {"critical": 0, "high": 1, "medium": 2}
    out = [f"{len(findings)} migration risk(s):\n"]
    for h in sorted(findings, key=lambda x: (order.get(x["severity"], 9), x["file"])):
        out.append(f"[{h['severity'].upper()}/{h['category']}] {h['title']}")
        out.append(f"    {h['file']}:{h['line']}  `{h['statement']}`")
        out.append(f"    {h['advice']}\n")
    out.append("Rule of thumb: a migration is deploy-safe only if the PREVIOUS "
               "version of the app still works after it runs.")
    return "\n".join(out)


def main(argv):
    args = [a for a in argv[1:] if a != "--json"]
    if not args or not os.path.exists(args[0]):
        print(__doc__)
        return 2
    findings = analyze(args[0])
    print(json.dumps(findings, indent=2) if "--json" in argv else render(findings))
    return 1 if findings else 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv))
    except BrokenPipeError:  # piped to head/grep — exit quietly
        sys.stderr.close()
        sys.exit(0)
