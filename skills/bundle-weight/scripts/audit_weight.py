#!/usr/bin/env python3
"""bundle-weight: audit package.json for heavyweight and redundant dependencies
before they bloat the bundle and slow cold starts.

Offline. Stdlib only. Two checks against curated tables:
  - HEAVY_DEP: dependency with a well-known lighter or built-in replacement
  - DUPLICATE_PURPOSE: two+ deps doing the same job (two HTTP clients, two
    date libraries, two state managers...)
  - MISPLACED_TYPES: @types/* or build-only tools in dependencies instead of
    devDependencies (slows production installs; some platforms prune dev deps)

Usage:
    python3 audit_weight.py <project_root> [--json]

Exit codes: 0 clean, 1 findings, 2 usage error.
"""
import json
import os
import sys

# name -> (verdict, suggestion). Sizes are deliberately qualitative; exact KB
# changes per release and false precision ages badly.
HEAVY = {
    "moment": ("very heavy, no tree-shaking, in maintenance mode",
               "date-fns (modular) or dayjs (2KB, same API), or native Intl.DateTimeFormat"),
    "moment-timezone": ("ships the entire tz database to the client",
                        "@date-fns/tz or Intl time zone support"),
    "lodash": ("imports the whole library unless you cherry-pick",
               "import per-function (lodash/pick) or use native equivalents — most lodash uses are one-liners now"),
    "axios": ("redundant for most apps since global fetch landed in browsers and Node 18+",
              "native fetch; keep axios only if you need interceptors/progress"),
    "request": ("deprecated since 2020",
                "native fetch or undici"),
    "jquery": ("almost always unnecessary in a framework app",
               "native querySelector/classList/fetch"),
    "uuid": ("fine, but often unnecessary",
             "crypto.randomUUID() — built into browsers and Node 16.7+"),
    "dotenv": ("unnecessary on most platforms",
               "Vercel/Netlify/Node 20+ (--env-file) load env natively; keep only for older local setups"),
    "rxjs": ("very heavy if you only use it for one subject/observable",
             "native EventTarget/AbortController, or keep it if you genuinely use operators"),
    "core-js": ("often pulled in whole for a handful of polyfills",
                "target modern browsers in your build config and drop blanket polyfills"),
    "bluebird": ("obsolete promise library",
                 "native Promises (all bluebird features that matter are native now)"),
    "underscore": ("legacy utility library",
                   "native array/object methods"),
}

PURPOSE_GROUPS = {
    "HTTP client": {"axios", "got", "node-fetch", "superagent", "ky", "undici", "request"},
    "date handling": {"moment", "dayjs", "date-fns", "luxon", "js-joda"},
    "state management": {"redux", "@reduxjs/toolkit", "zustand", "mobx", "jotai", "recoil", "valtio"},
    "utility belt": {"lodash", "underscore", "ramda", "lodash-es"},
    "CSS-in-JS": {"styled-components", "@emotion/react", "@emotion/styled", "stitches", "@stitches/react"},
    "schema validation": {"zod", "yup", "joi", "ajv", "superstruct", "valibot"},
    "test runner": {"jest", "vitest", "mocha", "ava", "jasmine"},
    "bundler": {"webpack", "rollup", "esbuild", "parcel", "vite"},
    "UUID generation": {"uuid", "nanoid", "cuid", "cuid2", "ulid"},
}
# groups where pairing in the same section is usually deliberate, lower severity
TOOLING_GROUPS = {"test runner", "bundler"}

BUILD_ONLY_PREFIXES = ("@types/",)
BUILD_ONLY = {"typescript", "eslint", "prettier", "vitest", "jest", "nodemon",
              "ts-node", "tsx", "webpack", "rollup", "@vitejs/plugin-react",
              "tailwindcss", "postcss", "autoprefixer", "husky", "lint-staged"}


def analyze(root):
    p = os.path.join(root, "package.json")
    if not os.path.isfile(p):
        return {"note": "No package.json found."}
    try:
        pkg = json.load(open(p, errors="replace"))
    except json.JSONDecodeError as e:
        return {"note": f"package.json is invalid JSON: {e}"}

    deps = pkg.get("dependencies", {}) or {}
    dev = pkg.get("devDependencies", {}) or {}
    all_names = set(deps) | set(dev)
    findings = []

    for name in sorted(all_names):
        if name in HEAVY:
            verdict, suggestion = HEAVY[name]
            findings.append({
                "id": "HEAVY_DEP", "severity": "medium", "dep": name,
                "title": f"{name}: {verdict}",
                "advice": f"Consider: {suggestion}",
            })

    for group, members in PURPOSE_GROUPS.items():
        hits_prod = sorted(members & set(deps))
        hits_all = sorted(members & all_names)
        hits = hits_prod if len(hits_prod) > 1 else (hits_all if len(hits_all) > 1 else [])
        if hits:
            sev = "low" if group in TOOLING_GROUPS else "medium"
            findings.append({
                "id": "DUPLICATE_PURPOSE", "severity": sev, "dep": ", ".join(hits),
                "title": f"Multiple {group} libraries: {', '.join(hits)}",
                "advice": ("Each one ships to the bundle (or install) in full. "
                           "Standardize on one and migrate the stragglers."),
            })

    misplaced = sorted(
        d for d in deps
        if d.startswith(BUILD_ONLY_PREFIXES) or d in BUILD_ONLY
    )
    if misplaced:
        findings.append({
            "id": "MISPLACED_TYPES", "severity": "low", "dep": ", ".join(misplaced),
            "title": f"Build-time packages in dependencies: {', '.join(misplaced[:8])}"
                     + ("…" if len(misplaced) > 8 else ""),
            "advice": ("Move to devDependencies. Production installs (npm install "
                       "--omit=dev, serverless bundlers) get smaller and faster, and "
                       "nothing at runtime imports these."),
        })

    return {"findings": findings, "dep_count": len(deps), "dev_count": len(dev)}


def render(result):
    if "note" in result:
        return result["note"]
    f = result["findings"]
    head = f"{result['dep_count']} dependencies / {result['dev_count']} devDependencies."
    if not f:
        return head + "\nClean: no known heavyweight, duplicate-purpose, or misplaced packages."
    order = {"high": 0, "medium": 1, "low": 2}
    out = [head, f"{len(f)} finding(s):\n"]
    for h in sorted(f, key=lambda x: order[x["severity"]]):
        out.append(f"[{h['severity'].upper()}] {h['title']}")
        out.append(f"    {h['advice']}\n")
    return "\n".join(out)


def main(argv):
    args = [a for a in argv[1:] if a != "--json"]
    if not args or not os.path.isdir(args[0]):
        print(__doc__)
        return 2
    result = analyze(args[0])
    print(json.dumps(result, indent=2) if "--json" in argv else render(result))
    return 1 if result.get("findings") else 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv))
    except BrokenPipeError:  # piped to head/grep — exit quietly
        sys.stderr.close()
        sys.exit(0)
