#!/usr/bin/env python3
"""secret-preflight: scan a repo for committed secrets before deploy.

Offline. Stdlib only. Two detection layers:
  1. Curated high-precision patterns for real key formats (AWS, Stripe, GitHub,
     OpenAI, Anthropic, Supabase service-role JWTs, Slack, private key blocks...).
  2. Entropy check on assignments to secret-named variables.

Also verifies .gitignore actually covers .env files.

Usage:
    python3 scan_secrets.py <project_root> [--json]

Exit codes: 0 clean, 1 findings, 2 usage error.
"""
import json
import base64
import math
import os
import re
import sys

SKIP_DIRS = {"node_modules", ".git", ".next", "dist", "build", ".venv", "venv",
             "__pycache__", ".turbo", "coverage", "out", ".vercel"}
SKIP_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".woff", ".woff2",
             ".ttf", ".eot", ".pdf", ".zip", ".gz", ".mp4", ".lock", ".map",
             ".min.js", ".svg"}
# .env files are scanned ONLY for the gitignore check; their contents are
# expected to hold secrets locally. Everything else committed should be clean.
ENV_FILE_RE = re.compile(r"^\.env(\..+)?$")
EXAMPLE_ENV_RE = re.compile(r"^\.env\.(example|template|sample)$")

PATTERNS = [
    ("aws_access_key", re.compile(r"\b(AKIA|ASIA)[0-9A-Z]{16}\b"), "AWS access key ID"),
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b"), "GitHub token"),
    ("stripe_live", re.compile(r"\b(sk|rk)_live_[A-Za-z0-9]{20,}\b"), "Stripe LIVE secret key"),
    ("stripe_test", re.compile(r"\bsk_test_[A-Za-z0-9]{20,}\b"), "Stripe test secret key"),
    ("openai_key", re.compile(r"\bsk-(proj-)?[A-Za-z0-9_-]{32,}\b"), "OpenAI API key"),
    ("anthropic_key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{32,}\b"), "Anthropic API key"),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"), "Slack token"),
    ("google_api", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"), "Google API key"),
    ("private_key_block", re.compile(r"-----BEGIN (RSA |EC |OPENSSH |PGP )?PRIVATE KEY( BLOCK)?-----"), "Private key material"),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"), "Hardcoded JWT"),
    ("postgres_url", re.compile(r"\bpostgres(?:ql)?://[^\s:'\"]+:[^\s@'\"]+@[^\s'\"]+", re.I), "Postgres URL with embedded password"),
    ("supabase_service", re.compile(r"\bsbp_[A-Za-z0-9]{40,}\b"), "Supabase access token"),
]

ASSIGN_RE = re.compile(
    r"(?P<name>[A-Za-z_][A-Za-z0-9_]*(?:SECRET|TOKEN|PASSWORD|PASSWD|API_?KEY|"
    r"PRIVATE_?KEY|ACCESS_?KEY|SERVICE_?ROLE)[A-Za-z0-9_]*)\s*[:=]\s*"
    r"['\"](?P<val>[^'\"]{16,})['\"]",
    re.I,
)
PLACEHOLDER_RE = re.compile(
    r"^(your[-_]?|xxx+|<.*>|\$\{.*\}|\*{3,}|change ?me|placeholder|dummy|example|"
    r"test|fake|sample|todo|replace)", re.I,
)


def jwt_role(token):
    """Best-effort offline decode of a JWT payload; returns its 'role' claim."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        data = json.loads(base64.urlsafe_b64decode(payload))
        return data.get("role", "")
    except Exception:
        return ""


def shannon_entropy(s):
    if not s:
        return 0.0
    freq = {}
    for ch in s:
        freq[ch] = freq.get(ch, 0) + 1
    n = len(s)
    return -sum((c / n) * math.log2(c / n) for c in freq.values())


def mask(val):
    return val[:4] + "…" + val[-4:] if len(val) > 10 else "…"


def is_placeholder(val):
    return bool(PLACEHOLDER_RE.match(val)) or val.lower() in {"none", "null", "undefined"}


def scan_file(path, rel, findings):
    try:
        with open(path, errors="replace") as f:
            for lineno, line in enumerate(f, 1):
                if len(line) > 2000:  # minified blobs — skip line
                    continue
                if "secret-preflight: allow" in line:  # explicit suppression
                    continue
                for pid, pat, label in PATTERNS:
                    m = pat.search(line)
                    if m and not is_placeholder(m.group(0)):
                        ftype, flabel = pid, label
                        if pid == "jwt" and jwt_role(m.group(0)) == "service_role":
                            ftype = "supabase_service_role"
                            flabel = ("Supabase SERVICE_ROLE key — bypasses Row Level "
                                      "Security entirely; if this ships in any client "
                                      "bundle your whole database is public. Rotate it "
                                      "and keep it server-side only")
                        findings.append({
                            "type": ftype, "label": flabel, "file": rel,
                            "line": lineno, "match": mask(m.group(0)),
                            "severity": "critical",
                        })
                m = ASSIGN_RE.search(line)
                if m and not is_placeholder(m.group("val")):
                    val = m.group("val")
                    if shannon_entropy(val) >= 3.5 and not val.startswith(("process.", "os.", "import.")):
                        findings.append({
                            "type": "high_entropy_assignment",
                            "label": f"Secret-named variable '{m.group('name')}' with high-entropy literal",
                            "file": rel, "line": lineno, "match": mask(val),
                            "severity": "high",
                        })
    except OSError:
        pass


def gitignore_covers_env(root):
    """True if .gitignore has a pattern that covers .env files."""
    gi = os.path.join(root, ".gitignore")
    if not os.path.isfile(gi):
        return False
    pats = [l.strip() for l in open(gi, errors="replace") if l.strip() and not l.startswith("#")]
    return any(p in (".env", ".env*", "*.env", ".env.local", ".env*.local") or
               p.rstrip("/") == ".env" for p in pats)


def analyze(root):
    findings = []
    env_files_present = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for fn in filenames:
            rel = os.path.relpath(os.path.join(dirpath, fn), root)
            if ENV_FILE_RE.match(fn) and not EXAMPLE_ENV_RE.match(fn):
                env_files_present.append(rel)
                continue  # local env files are allowed to hold secrets
            if any(fn.endswith(e) for e in SKIP_EXTS):
                continue
            scan_file(os.path.join(dirpath, fn), rel, findings)

    env_ignored = gitignore_covers_env(root)
    if env_files_present and not env_ignored:
        findings.append({
            "type": "env_not_gitignored",
            "label": ".env file(s) exist but .gitignore does not cover them",
            "file": ", ".join(env_files_present[:5]), "line": 0,
            "match": "", "severity": "critical",
        })
    return {"findings": findings, "env_files": env_files_present,
            "env_gitignored": env_ignored}


def render(result):
    f = result["findings"]
    if not f:
        return "Clean: no committed secrets detected, .env handling looks correct."
    out = [f"{len(f)} finding(s):\n"]
    for x in sorted(f, key=lambda y: (y["severity"] != "critical", y["file"])):
        loc = f"{x['file']}:{x['line']}" if x["line"] else x["file"]
        out.append(f"[{x['severity'].upper()}] {x['label']}\n    at {loc}  {x['match']}")
    out.append("\nIf any of these are real keys that were ever committed: rotate them. "
               "Removing the line does not un-leak it from git history.")
    return "\n".join(out)


def main(argv):
    args = [a for a in argv[1:] if a != "--json"]
    if not args or not os.path.isdir(args[0]):
        print(__doc__)
        return 2
    result = analyze(args[0])
    print(json.dumps(result, indent=2) if "--json" in argv else render(result))
    return 1 if result["findings"] else 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv))
    except BrokenPipeError:  # piped to head/grep — exit quietly
        sys.stderr.close()
        sys.exit(0)
