#!/usr/bin/env python3
"""rollback-readiness: score how safely this project can be deployed AND rolled
back, in one report. The capstone check: run it last, before you push.

Offline. Stdlib only. Eight weighted checks:
  1. health endpoint exists (something for the platform/uptime monitor to probe)
  2. .env.example documents required env (fresh environment is reproducible)
  3. lockfile committed (build is reproducible)
  4. migrations are reversible (delegates to migration patterns)
  5. no secrets in committed code (quick pattern pass)
  6. node version pinned (engines/.nvmrc/.node-version)
  7. CI deploy workflow has concurrency control
  8. README has run/deploy instructions (someone else — or future you — can operate it)

Output: PASS/WARN/FAIL per check + overall readiness score out of 100.

Usage:
    python3 readiness.py <project_root> [--json]

Exit codes: 0 score>=80, 1 below, 2 usage error.
"""
import json
import os
import re
import sys

SKIP_DIRS = {"node_modules", ".git", ".next", "dist", "build", ".venv", "venv",
             "__pycache__", "coverage", "out", ".vercel"}

HEALTH_HINTS = re.compile(
    r"(['\"`]/(?:api/)?health(?:z|check)?['\"`]|def\s+health|/_health|healthcheck)", re.I)
IRREVERSIBLE_SQL = re.compile(
    r"\b(DROP\s+TABLE|DROP\s+COLUMN|TRUNCATE|DELETE\s+FROM\s+\S+\s*;)", re.I)
SECRET_QUICK = re.compile(
    r"\b(AKIA[0-9A-Z]{16}|sk_live_[A-Za-z0-9]{20,}|sk-ant-[A-Za-z0-9_-]{32,}|"
    r"gh[pousr]_[A-Za-z0-9]{36,}|-----BEGIN (?:RSA |EC )?PRIVATE KEY)")
DEPLOY_DOC = re.compile(r"(#+\s*(deploy|getting started|setup|run|installation)|npm (run )?(dev|start|build))", re.I)


def walk_files(root, exts=None, max_files=4000):
    n = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for fn in filenames:
            if exts and os.path.splitext(fn)[1] not in exts:
                continue
            n += 1
            if n > max_files:
                return
            yield os.path.join(dirpath, fn)


def grep_any(root, pattern, exts):
    for path in walk_files(root, exts):
        try:
            if pattern.search(open(path, errors="replace").read()):
                return os.path.relpath(path, root)
        except OSError:
            continue
    return None


CHECKS = []


def check(name, weight):
    def deco(fn):
        CHECKS.append((name, weight, fn))
        return fn
    return deco


@check("Health endpoint", 10)
def c_health(root):
    hit = grep_any(root, HEALTH_HINTS, {".js", ".ts", ".jsx", ".tsx", ".py", ".go", ".rb"})
    if hit:
        return "PASS", f"found in {hit}"
    return "WARN", ("no health endpoint found — platforms and uptime monitors have "
                    "nothing to probe; add GET /api/health returning 200")


@check("Env documented (.env.example)", 15)
def c_env(root):
    for name in (".env.example", ".env.template", ".env.sample"):
        if os.path.isfile(os.path.join(root, name)):
            return "PASS", name
    # only matters if the project reads env at all
    reads_env = grep_any(root, re.compile(r"process\.env\.|os\.environ|import\.meta\.env"),
                         {".js", ".ts", ".jsx", ".tsx", ".py", ".mjs"})
    if reads_env:
        return "FAIL", ("code reads env vars but no .env.example exists — a fresh "
                        "deploy is guess-and-check; create one listing every required key")
    return "PASS", "project does not use env vars"


@check("Lockfile committed", 15)
def c_lock(root):
    if not os.path.isfile(os.path.join(root, "package.json")):
        return "PASS", "no package.json (not a Node project)"
    for lf in ("package-lock.json", "pnpm-lock.yaml", "yarn.lock", "bun.lockb", "bun.lock"):
        if os.path.isfile(os.path.join(root, lf)):
            return "PASS", lf
    return "FAIL", "no lockfile — builds are non-reproducible; install once and commit it"


@check("Migrations reversible", 15)
def c_migrations(root):
    sql_files = list(walk_files(root, {".sql"}))
    if not sql_files:
        return "PASS", "no SQL migrations found"
    bad = []
    for p in sql_files:
        try:
            text = re.sub(r"--[^\n]*", "", open(p, errors="replace").read())
        except OSError:
            continue
        if IRREVERSIBLE_SQL.search(text) and not re.search(r"_backup|CREATE TABLE \S+ AS SELECT", text, re.I):
            bad.append(os.path.relpath(p, root))
    if bad:
        return "FAIL", (f"irreversible operations without backup in: {', '.join(bad[:3])}"
                        + ("…" if len(bad) > 3 else "") +
                        " — run the migration-reversibility skill for details")
    return "PASS", f"{len(sql_files)} migration file(s), no unguarded destructive ops"


@check("No committed secrets (quick pass)", 15)
def c_secrets(root):
    exts = {".js", ".ts", ".jsx", ".tsx", ".py", ".json", ".yml", ".yaml", ".toml", ".md"}
    for path in walk_files(root, exts):
        base = os.path.basename(path)
        if base.startswith(".env") and "example" not in base and "sample" not in base:
            continue
        try:
            if SECRET_QUICK.search(open(path, errors="replace").read()):
                return "FAIL", (f"secret-shaped string in {os.path.relpath(path, root)} — "
                                "run the secret-preflight skill, and rotate if real")
        except OSError:
            continue
    return "PASS", "no high-confidence secret patterns in committed files"


@check("Runtime version pinned", 10)
def c_node(root):
    if os.path.isfile(os.path.join(root, ".nvmrc")) or os.path.isfile(os.path.join(root, ".node-version")):
        return "PASS", ".nvmrc/.node-version present"
    pj = os.path.join(root, "package.json")
    if os.path.isfile(pj):
        try:
            pkg = json.load(open(pj, errors="replace"))
            if pkg.get("engines", {}).get("node"):
                return "PASS", f"engines.node = {pkg['engines']['node']}"
        except json.JSONDecodeError:
            pass
        return "WARN", "no engines.node or .nvmrc — build machine picks its own Node version"
    if os.path.isfile(os.path.join(root, ".python-version")) or os.path.isfile(os.path.join(root, "runtime.txt")):
        return "PASS", "python runtime pinned"
    return "WARN", "no runtime version pin found"


@check("Deploy concurrency in CI", 10)
def c_ci(root):
    wf = os.path.join(root, ".github", "workflows")
    if not os.path.isdir(wf):
        return "PASS", "no GitHub Actions workflows (platform-managed deploys handle ordering)"
    deployish, has_conc = False, False
    for fn in os.listdir(wf):
        if not fn.endswith((".yml", ".yaml")):
            continue
        text = open(os.path.join(wf, fn), errors="replace").read()
        if re.search(r"(deploy|vercel|netlify|wrangler|production)", text, re.I):
            deployish = True
            if "concurrency" in text:
                has_conc = True
    if not deployish:
        return "PASS", "no deploy workflows detected"
    if has_conc:
        return "PASS", "deploy workflow has a concurrency group"
    return "WARN", ("deploy workflow without concurrency — parallel pushes can land "
                    "out of order; add a concurrency group (see ci-workflow-doctor)")


@check("Operable README", 10)
def c_readme(root):
    for name in ("README.md", "README", "readme.md"):
        p = os.path.join(root, name)
        if os.path.isfile(p):
            text = open(p, errors="replace").read()
            if len(text) > 200 and DEPLOY_DOC.search(text):
                return "PASS", "README includes run/deploy instructions"
            return "WARN", "README exists but has no run/deploy instructions"
    return "WARN", "no README — the rollback operator at 2am has nothing to go on"


def analyze(root):
    results, score, total = [], 0, 0
    for name, weight, fn in CHECKS:
        status, detail = fn(root)
        earned = weight if status == "PASS" else (weight // 2 if status == "WARN" else 0)
        score += earned
        total += weight
        results.append({"check": name, "status": status, "weight": weight, "detail": detail})
    return {"score": round(100 * score / total), "results": results}


def render(r):
    icon = {"PASS": "PASS", "WARN": "WARN", "FAIL": "FAIL"}
    out = [f"Deploy readiness: {r['score']}/100\n"]
    for x in r["results"]:
        out.append(f"  [{icon[x['status']]}] {x['check']} — {x['detail']}")
    out.append("")
    if r["score"] >= 80:
        out.append("Ready: failures above are worth fixing, but nothing should block the deploy.")
    elif r["score"] >= 60:
        out.append("Risky: fix the FAILs before deploying; the WARNs can follow.")
    else:
        out.append("Not ready: deploying now means debugging in production. Fix FAILs first.")
    return "\n".join(out)


def main(argv):
    args = [a for a in argv[1:] if a != "--json"]
    if not args or not os.path.isdir(args[0]):
        print(__doc__)
        return 2
    r = analyze(args[0])
    print(json.dumps(r, indent=2) if "--json" in argv else render(r))
    return 0 if r["score"] >= 80 else 1


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv))
    except BrokenPipeError:  # piped to head/grep — exit quietly
        sys.stderr.close()
        sys.exit(0)
