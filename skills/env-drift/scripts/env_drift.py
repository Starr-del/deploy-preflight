#!/usr/bin/env python3
"""env-drift: find environment-variable drift between code, .env files, and deploy config.

Offline. Stdlib only. Scans source for env references (JS/TS/Python), parses
.env / .env.example / vercel.json / netlify.toml, then reports:
  - MISSING:   referenced in code, absent from .env.example (will break a fresh deploy)
  - UNDOCUMENTED: in .env but not .env.example (teammates/deploys can't reproduce)
  - UNUSED:    declared but never referenced (dead config, or a typo'd name)
  - CLIENT_LEAK: server-looking secret exposed with a client prefix (NEXT_PUBLIC_/VITE_)

Usage:
    python3 env_drift.py <project_root> [--json]

Exit codes: 0 clean, 1 findings, 2 usage error.
"""
import json
import os
import re
import sys

CODE_EXTS = {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".py", ".svelte", ".vue", ".astro"}
SKIP_DIRS = {"node_modules", ".git", ".next", "dist", "build", ".venv", "venv",
             "__pycache__", ".turbo", "coverage", ".vercel", "out"}
CLIENT_PREFIXES = ("NEXT_PUBLIC_", "VITE_", "REACT_APP_", "PUBLIC_", "EXPO_PUBLIC_", "NUXT_PUBLIC_")
SECRET_HINTS = ("SECRET", "PRIVATE", "SERVICE_ROLE", "PASSWORD", "PASSWD",
                "API_KEY", "APIKEY", "ACCESS_KEY", "AUTH_TOKEN", "DSN", "DATABASE_URL")
# Vars that runtimes inject — never flag as missing/unused.
RUNTIME_PROVIDED = {
    "NODE_ENV", "VERCEL", "VERCEL_ENV", "VERCEL_URL", "VERCEL_REGION",
    "CI", "PORT", "HOME", "PATH", "PWD", "NETLIFY", "CONTEXT", "DEPLOY_URL",
    "GITHUB_ACTIONS", "GITHUB_TOKEN", "RUNNER_OS", "AWS_REGION", "PYTHONPATH",
}

REF_PATTERNS = [
    re.compile(r"process\.env\.([A-Z][A-Z0-9_]{2,})"),
    re.compile(r"process\.env\[['\"]([A-Z][A-Z0-9_]{2,})['\"]\]"),
    re.compile(r"import\.meta\.env\.([A-Z][A-Z0-9_]{2,})"),
    re.compile(r"os\.environ(?:\.get)?[\[(]['\"]([A-Z][A-Z0-9_]{2,})['\"]"),
    re.compile(r"os\.getenv\(\s*['\"]([A-Z][A-Z0-9_]{2,})['\"]"),
    re.compile(r"Deno\.env\.get\(\s*['\"]([A-Z][A-Z0-9_]{2,})['\"]"),
]


HARDCODED_URL_RE = re.compile(
    r"""["'`]https?://(?:localhost|127\.0\.0\.1|0\.0\.0\.0)(?::\d+)?[^"'`\s]*["'`]""")
SERVER_ENV_RE = re.compile(r"process\.env\.([A-Z][A-Z0-9_]{2,})")


def find_client_issues(root):
    """Hardcoded localhost URLs anywhere, and server-only env reads inside
    'use client' components (undefined in the browser -> silent prod breakage)."""
    hardcoded, server_in_client = [], []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for fn in filenames:
            ext = os.path.splitext(fn)[1]
            if ext not in CODE_EXTS:
                continue
            path = os.path.join(dirpath, fn)
            rel = os.path.relpath(path, root)
            try:
                text = open(path, errors="replace").read()
            except OSError:
                continue
            is_test = re.search(r"(\.test\.|\.spec\.|__tests__|/tests?/)", rel)
            for m in HARDCODED_URL_RE.finditer(text):
                if is_test:
                    continue
                line = text.count("\n", 0, m.start()) + 1
                if len(hardcoded) < 20:
                    hardcoded.append(f"{rel}:{line}  {m.group(0)[:60]}")
            head = text[:600]
            if re.search(r"^\s*['\"]use client['\"]", head, re.M) and ext in (".jsx", ".tsx", ".js", ".ts"):
                for m in SERVER_ENV_RE.finditer(text):
                    var = m.group(1)
                    if var.startswith(CLIENT_PREFIXES) or var in RUNTIME_PROVIDED:
                        continue
                    line = text.count("\n", 0, m.start()) + 1
                    if len(server_in_client) < 20:
                        server_in_client.append(f"{rel}:{line}  process.env.{var}")
    return hardcoded, server_in_client


def find_code_refs(root):
    """Map VAR -> sorted list of 'relpath:lineno' where it's read in code."""
    refs = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for fn in filenames:
            if os.path.splitext(fn)[1] not in CODE_EXTS:
                continue
            path = os.path.join(dirpath, fn)
            try:
                with open(path, errors="replace") as f:
                    for lineno, line in enumerate(f, 1):
                        for pat in REF_PATTERNS:
                            for m in pat.finditer(line):
                                var = m.group(1)
                                loc = f"{os.path.relpath(path, root)}:{lineno}"
                                refs.setdefault(var, [])
                                if len(refs[var]) < 5:
                                    refs[var].append(loc)
            except OSError:
                continue
    return refs


def parse_env_file(path):
    """Parse KEY=VALUE lines from a dotenv-style file. Returns set of keys."""
    keys = set()
    if not os.path.isfile(path):
        return None
    with open(path, errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            line = line.removeprefix("export ").strip()
            m = re.match(r"([A-Za-z_][A-Za-z0-9_]*)\s*=", line)
            if m:
                keys.add(m.group(1))
    return keys


def parse_platform_config(root):
    """Pull env keys named in vercel.json / netlify.toml (best-effort)."""
    keys = set()
    vj = os.path.join(root, "vercel.json")
    if os.path.isfile(vj):
        try:
            data = json.load(open(vj, errors="replace"))
            for section in ("env", "build"):
                blob = data.get(section, {})
                if section == "build":
                    blob = blob.get("env", {}) if isinstance(blob, dict) else {}
                if isinstance(blob, dict):
                    keys.update(blob.keys())
        except (json.JSONDecodeError, OSError):
            pass
    nt = os.path.join(root, "netlify.toml")
    if os.path.isfile(nt):
        in_env = False
        for line in open(nt, errors="replace"):
            s = line.strip()
            if s.startswith("["):
                in_env = s.endswith(".environment]") or s == "[context.production.environment]"
            elif in_env:
                m = re.match(r"([A-Za-z_][A-Za-z0-9_]*)\s*=", s)
                if m:
                    keys.add(m.group(1))
    return keys


def analyze(root):
    refs = find_code_refs(root)
    env_local = set()
    for name in (".env", ".env.local", ".env.development", ".env.production"):
        got = parse_env_file(os.path.join(root, name))
        if got:
            env_local |= got
    example = parse_env_file(os.path.join(root, ".env.example"))
    if example is None:
        example = parse_env_file(os.path.join(root, ".env.template"))
    platform = parse_platform_config(root)
    documented = (example or set()) | platform

    code_vars = {v for v in refs if v not in RUNTIME_PROVIDED}
    findings = {
        "missing": sorted(
            v for v in code_vars if v not in documented and v not in env_local
        ),
        "undocumented": sorted(
            v for v in (env_local - (example or set())) if v in code_vars
        ) if example is not None else [],
        "unused": sorted(
            v for v in ((example or set()) | env_local)
            if v not in refs and v not in RUNTIME_PROVIDED
        ),
        "client_leak": sorted(
            v for v in (code_vars | env_local)
            if v.startswith(CLIENT_PREFIXES)
            and any(h in v for h in SECRET_HINTS)
        ),
        "hardcoded_urls": [],
        "server_env_in_client": [],
        "has_example_file": example is not None,
        "refs": {v: refs[v] for v in sorted(refs)},
    }
    hardcoded, server_in_client = find_client_issues(root)
    findings["hardcoded_urls"] = hardcoded
    findings["server_env_in_client"] = server_in_client
    return findings


def render(f):
    lines = []
    if f["missing"]:
        lines.append("MISSING — read in code, not in .env/.env.example/platform config; "
                     "a fresh deploy WILL fail on these:")
        lines += [f"  - {v}  (used at {', '.join(f['refs'].get(v, [])[:2])})" for v in f["missing"]]
    if f["undocumented"]:
        lines.append("\nUNDOCUMENTED — in your local .env but not .env.example; "
                     "deploys and teammates can't reproduce:")
        lines += [f"  - {v}" for v in f["undocumented"]]
    if f["unused"]:
        lines.append("\nUNUSED — declared but never read (dead config or typo'd name):")
        lines += [f"  - {v}" for v in f["unused"]]
    if f["client_leak"]:
        lines.append("\nCLIENT_LEAK (CRITICAL) — secret-looking vars with a client-side "
                     "prefix get bundled into public JS, readable by anyone:")
        lines += [f"  - {v}" for v in f["client_leak"]]
    if f["hardcoded_urls"]:
        lines.append("\nHARDCODED_URL — localhost/127.0.0.1 baked into code; works in dev, "
                     "dead in production:")
        lines += [f"  - {x}" for x in f["hardcoded_urls"]]
        lines.append("  Fix: read the base URL from an env var (and for same-origin "
                     "API calls, use a relative path like /api/...).")
    if f["server_env_in_client"]:
        lines.append("\nSERVER_ENV_IN_CLIENT — non-public env vars read inside 'use client' "
                     "components are undefined in the browser (or worse, get inlined):")
        lines += [f"  - {x}" for x in f["server_env_in_client"]]
        lines.append("  Fix: move the read server-side and pass data down as props, or "
                     "rename to NEXT_PUBLIC_* ONLY if it is genuinely not a secret.")
    if not f["has_example_file"]:
        lines.append("\nNOTE: no .env.example found. Create one — it is the contract "
                     "for what a deploy needs.")
    if not any((f["missing"], f["undocumented"], f["unused"], f["client_leak"],
                f["hardcoded_urls"], f["server_env_in_client"])):
        lines.append("Clean: code, env files, and platform config agree.")
    return "\n".join(lines)


def main(argv):
    args = [a for a in argv[1:] if a != "--json"]
    if not args or not os.path.isdir(args[0]):
        print(__doc__)
        return 2
    f = analyze(args[0])
    print(json.dumps(f, indent=2) if "--json" in argv else render(f))
    dirty = any((f["missing"], f["undocumented"], f["unused"], f["client_leak"],
                 f["hardcoded_urls"], f["server_env_in_client"]))
    return 1 if dirty else 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv))
    except BrokenPipeError:  # piped to head/grep — exit quietly
        sys.stderr.close()
        sys.exit(0)
