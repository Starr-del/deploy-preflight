#!/usr/bin/env python3
"""cors-auditor: find CORS misconfigurations before they break (or expose) production.

Offline. Stdlib only. Scans Express/Next.js/FastAPI/Flask code for:
  - WILDCARD_WITH_CREDENTIALS: origin '*' + credentials — browsers reject it,
    and 'fixing' it by reflecting Origin is an account-takeover vector
  - REFLECTED_ORIGIN: req.headers.origin echoed back unvalidated (same risk)
  - NULL_ORIGIN_ALLOWED: 'null' origin whitelisted (sandboxed iframes can claim it)
  - WILDCARD_PROD: bare '*' origin in API code (works, but exposes the API to
    every site; flag for review)
  - LOCALHOST_IN_LIST: localhost origins in what looks like a production list

Usage:
    python3 audit_cors.py <project_root> [--json]

Exit codes: 0 clean, 1 findings, 2 usage error.
"""
import json
import os
import re
import sys

CODE_EXTS = {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".py"}
SKIP_DIRS = {"node_modules", ".git", ".next", "dist", "build", ".venv", "venv",
             "__pycache__", "coverage", "out", ".vercel", "tests", "test", "__tests__"}

CHECKS = [
    {
        "id": "WILDCARD_WITH_CREDENTIALS",
        "severity": "critical",
        # wildcard origin and credentials enabled within a few hundred chars
        "pattern": re.compile(
            r"(origin\s*[:=]\s*['\"]\*['\"][\s\S]{0,400}?credentials\s*[:=]\s*(?:true|True)"
            r"|credentials\s*[:=]\s*(?:true|True)[\s\S]{0,400}?origin\s*[:=]\s*['\"]\*['\"]"
            r"|allow_origins\s*=\s*\[\s*['\"]\*['\"]\s*\][\s\S]{0,400}?allow_credentials\s*=\s*True"
            r"|allow_credentials\s*=\s*True[\s\S]{0,400}?allow_origins\s*=\s*\[\s*['\"]\*['\"]\s*\])"
        ),
        "title": "Wildcard origin combined with credentials",
        "explain": ("The CORS spec forbids `Access-Control-Allow-Origin: *` with "
                    "credentials, so browsers will block these requests outright — "
                    "and the common 'fix' (reflecting the request Origin) lets any "
                    "website make authenticated calls as your logged-in users."),
        "fix": "Replace '*' with an explicit allowlist of your real origins.",
    },
    {
        "id": "REFLECTED_ORIGIN",
        "severity": "critical",
        "pattern": re.compile(
            r"Access-Control-Allow-Origin['\"]?\s*,\s*req(?:uest)?\.headers(?:\.origin|\.get\(\s*['\"]origin|\[\s*['\"]origin)"
            r"|origin\s*[:=]\s*req(?:uest)?\.headers\.origin(?!\s*&&|\s*\?)"
            r"|origin\s*[:=]\s*request\.headers\.get\(\s*['\"]origin['\"]\s*\)(?!\s*(?:&&|\?|in\b))"
        ),
        "title": "Request Origin reflected without validation",
        "explain": ("Echoing `req.headers.origin` back as the allowed origin is "
                    "equivalent to allowing every site — including with credentials, "
                    "which wildcard at least can't do."),
        "fix": "Check the origin against an allowlist before echoing it.",
    },
    {
        "id": "NULL_ORIGIN_ALLOWED",
        "severity": "high",
        "pattern": re.compile(r"(origin[s]?\s*[:=][^\n]*['\"]null['\"]|allow_origins\s*=[^\n]*['\"]null['\"])", re.I),
        "title": "'null' origin in the allowlist",
        "explain": ("Sandboxed iframes, file:// pages, and some redirects send "
                    "`Origin: null`, so whitelisting it lets attacker-controlled "
                    "sandboxed content call your API."),
        "fix": "Remove 'null' from allowed origins.",
    },
    {
        "id": "WILDCARD_PROD",
        "severity": "medium",
        "pattern": re.compile(
            r"(Access-Control-Allow-Origin['\"]?\s*[,:]\s*['\"]\*['\"]"
            r"|origin\s*[:=]\s*['\"]\*['\"]"
            r"|allow_origins\s*=\s*\[\s*['\"]\*['\"]\s*\])"
        ),
        "title": "Wildcard origin",
        "explain": ("`*` makes every website able to read this API's responses. "
                    "Fine for a truly public read-only API; wrong for anything "
                    "user-specific or write-capable."),
        "fix": "If the API isn't meant to be public, use an explicit origin allowlist.",
    },
    {
        "id": "LOCALHOST_IN_LIST",
        "severity": "low",
        "pattern": re.compile(r"origin[s]?\s*[:=]\s*\[[^\]]*localhost[^\]]*,[^\]]*https?://(?!localhost)[^\]]*\]", re.I),
        "title": "localhost mixed into a production origin list",
        "explain": ("A list containing both localhost and production origins usually "
                    "means dev config shipped to prod. Anyone running code on "
                    "localhost (any app on the user's machine) gets API access."),
        "fix": "Gate dev origins behind an environment check instead of one shared list.",
    },
]

# If a wildcard hit sits inside a block also matched by a more severe rule, dedupe.
SUPERSEDES = {"WILDCARD_WITH_CREDENTIALS": {"WILDCARD_PROD"}}


def line_of(text, idx):
    return text.count("\n", 0, idx) + 1


def analyze(root):
    findings = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for fn in filenames:
            if os.path.splitext(fn)[1] not in CODE_EXTS:
                continue
            path = os.path.join(dirpath, fn)
            rel = os.path.relpath(path, root)
            try:
                text = open(path, errors="replace").read()
            except OSError:
                continue
            if not re.search(r"cors|Access-Control|allow_origin", text, re.I):
                continue
            hit_ids = set()
            file_hits = []
            for chk in CHECKS:
                m = chk["pattern"].search(text)
                if m:
                    hit_ids.add(chk["id"])
                    file_hits.append({
                        "id": chk["id"], "severity": chk["severity"],
                        "title": chk["title"], "explain": chk["explain"],
                        "fix": chk["fix"], "file": rel,
                        "line": line_of(text, m.start()),
                    })
            # dedupe superseded findings within the same file
            drop = set()
            for winner, losers in SUPERSEDES.items():
                if winner in hit_ids:
                    drop |= losers
            findings.extend(h for h in file_hits if h["id"] not in drop)
    return findings


def render(findings):
    if not findings:
        return "Clean: no CORS misconfigurations detected."
    order = {"critical": 0, "high": 1, "medium": 2, "low": 3}
    out = [f"{len(findings)} CORS finding(s):\n"]
    for h in sorted(findings, key=lambda x: order[x["severity"]]):
        out.append(f"[{h['severity'].upper()}] {h['title']} — {h['file']}:{h['line']}")
        out.append(f"    Why it matters: {h['explain']}")
        out.append(f"    Fix: {h['fix']}\n")
    return "\n".join(out)


def main(argv):
    args = [a for a in argv[1:] if a != "--json"]
    if not args or not os.path.isdir(args[0]):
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
