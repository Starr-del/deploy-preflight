#!/usr/bin/env python3
"""Test suite for all 10 preflight scripts.

Builds synthetic fixtures (logs, projects, SQL, workflows, DNS records) and
asserts both detection (dirty fixtures -> findings) and precision (clean
fixtures -> no findings). Run from repo root:

    python3 tests/run_tests.py
"""
import importlib.util
import json
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PASS, FAIL = 0, []


def load(skill, script):
    path = os.path.join(ROOT, "skills", skill, "scripts", script)
    spec = importlib.util.spec_from_file_location(script[:-3] + "_" + skill.replace("-", "_"), path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def t(name, cond, detail=""):
    global PASS
    if cond:
        PASS += 1
        print(f"  ok  {name}")
    else:
        FAIL.append(name)
        print(f"  FAIL {name} {detail}")


def write(base, rel, content):
    p = os.path.join(base, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        f.write(content)
    return p


# ---------------------------------------------------------------- 1. deploy-log-doctor
def test_log_doctor():
    print("\n[1/10] deploy-log-doctor")
    m = load("deploy-log-doctor", "diagnose_log.py")

    cases = {
        "env_var_missing": "Error occurred prerendering page\nError: Missing env variable: NEXT_PUBLIC_SUPABASE_URL\n    at Object.<anonymous>",
        "module_not_found": "Module not found: Error: Can't resolve '@/lib/utils' in '/vercel/path0/src'\nwebpack compiled with 1 error",
        "case_sensitive_import": "Module not found: Can't resolve './Button'\nDid you mean './button'? The casing differs from the file on disk.",
        "node_version_mismatch": "error something@2.0.0: The engine \"node\" is incompatible with this module. Expected version \">=20\". Got \"18.17.0\"",
        "oom": "FATAL ERROR: Reached heap limit Allocation failed - JavaScript heap out of memory\n 1: 0xb0a860 node::Abort()",
        "typescript_error": "Failed to compile.\n./src/app/page.tsx\nType error: Property 'user' does not exist on type 'Session'.",
        "lockfile_mismatch": "npm error `npm ci` can only install packages when your package.json and package-lock.json are in sync.",
        "peer_dep_conflict": "npm ERR! ERESOLVE unable to resolve dependency tree\nnpm ERR! Conflicting peer dependency: react@18.2.0",
        "prisma_generate": "Error: @prisma/client did not initialize yet. Please run \"prisma generate\"",
        "command_not_found": "sh: 1: next: not found\nError: Command \"next build\" exited with 127",
    }
    for expect_id, log in cases.items():
        hits = m.diagnose(log)
        ids = [h["id"] for h in hits]
        t(f"detects {expect_id}", expect_id in ids, f"got {ids}")

    # specific beats generic
    hits = m.diagnose("Type error: bad\n in page.tsx\nError: Command \"npm run build\" exited with 1")
    ids = [h["id"] for h in hits]
    t("generic suppressed when specific matched", "exit_code_generic" not in ids and "typescript_error" in ids, str(ids))

    hits = m.diagnose("Error occurred prerendering page \"/dashboard\". Read more: https://nextjs.org/docs/messages/prerender-error")
    t("detects prerender_error", any(h["id"] == "prerender_error" for h in hits), str([h["id"] for h in hits]))

    # clean/successful log -> no findings
    t("clean log yields nothing", m.diagnose("Build completed successfully.\nDeployed to production.") == [])
    # every rule fix list is non-empty and excerpt bounded
    hits = m.diagnose(cases["oom"])
    t("findings carry fixes + excerpts", all(h["fix"] and len(h["excerpt"]) <= 300 for h in hits))


# ---------------------------------------------------------------- 2. env-drift
def test_env_drift():
    print("\n[2/10] env-drift")
    m = load("env-drift", "env_drift.py")
    d = tempfile.mkdtemp()
    try:
        write(d, "src/db.ts", "const url = process.env.DATABASE_URL;\nconst missing = process.env.STRIPE_KEY;\n")
        write(d, "src/client.tsx", "fetch(import.meta.env.VITE_API_URL)\nconst leak = process.env.NEXT_PUBLIC_API_SECRET;\n")
        write(d, "app.py", "import os\ntoken = os.environ['SLACK_TOKEN']\nother = os.getenv('SENTRY_DSN')\n")
        write(d, ".env", "DATABASE_URL=postgres://x\nSLACK_TOKEN=xoxb-1\nNEXT_PUBLIC_API_SECRET=abc\nLOCAL_ONLY_VAR=1\n")
        write(d, ".env.example", "DATABASE_URL=\nVITE_API_URL=\nGHOST_VAR=\nSENTRY_DSN=\n")
        f = m.analyze(d)
        t("missing: STRIPE_KEY (in code, nowhere else)", "STRIPE_KEY" in f["missing"], str(f["missing"]))
        t("missing excludes documented vars", "DATABASE_URL" not in f["missing"] and "SENTRY_DSN" not in f["missing"])
        t("undocumented: SLACK_TOKEN (in .env+code, not example)", "SLACK_TOKEN" in f["undocumented"], str(f["undocumented"]))
        t("unused: GHOST_VAR", "GHOST_VAR" in f["unused"], str(f["unused"]))
        t("client leak: NEXT_PUBLIC_API_SECRET", "NEXT_PUBLIC_API_SECRET" in f["client_leak"], str(f["client_leak"]))
        t("python refs found", "SLACK_TOKEN" in f["refs"] and "SENTRY_DSN" in f["refs"])
        t("refs carry file:line", any(":" in loc for loc in f["refs"]["STRIPE_KEY"]))
        t("NODE_ENV not flagged", "NODE_ENV" not in f["missing"] + f["unused"])
        write(d, "src/fetcher.ts", 'const r = await fetch("http://localhost:3000/api/items");\n')
        write(d, "src/Profile.tsx", '"use client";\nexport default function P(){ const k = process.env.STRIPE_SECRET; const ok = process.env.NEXT_PUBLIC_APP_URL; return null; }\n')
        write(d, "src/api.test.ts", 'fetch("http://localhost:3000/x");\n')
        f = m.analyze(d)
        t("hardcoded localhost URL flagged", any("fetcher.ts" in x for x in f["hardcoded_urls"]), str(f["hardcoded_urls"]))
        t("test files exempt from URL check", not any("api.test" in x for x in f["hardcoded_urls"]))
        t("server env in 'use client' flagged", any("STRIPE_SECRET" in x for x in f["server_env_in_client"]), str(f["server_env_in_client"]))
        t("NEXT_PUBLIC_ in client component allowed", not any("NEXT_PUBLIC_APP_URL" in x for x in f["server_env_in_client"]))
    finally:
        shutil.rmtree(d)

    # clean project
    d = tempfile.mkdtemp()
    try:
        write(d, "src/a.ts", "const x = process.env.API_URL;\n")
        write(d, ".env.example", "API_URL=\n")
        write(d, ".env", "API_URL=http://x\n")
        f = m.analyze(d)
        t("clean project: no findings",
          not (f["missing"] or f["undocumented"] or f["unused"] or f["client_leak"]),
          json.dumps({k: f[k] for k in ("missing", "undocumented", "unused", "client_leak")}))
    finally:
        shutil.rmtree(d)


# ---------------------------------------------------------------- 3. secret-preflight
def test_secrets():
    print("\n[3/10] secret-preflight")
    m = load("secret-preflight", "scan_secrets.py")
    d = tempfile.mkdtemp()
    try:
        write(d, "config.js",
              'const aws = "AKIAIOSFODNN7EXAMPLE";\n'
              f'const stripe = "sk_{"live"}_FAKEFAKEFAKEFAKEFAKEFAKE0000";\n'
              'const MY_API_KEY = "f8Pz2qLmW9xRv4tYb7Nc3KjH6sDgQaUe";\n')
        write(d, "notes.md", "-----BEGIN RSA PRIVATE KEY-----\nMIIEow...\n")
        write(d, "safe.js", 'const key = process.env.API_KEY;\nconst ph = "your-api-key-here";\nconst API_KEY_NAME = "X-Api-Key-Header-Name1234";\n')
        write(d, ".env", f"REAL_SECRET=sk_{'test'}_FAKEsecretinsideenvfile00000\n")  # allowed location
        types = lambda r: {x["type"] for x in r["findings"]}
        r = m.analyze(d)
        t("AWS key detected", "aws_access_key" in types(r))
        t("Stripe live key detected", "stripe_live" in types(r))
        t("private key block detected", "private_key_block" in types(r))
        t("entropy assignment detected", "high_entropy_assignment" in types(r))
        t(".env contents not scanned as findings",
          not any(x["file"] == ".env" and x["type"] != "env_not_gitignored"
                  for x in r["findings"]))
        t(".env without gitignore flagged", "env_not_gitignored" in types(r))
        t("values are masked", all("…" in x["match"] for x in r["findings"] if x["match"]))
        low_entropy_names = [x for x in r["findings"]
                             if x["type"] == "high_entropy_assignment" and "X-Api" in x["match"]]
        t("low-entropy/header-name string not flagged", not low_entropy_names)

        write(d, ".gitignore", "node_modules\n.env*\n")
        r2 = m.analyze(d)
        t("gitignore coverage clears env finding", "env_not_gitignored" not in types(r2))
    finally:
        shutil.rmtree(d)

    d = tempfile.mkdtemp()
    try:
        write(d, "app.ts", "export const url = process.env.DB_URL;\nconst sample = 'not-a-real-key-just-placeholder-text';\n")
        write(d, ".env.example", "DB_URL=your-database-url\n")
        write(d, ".gitignore", ".env\n")
        r = m.analyze(d)
        t("clean repo: zero findings", r["findings"] == [], json.dumps(r["findings"]))
    finally:
        shutil.rmtree(d)

    # supabase service_role JWT (header.payload.sig with role claim)
    import base64 as _b64
    hdr = _b64.urlsafe_b64encode(b'{"alg":"HS256","typ":"JWT"}').rstrip(b"=").decode()
    pay = _b64.urlsafe_b64encode(b'{"iss":"supabase","role":"service_role"}').rstrip(b"=").decode()
    anon = _b64.urlsafe_b64encode(b'{"iss":"supabase","role":"anon"}').rstrip(b"=").decode()
    d = tempfile.mkdtemp()
    try:
        write(d, "lib/db.ts", f'const KEY = "{hdr}.{pay}.fakesignature12345";\n')
        write(d, "lib/pub.ts", f'const ANON = "{hdr}.{anon}.fakesignature12345";\n')
        r = m.analyze(d)
        t("service_role JWT escalated to specific finding",
          any(x["type"] == "supabase_service_role" for x in r["findings"]),
          json.dumps([x["type"] for x in r["findings"]]))
        t("anon JWT stays generic jwt finding",
          any(x["type"] == "jwt" for x in r["findings"]))
    finally:
        shutil.rmtree(d)


# ---------------------------------------------------------------- 4. cors-auditor
def test_cors():
    print("\n[4/10] cors-auditor")
    m = load("cors-auditor", "audit_cors.py")
    d = tempfile.mkdtemp()
    try:
        write(d, "server/bad1.js",
              "app.use(cors({\n  origin: '*',\n  credentials: true\n}));\n")
        write(d, "server/bad2.js",
              "res.setHeader('Access-Control-Allow-Origin', req.headers.origin);\n"
              "res.setHeader('Access-Control-Allow-Credentials', 'true');\n")
        write(d, "server/bad3.py",
              "app.add_middleware(CORSMiddleware,\n    allow_origins=['*'],\n    allow_credentials=True)\n")
        write(d, "server/bad4.js",
              "const corsOptions = { origin: ['https://app.example.com', 'null'] };\n")
        write(d, "server/mixed.js",
              "const opts = { origins: ['http://localhost:3000', 'https://app.example.com'] };\n// cors list\n")
        ids = lambda fs: {f["id"] for f in fs}
        fs = m.analyze(d)
        got = ids(fs)
        t("wildcard+credentials (JS)", "WILDCARD_WITH_CREDENTIALS" in got, str(got))
        t("wildcard+credentials (FastAPI)", sum(1 for f in fs if f["id"] == "WILDCARD_WITH_CREDENTIALS") >= 2)
        t("reflected origin", "REFLECTED_ORIGIN" in got)
        t("null origin", "NULL_ORIGIN_ALLOWED" in got)
        t("localhost in prod list", "LOCALHOST_IN_LIST" in got)
        bad1 = [f for f in fs if f["file"].endswith("bad1.js")]
        t("wildcard superseded by critical in same file",
          not any(f["id"] == "WILDCARD_PROD" for f in bad1), str(bad1))
        t("findings carry line numbers", all(f["line"] >= 1 for f in fs))
    finally:
        shutil.rmtree(d)

    d = tempfile.mkdtemp()
    try:
        write(d, "server/good.js",
              "const ALLOWED = ['https://app.example.com'];\n"
              "app.use(cors({ origin: ALLOWED, credentials: true }));\n")
        write(d, "src/unrelated.ts", "export const x = 1;\n")
        t("clean config: no findings", m.analyze(d) == [], str(m.analyze(d)))
    finally:
        shutil.rmtree(d)


# ---------------------------------------------------------------- 5. migration-reversibility
def test_migrations():
    print("\n[5/10] migration-reversibility")
    m = load("migration-reversibility", "check_migrations.py")
    d = tempfile.mkdtemp()
    try:
        write(d, "001_drop.sql", "DROP TABLE user_sessions;\n")
        write(d, "002_col.sql", "ALTER TABLE users DROP COLUMN legacy_flag;\n")
        write(d, "003_notnull.sql", "ALTER TABLE orders ADD COLUMN region TEXT NOT NULL;\n")
        write(d, "004_notnull_ok.sql", "ALTER TABLE orders ADD COLUMN region TEXT NOT NULL DEFAULT 'us';\n")
        write(d, "005_rename.sql", "ALTER TABLE users RENAME COLUMN name TO full_name;\n")
        write(d, "006_index.sql", "CREATE INDEX idx_orders_user ON orders(user_id);\n")
        write(d, "007_index_ok.sql", "CREATE INDEX CONCURRENTLY idx_o2 ON orders(region);\n")
        write(d, "008_narrow.sql", "ALTER TABLE posts ALTER COLUMN title TYPE VARCHAR(50);\n")
        write(d, "009_backup.sql", "CREATE TABLE old_logs_backup AS SELECT * FROM old_logs;\nDROP TABLE old_logs;\n")
        write(d, "010_comment.sql", "-- DROP TABLE commented_out;\nSELECT 1;\n")
        write(d, "011_trunc.sql", "TRUNCATE TABLE audit_log;\n")
        fs = m.analyze(d)
        by_file = lambda name: [f for f in fs if f["file"] == name]
        t("drop table flagged critical", any(f["id"] == "drop_table" and f["severity"] == "critical" for f in by_file("001_drop.sql")))
        t("drop column flagged", any(f["id"] == "drop_column" for f in by_file("002_col.sql")))
        t("NOT NULL w/o default flagged", any(f["id"] == "not_null_no_default" for f in by_file("003_notnull.sql")))
        t("NOT NULL with DEFAULT passes", not by_file("004_notnull_ok.sql"), str(by_file("004_notnull_ok.sql")))
        t("rename flagged", any(f["id"] == "rename" for f in by_file("005_rename.sql")))
        t("non-concurrent index flagged", any(f["id"] == "index_not_concurrent" for f in by_file("006_index.sql")))
        t("CONCURRENTLY passes", not by_file("007_index_ok.sql"))
        t("type narrowing flagged", any(f["id"] == "type_narrowing" for f in by_file("008_narrow.sql")))
        t("backup downgrades drop severity", any(f["id"] == "drop_table" and f["severity"] == "medium" for f in by_file("009_backup.sql")))
        t("commented-out SQL ignored", not by_file("010_comment.sql"))
        t("truncate flagged", any(f["id"] == "truncate" for f in by_file("011_trunc.sql")))
        write(d, "012_rls_off.sql", "ALTER TABLE profiles DISABLE ROW LEVEL SECURITY;\n")
        fs = m.analyze(d)
        t("explicit RLS disable flagged critical",
          any(f["id"] == "rls_disabled" and f["severity"] == "critical" for f in fs))
    finally:
        shutil.rmtree(d)

    d = tempfile.mkdtemp()
    try:
        write(d, "001_safe.sql",
              "CREATE TABLE widgets (id SERIAL PRIMARY KEY, name TEXT);\n"
              "ALTER TABLE widgets ADD COLUMN color TEXT;\n"
              "CREATE INDEX CONCURRENTLY idx_w ON widgets(name);\n")
        t("safe migration: no findings", m.analyze(d) == [], str(m.analyze(d)))
    finally:
        shutil.rmtree(d)

    # supabase project: tables created without RLS must be flagged; non-supabase silent
    d = tempfile.mkdtemp()
    try:
        write(d, "supabase/migrations/001.sql",
              "CREATE TABLE profiles (id UUID, user_id UUID);\n"
              "CREATE TABLE posts (id UUID);\n"
              "ALTER TABLE posts ENABLE ROW LEVEL SECURITY;\n"
              "CREATE POLICY p ON posts USING (auth.uid() = id);\n")
        fs = m.analyze(d)
        t("supabase table without RLS flagged",
          any(f["id"] == "rls_missing" and "profiles" in f["title"] for f in fs), str([f.get("id") for f in fs]))
        t("RLS-enabled table not flagged",
          not any(f["id"] == "rls_missing" and "posts" in f["title"] for f in fs))
    finally:
        shutil.rmtree(d)
    d = tempfile.mkdtemp()
    try:
        write(d, "migrations/001.sql", "CREATE TABLE internal_jobs (id INT);\n")
        fs = m.analyze(d)
        t("non-supabase project: no RLS noise",
          not any(f["id"] == "rls_missing" for f in fs), str(fs))
    finally:
        shutil.rmtree(d)


# ---------------------------------------------------------------- 6. ci-workflow-doctor
def test_ci():
    print("\n[6/10] ci-workflow-doctor")
    m = load("ci-workflow-doctor", "lint_workflows.py")
    d = tempfile.mkdtemp()
    try:
        write(d, ".github/workflows/deploy.yml", """name: Deploy
on:
  push:
    branches: [main]
jobs:
  deploy-prod:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: somevendor/deploy-action@v2
      - name: Ship it
        run: |
          curl -H "Authorization: Bearer ${{ secrets.DEPLOY_TOKEN }}" https://api.example.com/deploy
""")
        write(d, ".github/workflows/dangerous.yml", """name: PR
on:
  pull_request_target:
jobs:
  build:
    runs-on: ubuntu-24.04
    timeout-minutes: 10
    steps:
      - uses: actions/checkout@v4
        with:
          ref: ${{ github.event.pull_request.head.sha }}
      - run: npm test
""")
        fs = m.analyze(d)
        got = {f["id"] for f in fs}
        t("mutable third-party action ref", "MUTABLE_ACTION_REF" in got, str(got))
        t("official actions/* not flagged",
          not any(f["id"] == "MUTABLE_ACTION_REF" and "actions/checkout" in f["title"] for f in fs))
        t("missing concurrency on deploy job", "MISSING_CONCURRENCY" in got)
        t("secret in run script", "SECRET_IN_RUN" in got)
        t("pull_request_target + head checkout (critical)",
          any(f["id"] == "PR_TARGET_WITH_CHECKOUT" and f["severity"] == "critical" for f in fs))
        t("missing timeout flagged", any(f["id"] == "NO_TIMEOUT" and f["file"] == "deploy.yml" for f in fs))
        t("unpinned runner on deploy job", "UNPINNED_RUNNER" in got)
    finally:
        shutil.rmtree(d)

    d = tempfile.mkdtemp()
    try:
        write(d, ".github/workflows/deploy.yml", """name: Deploy
on:
  push:
    branches: [main]
concurrency:
  group: deploy-${{ github.ref }}
  cancel-in-progress: true
jobs:
  deploy:
    runs-on: ubuntu-24.04
    timeout-minutes: 15
    steps:
      - uses: actions/checkout@v4
      - uses: somevendor/deploy-action@e2c83f96b1a2c7a31a2b62cbb02e69c674787a9d
      - name: Ship
        env:
          DEPLOY_TOKEN: ${{ secrets.DEPLOY_TOKEN }}
        run: ./deploy.sh
""")
        fs = m.analyze(d)
        t("hardened workflow: no findings", fs == [], str(fs))
    finally:
        shutil.rmtree(d)
    t("missing workflows dir returns None", m.analyze(tempfile.mkdtemp()) is None)


# ---------------------------------------------------------------- 7. dns-cutover
def test_dns():
    print("\n[7/10] dns-cutover")
    m = load("dns-cutover", "dns_cutover.py")
    p = m.plan("example.com", "vercel")
    t("plan lists vercel apex A", "76.76.21.21" in p and "A" in p)
    t("plan lists www CNAME", "cname.vercel-dns.com" in p)
    p = m.plan("example.com", "github-pages")
    t("plan lists all 4 GH Pages A records", p.count("185.199.") == 4)

    good = ("example.com.\t300\tIN\tA\t76.76.21.21\n"
            "www.example.com.\t300\tIN\tCNAME\tcname.vercel-dns.com.\n")
    r = m.check("example.com", "vercel", good)
    t("correct records: no problems", r["problems"] == [], json.dumps(r["problems"]))
    t("correct records: both OK lines", len(r["ok"]) == 2)

    stale = good + "example.com.\t300\tIN\tA\t192.0.2.55\n"
    r = m.check("example.com", "vercel", stale)
    t("stale extra A flagged", any(p["issue"] == "stale_extra_values" for p in r["problems"]), json.dumps(r["problems"]))

    missing_www = "example.com. 300 IN A 76.76.21.21\n"
    r = m.check("example.com", "vercel", missing_www)
    t("missing www flagged", any(p["issue"] == "missing" and "www" in p["record"] for p in r["problems"]))

    apex_cname = ("example.com. 300 IN CNAME something.vercel-dns.com.\n"
                  "www.example.com. 300 IN CNAME cname.vercel-dns.com.\n")
    r = m.check("example.com", "vercel", apex_cname)
    t("apex CNAME flagged", any(p["issue"] == "apex_cname" for p in r["problems"]))

    dig_style = ("example.com.            300     IN      A       76.76.21.21\n"
                 "www                     300     IN      CNAME   cname.vercel-dns.com.\n")
    r = m.check("example.com", "vercel", dig_style)
    t("parses dig output + bare www label", r["problems"] == [], json.dumps(r["problems"]))


# ---------------------------------------------------------------- 8. lockfile-doctor
def test_lockfile():
    print("\n[8/10] lockfile-doctor")
    m = load("lockfile-doctor", "lockfile_doctor.py")
    d = tempfile.mkdtemp()
    try:
        write(d, "package.json", json.dumps({
            "name": "x", "packageManager": "pnpm@9.0.0",
            "dependencies": {
                "left-pad": "*",
                "my-fork": "github:guy/fork#main",
                "local-lib": "file:../lib",
                "react": "^18.2.0",
            },
        }))
        write(d, "package-lock.json", "{}")
        write(d, "yarn.lock", "")
        r = m.analyze(d)
        got = {f["id"] for f in r["findings"]}
        for fid in ("MULTIPLE_LOCKFILES", "PM_FIELD_MISMATCH", "NO_ENGINES",
                    "WILDCARD_DEP", "GIT_DEP", "FILE_DEP"):
            t(f"detects {fid}", fid in got, str(got))
    finally:
        shutil.rmtree(d)

    d = tempfile.mkdtemp()
    try:
        write(d, "package.json", json.dumps({
            "name": "x", "packageManager": "npm@10.0.0",
            "engines": {"node": ">=20 <21"},
            "dependencies": {"react": "^18.2.0"},
        }))
        write(d, "package-lock.json", "{}")
        r = m.analyze(d)
        t("clean node project: no findings", r["findings"] == [], json.dumps(r["findings"]))
    finally:
        shutil.rmtree(d)

    d = tempfile.mkdtemp()
    try:
        write(d, "package.json", json.dumps({"name": "x", "dependencies": {"react": "^18.0.0"}}))
        r = m.analyze(d)
        t("no lockfile flagged", any(f["id"] == "NO_LOCKFILE" for f in r["findings"]))
    finally:
        shutil.rmtree(d)
    t("non-node dir handled", "note" in m.analyze(tempfile.mkdtemp()))

    d = tempfile.mkdtemp()
    try:
        write(d, "package.json", json.dumps({"name": "x", "dependencies": {"react": "^18.0.0"}}))
        write(d, "pnpm-lock.yaml", "")
        write(d, ".nvmrc", "20\n")
        r = m.analyze(d)
        t(".nvmrc satisfies runtime pin (no NO_ENGINES)",
          not any(f["id"] == "NO_ENGINES" for f in r["findings"]), json.dumps(r["findings"]))
    finally:
        shutil.rmtree(d)


# ---------------------------------------------------------------- 9. bundle-weight
def test_weight():
    print("\n[9/10] bundle-weight")
    m = load("bundle-weight", "audit_weight.py")
    d = tempfile.mkdtemp()
    try:
        write(d, "package.json", json.dumps({
            "dependencies": {
                "moment": "^2.29.0", "dayjs": "^1.11.0",
                "axios": "^1.6.0", "got": "^13.0.0",
                "typescript": "^5.4.0", "@types/node": "^20.0.0",
                "react": "^18.2.0",
            },
            "devDependencies": {"vitest": "^1.0.0"},
        }))
        r = m.analyze(d)
        ids = [f["id"] for f in r["findings"]]
        t("heavy dep (moment) flagged", any(f["id"] == "HEAVY_DEP" and f["dep"] == "moment" for f in r["findings"]))
        t("duplicate date libs flagged", any(f["id"] == "DUPLICATE_PURPOSE" and "date" in f["title"] for f in r["findings"]))
        t("duplicate http clients flagged", any(f["id"] == "DUPLICATE_PURPOSE" and "HTTP" in f["title"] for f in r["findings"]))
        t("misplaced build deps flagged", "MISPLACED_TYPES" in ids)
        t("react not flagged", not any(f.get("dep") == "react" for f in r["findings"]))
    finally:
        shutil.rmtree(d)

    d = tempfile.mkdtemp()
    try:
        write(d, "package.json", json.dumps({
            "dependencies": {"react": "^18.2.0", "next": "^14.0.0", "zod": "^3.22.0"},
            "devDependencies": {"typescript": "^5.4.0", "vitest": "^1.0.0"},
        }))
        r = m.analyze(d)
        t("lean project: no findings", r["findings"] == [], json.dumps(r["findings"]))
    finally:
        shutil.rmtree(d)


# ---------------------------------------------------------------- 10. rollback-readiness
def test_readiness():
    print("\n[10/10] rollback-readiness")
    m = load("rollback-readiness", "readiness.py")

    d = tempfile.mkdtemp()  # well-prepared project
    try:
        write(d, "package.json", json.dumps({"name": "x", "engines": {"node": "20.x"},
                                             "dependencies": {"react": "^18.0.0"}}))
        write(d, "package-lock.json", "{}")
        write(d, ".env.example", "API_URL=\n")
        write(d, "src/api/health.ts", "export default () => Response.json({ok:true}); // '/api/health'\n")
        write(d, "src/index.ts", "const u = process.env.API_URL;\n")
        write(d, "migrations/001.sql", "CREATE TABLE t (id INT);\n")
        write(d, "README.md", "# App\n\n## Getting started\n\nnpm run dev\n\n## Deploy\n\npush to main\n" + "x" * 200)
        r = m.analyze(d)
        t("prepared project scores >= 80", r["score"] >= 80, f"score={r['score']} {json.dumps(r['results'])}")
        t("all 8 checks ran", len(r["results"]) == 8)
        t("no FAILs on prepared project", all(x["status"] != "FAIL" for x in r["results"]),
          json.dumps([x for x in r["results"] if x["status"] == "FAIL"]))
    finally:
        shutil.rmtree(d)

    d = tempfile.mkdtemp()  # mess
    try:
        write(d, "package.json", json.dumps({"name": "x", "dependencies": {"react": "*"}}))
        write(d, "src/index.ts", "const k = process.env.SECRET_KEY;\n")
        write(d, "src/cfg.ts", 'const aws = "AKIAIOSFODNN7EXAMPLE";\n')
        write(d, "migrations/001.sql", "DROP TABLE users;\n")
        r = m.analyze(d)
        statuses = {x["check"]: x["status"] for x in r["results"]}
        t("messy project scores < 60", r["score"] < 60, f"score={r['score']}")
        t("env documentation FAIL", statuses["Env documented (.env.example)"] == "FAIL")
        t("lockfile FAIL", statuses["Lockfile committed"] == "FAIL")
        t("migrations FAIL", statuses["Migrations reversible"] == "FAIL")
        t("secrets FAIL", statuses["No committed secrets (quick pass)"] == "FAIL")
    finally:
        shutil.rmtree(d)


if __name__ == "__main__":
    for fn in (test_log_doctor, test_env_drift, test_secrets, test_cors,
               test_migrations, test_ci, test_dns, test_lockfile,
               test_weight, test_readiness):
        fn()
    print(f"\n{'=' * 50}\n{PASS} passed, {len(FAIL)} failed")
    if FAIL:
        print("Failed:", *FAIL, sep="\n  - ")
        sys.exit(1)
    print("ALL TESTS PASSED")
