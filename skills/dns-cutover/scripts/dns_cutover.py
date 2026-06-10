#!/usr/bin/env python3
"""dns-cutover: generate the exact DNS records for a custom domain, and validate
a pasted zone/dig output against them — before you flip the domain and take
the site down for hours of TTL.

Offline. Stdlib only. Knows current record requirements for Vercel, Netlify,
Cloudflare Pages, and GitHub Pages.

Usage:
    # 1) What records do I need?
    python3 dns_cutover.py plan <domain> <platform>            # platform: vercel|netlify|cloudflare-pages|github-pages
    # 2) Did I set them correctly? (paste `dig +noall +answer domain A`, zone export, etc.)
    python3 dns_cutover.py check <domain> <platform> <records_file> [--json]

Exit codes: 0 ok, 1 problems found, 2 usage error.
"""
import json
import re
import sys

PLATFORMS = {
    "vercel": {
        "apex": {"type": "A", "value": "76.76.21.21"},
        "www": {"type": "CNAME", "value": "cname.vercel-dns.com"},
        "notes": [
            "Vercel may show a project-specific CNAME in the dashboard — the dashboard value wins if it differs.",
            "Delete any old A/AAAA records on the apex; extra A records round-robin traffic to the dead host.",
        ],
    },
    "netlify": {
        "apex": {"type": "A", "value": "75.2.60.5"},
        "www": {"type": "CNAME", "value": "<yoursite>.netlify.app"},
        "notes": [
            "Prefer Netlify DNS (NS delegation) if available — it enables apex CNAME flattening.",
            "The www CNAME target is your specific *.netlify.app subdomain, not a generic host.",
        ],
    },
    "cloudflare-pages": {
        "apex": {"type": "CNAME", "value": "<yourproject>.pages.dev"},
        "www": {"type": "CNAME", "value": "<yourproject>.pages.dev"},
        "notes": [
            "Apex CNAME only works because Cloudflare flattens it — the domain must be on Cloudflare DNS.",
            "Keep the records proxied (orange cloud) for Pages to serve the cert.",
        ],
    },
    "github-pages": {
        "apex": {"type": "A", "value": "185.199.108.153",
                 "extra": ["185.199.109.153", "185.199.110.153", "185.199.111.153"]},
        "www": {"type": "CNAME", "value": "<username>.github.io"},
        "notes": [
            "All four A records are required for the apex.",
            "Also add the custom domain in repo Settings → Pages, which commits a CNAME file.",
        ],
    },
}

UNIVERSAL_CHECKS = [
    "Lower the record TTL to 300s a day BEFORE cutover, so mistakes propagate out in minutes not hours.",
    "An apex (root) domain cannot hold a CNAME on standard DNS — registrars that 'accept' it break MX/email. Use the A record (or ALIAS/ANAME if your provider supports it).",
    "After cutover, verify HTTPS works on BOTH apex and www — cert issuance is the step that silently fails.",
    "Keep the old hosting live until DNS has fully propagated (check from a second network/phone hotspot).",
]

RECORD_LINE = re.compile(
    r"^(?P<name>[\w.@*-]+)\.?\s+(?:\d+\s+)?(?:IN\s+)?(?P<type>A|AAAA|CNAME|TXT|MX|NS)\s+(?:\d+\s+)?(?P<value>\S+)",
    re.I | re.M,
)


def normalize(name, domain):
    n = name.rstrip(".").lower()
    d = domain.lower()
    if n in ("@", d, ""):
        return "@"
    if n == f"www.{d}" or n == "www":
        return "www"
    return n


def parse_records(text, domain):
    """Parse zone-file / dig-output lines into {(name, type): [values]}."""
    recs = {}
    for m in RECORD_LINE.finditer(text):
        name = normalize(m.group("name"), domain)
        rtype = m.group("type").upper()
        value = m.group("value").rstrip(".").lower()
        recs.setdefault((name, rtype), []).append(value)
    return recs


def expected_for(platform):
    p = PLATFORMS[platform]
    exp = {("@", p["apex"]["type"]): [p["apex"]["value"].lower()]}
    for extra in p["apex"].get("extra", []):
        exp[("@", p["apex"]["type"])].append(extra.lower())
    exp[("www", p["www"]["type"])] = [p["www"]["value"].lower()]
    return exp


def plan(domain, platform):
    p = PLATFORMS[platform]
    out = [f"DNS records for {domain} → {platform}:\n"]
    apex_vals = [p["apex"]["value"]] + p["apex"].get("extra", [])
    for v in apex_vals:
        out.append(f"  {domain}.\t{p['apex']['type']}\t{v}")
    out.append(f"  www.{domain}.\t{p['www']['type']}\t{p['www']['value']}")
    out.append("\nPlatform notes:")
    out += [f"  - {n}" for n in p["notes"]]
    out.append("\nCutover checklist:")
    out += [f"  - {n}" for n in UNIVERSAL_CHECKS]
    return "\n".join(out)


def check(domain, platform, text):
    have = parse_records(text, domain)
    exp = expected_for(platform)
    problems, ok = [], []

    for (name, rtype), values in exp.items():
        got = have.get((name, rtype), [])
        placeholder = any("<" in v for v in values)
        if not got:
            problems.append({
                "severity": "critical", "record": f"{name} {rtype}",
                "issue": "missing",
                "detail": f"Expected {rtype} for '{name}' "
                          f"({', '.join(values)}) — not found in your records.",
            })
        elif placeholder:
            ok.append(f"{name} {rtype} present ({got[0]}) — value is project-specific, "
                      f"confirm it matches your dashboard")
        else:
            missing_vals = [v for v in values if v not in got]
            wrong_vals = [g for g in got if g not in values]
            if missing_vals:
                problems.append({
                    "severity": "critical", "record": f"{name} {rtype}",
                    "issue": "wrong_or_incomplete",
                    "detail": f"Have {got}, still need {missing_vals}.",
                })
            elif wrong_vals:
                problems.append({
                    "severity": "high", "record": f"{name} {rtype}",
                    "issue": "stale_extra_values",
                    "detail": f"Correct value present, but stale extras {wrong_vals} "
                              "will round-robin traffic to a dead host. Delete them.",
                })
            else:
                ok.append(f"{name} {rtype} ✓")

    # structural sanity checks
    if ("@", "CNAME") in have and platform not in ("cloudflare-pages",):
        problems.append({
            "severity": "critical", "record": "@ CNAME", "issue": "apex_cname",
            "detail": "CNAME on the apex violates DNS rules and silently breaks "
                      "MX/email at most providers. Use the A record instead.",
        })
    if ("@", "A") in have and ("@", "CNAME") in have:
        problems.append({
            "severity": "high", "record": "@", "issue": "conflicting_records",
            "detail": "Both A and CNAME exist at the apex — resolvers behave "
                      "unpredictably. Keep exactly one.",
        })
    return {"problems": problems, "ok": ok}


def render_check(result):
    out = []
    for line in result["ok"]:
        out.append(f"  OK   {line}")
    for p in sorted(result["problems"], key=lambda x: x["severity"] != "critical"):
        out.append(f"  [{p['severity'].upper()}] {p['record']}: {p['detail']}")
    if not result["problems"]:
        out.append("\nRecords look correct for cutover.")
    else:
        out.append(f"\n{len(result['problems'])} problem(s) to fix BEFORE pointing the domain.")
    return "\n".join(out)


def main(argv):
    as_json = "--json" in argv
    args = [a for a in argv[1:] if a != "--json"]
    if len(args) < 3 or args[0] not in ("plan", "check") or args[2] not in PLATFORMS:
        print(__doc__)
        print("Platforms:", ", ".join(PLATFORMS))
        return 2
    cmd, domain, platform = args[0], args[1].lower(), args[2]
    if cmd == "plan":
        print(plan(domain, platform))
        return 0
    if len(args) < 4:
        print(__doc__)
        return 2
    text = sys.stdin.read() if args[3] == "-" else open(args[3], errors="replace").read()
    result = check(domain, platform, text)
    print(json.dumps(result, indent=2) if as_json else render_check(result))
    return 1 if result["problems"] else 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv))
    except BrokenPipeError:  # piped to head/grep — exit quietly
        sys.stderr.close()
        sys.exit(0)
