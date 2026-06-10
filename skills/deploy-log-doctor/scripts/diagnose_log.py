#!/usr/bin/env python3
"""deploy-log-doctor: classify a failed build/deploy log and emit diagnosis + fix.

Offline. Stdlib only. Reads a log file (or stdin) from Vercel, Netlify,
Cloudflare Pages, or GitHub Actions and matches against a curated rule table.

Usage:
    python3 diagnose_log.py <logfile> [--json]
    cat build.log | python3 diagnose_log.py - [--json]

Exit codes: 0 = diagnosed, 2 = no match (log may not contain a failure).
"""
import json
import re
import sys

# Each rule: id, pattern (compiled, multiline), title, cause, fix (list of steps).
# Order matters: more specific rules first.
RULES = [
    {
        "id": "case_sensitive_import",
        "pattern": re.compile(
            r"Module not found.*?\n?.*?(?:Did you mean|casing|case)", re.I
        ),
        "title": "Case-sensitive import mismatch",
        "cause": (
            "An import's casing doesn't match the filename. macOS/Windows "
            "filesystems are case-insensitive, Linux build machines are not — "
            "so it works locally and dies in CI."
        ),
        "fix": [
            "Find the import named in the error and match its casing to the file on disk exactly.",
            "Run `git mv File.js file.js.tmp && git mv file.js.tmp file.js` to force git to record a case-only rename.",
            "Set `git config core.ignorecase false` locally to catch these earlier.",
        ],
    },
    {
        "id": "module_not_found",
        "pattern": re.compile(
            r"(Module not found: (?:Error: )?Can't resolve|Cannot find module|"
            r"ModuleNotFoundError: No module named|ERR_MODULE_NOT_FOUND)",
            re.I,
        ),
        "title": "Missing module / unresolved import",
        "cause": (
            "A dependency used in code isn't installed in the build environment. "
            "Common causes: package in devDependencies but needed at build time, "
            "package installed locally but never added to package.json, or a "
            "stale lockfile."
        ),
        "fix": [
            "Identify the module named in the error.",
            "If it's in devDependencies and the build needs it, move it to dependencies.",
            "If it's missing entirely: install it and commit both package.json and the lockfile.",
            "If it resolves locally: delete node_modules + lockfile locally, reinstall, and confirm the lockfile diff is committed.",
        ],
    },
    {
        "id": "env_var_missing",
        "pattern": re.compile(
            r"(is not defined.*process\.env|Missing (?:required )?env(?:ironment)? variable|"
            r"Environment variable (?:not found|.*is (?:missing|undefined))|"
            r"supabaseUrl is required|Invalid supabaseUrl|"
            r"NEXT_PUBLIC_\w+ is (?:missing|undefined)|KeyError: '?\w*(?:KEY|TOKEN|SECRET|URL|URI|DSN)\w*'?)",
            re.I,
        ),
        "title": "Missing environment variable at build/run time",
        "cause": (
            "The code reads an env var that exists locally (.env) but was never "
            "added to the deploy platform's environment settings — the single "
            "most common first-deploy failure."
        ),
        "fix": [
            "Identify the variable named in the error.",
            "Add it in the platform dashboard (Vercel: Settings → Environment Variables; Netlify: Site settings → Environment).",
            "Make sure it's enabled for the right environment (Production vs Preview).",
            "Redeploy — env changes do not apply to already-built deployments.",
            "Run the env-drift skill to catch the rest before the next failure.",
        ],
    },
    {
        "id": "node_version_mismatch",
        "pattern": re.compile(
            r"(The engine \"node\" is incompatible|Unsupported engine|"
            r"requires? Node(?:\.js)? (?:version )?[\d>=<.^ ]+|"
            r"ReferenceError: (?:fetch|structuredClone) is not defined|"
            r"SyntaxError: Unexpected token '?\?\??\.?'?)",
            re.I,
        ),
        "title": "Node version mismatch",
        "cause": (
            "The build machine runs a different Node major version than local. "
            "Newer syntax/APIs (optional chaining, global fetch, structuredClone) "
            "crash on older runtimes, or a package's engines field rejects the install."
        ),
        "fix": [
            "Check local version with `node -v`.",
            "Pin it: add `\"engines\": {\"node\": \"20.x\"}` to package.json (use your major).",
            "On Vercel also set the Node version in Project Settings → General.",
            "Commit an `.nvmrc` with the same version so contributors match.",
        ],
    },
    {
        "id": "lockfile_mismatch",
        "pattern": re.compile(
            r"(lockfile.*(?:out.?of.?date|does not match|needs? to be updated)|"
            r"npm ci.{0,4}can only install packages when your package(?:-lock)?\.json|"
            r"ERR_PNPM_OUTDATED_LOCKFILE|Your lockfile needs to be updated)",
            re.I,
        ),
        "title": "Lockfile out of sync with package.json",
        "cause": (
            "package.json was edited (or a dep added) without regenerating the "
            "lockfile. CI uses `npm ci`/frozen installs, which refuse to proceed."
        ),
        "fix": [
            "Locally run the install for your package manager (npm install / pnpm install / yarn).",
            "Commit the updated lockfile.",
            "Never hand-edit package.json versions without reinstalling.",
        ],
    },
    {
        "id": "oom",
        "pattern": re.compile(
            r"(JavaScript heap out of memory|FATAL ERROR: .*Allocation failed|"
            r"Killed\s*$|signal: killed|exit code:? 137|ENOMEM)",
            re.I | re.M,
        ),
        "title": "Build ran out of memory (OOM)",
        "cause": (
            "The build exceeded the platform's memory limit (often 8 GB on hosted "
            "CI). Typical culprits: huge source maps, unbounded static generation, "
            "or a dependency cycle in bundling."
        ),
        "fix": [
            "Set `NODE_OPTIONS=--max-old-space-size=4096` (or platform max) as a build env var.",
            "Disable production source maps if not needed (`productionBrowserSourceMaps: false` in Next.js).",
            "If statically generating thousands of pages, switch the heavy routes to dynamic/ISR.",
            "Check for accidental bundling of server-only heavy deps into the client.",
        ],
    },
    {
        "id": "typescript_error",
        "pattern": re.compile(
            r"(Type error: |error TS\d{4,5}:|Failed to compile\.\s*\n.*\.tsx?)",
        ),
        "title": "TypeScript compile error blocking the build",
        "cause": (
            "Production builds run a full type check; `next dev` and most local "
            "dev servers do not, so type errors surface only at deploy."
        ),
        "fix": [
            "Reproduce locally with `npx tsc --noEmit` — fix every error it lists.",
            "Add that command to a pre-push hook or CI step so it never reaches deploy.",
            "Avoid `ignoreBuildErrors: true`; it ships the breakage instead of fixing it.",
        ],
    },
    {
        "id": "command_not_found",
        "pattern": re.compile(
            r"(command not found|sh: .*?: not found|'\S+' is not recognized as an internal)",
            re.I,
        ),
        "title": "Build command not found",
        "cause": (
            "The configured build command calls a binary that isn't installed in "
            "the build image (global CLI assumed, or wrong package manager)."
        ),
        "fix": [
            "Invoke CLIs through the package manager (`npx <tool>` / npm scripts) instead of assuming a global install.",
            "Add the tool to devDependencies so it's present after install.",
            "Verify the platform's 'Build Command' setting matches a script that exists in package.json.",
        ],
    },
    {
        "id": "peer_dep_conflict",
        "pattern": re.compile(
            r"(ERESOLVE unable to resolve dependency tree|Conflicting peer dependency|"
            r"Could not resolve dependency:\s*peer)",
            re.I,
        ),
        "title": "Peer dependency conflict",
        "cause": (
            "Two packages demand incompatible versions of a shared peer "
            "(classically React). npm ≥7 hard-fails on this in CI."
        ),
        "fix": [
            "Read which two packages conflict in the error output.",
            "Upgrade the outdated one to a release that supports your peer version.",
            "Only as a stopgap, set `legacy-peer-deps=true` in .npmrc — and file the upgrade as debt.",
        ],
    },
    {
        "id": "prisma_generate",
        "pattern": re.compile(
            r"(@prisma/client did not initialize yet|prisma generate|"
            r"Cannot find module '\.prisma)",
            re.I,
        ),
        "title": "Prisma client not generated in build",
        "cause": (
            "Prisma's client is generated code; hosted builds with cached "
            "node_modules skip postinstall, so the generated client is missing."
        ),
        "fix": [
            "Change the build script to `prisma generate && next build` (or your framework's equivalent).",
            "Or add `\"postinstall\": \"prisma generate\"` to package.json scripts.",
        ],
    },
    {
        "id": "prerender_error",
        "pattern": re.compile(
            r"(Error occurred prerendering page|Export encountered errors on following paths|"
            r"PrerenderError|Error: Page with `dynamic = \"error\"`)",
        ),
        "title": "Static prerendering failed",
        "cause": (
            "Next.js tried to render the page at BUILD time, where there's no "
            "request, no browser, and only build-time env vars. Code that reads "
            "headers/cookies, fetches your own API, touches window, or uses a "
            "missing env var works in `next dev` and dies here."
        ),
        "fix": [
            "Find the page path named in the error and reproduce with `next build` locally.",
            "If it needs request data or live APIs: mark it dynamic (`export const dynamic = 'force-dynamic'`) or move the logic client-side.",
            "If it reads env vars: confirm they're set in the BUILD environment, not just runtime.",
            "Never fetch your own deployment's API routes during prerender — they don't exist yet at build time.",
        ],
    },
    {
        "id": "exit_code_generic",
        "pattern": re.compile(
            r"(Command .* exited with (?:code )?[1-9]\d*|Build failed|"
            r"Error: Process completed with exit code [1-9])",
            re.I,
        ),
        "title": "Generic non-zero exit (no specific signature matched)",
        "cause": (
            "The build failed but the log doesn't match a known failure "
            "signature. The real error is usually 5–30 lines above the final "
            "exit message."
        ),
        "fix": [
            "Scroll up from the exit line to the first ERROR/stack trace — that's the root cause.",
            "Re-run this script on just that section.",
            "If the log is truncated, fetch the full raw log from the platform dashboard.",
        ],
    },
]


def diagnose(text: str):
    """Return list of matched rules with the matching excerpt (max 3, deduped)."""
    hits = []
    seen = set()
    for rule in RULES:
        m = rule["pattern"].search(text)
        if not m or rule["id"] in seen:
            continue
        seen.add(rule["id"])
        # Grab the matching line plus one line of context either side.
        start = text.rfind("\n", 0, m.start()) + 1
        end = text.find("\n", m.end())
        end = len(text) if end == -1 else end
        excerpt = text[start:end].strip()[:300]
        hits.append({
            "id": rule["id"],
            "title": rule["title"],
            "cause": rule["cause"],
            "fix": rule["fix"],
            "excerpt": excerpt,
        })
    # Generic rule is a fallback: drop it if anything specific matched.
    if len(hits) > 1:
        hits = [h for h in hits if h["id"] != "exit_code_generic"]
    return hits[:3]


def render(hits):
    if not hits:
        return ("No known failure signature found. The log may be incomplete — "
                "paste the section around the first ERROR line.")
    out = []
    for i, h in enumerate(hits, 1):
        out.append(f"## Diagnosis {i}: {h['title']}")
        out.append(f"Matched: `{h['excerpt']}`")
        out.append(f"\nWhy this happens: {h['cause']}\n")
        out.append("Fix:")
        out.extend(f"  {n}. {step}" for n, step in enumerate(h["fix"], 1))
        out.append("")
    return "\n".join(out)


def main(argv):
    args = [a for a in argv[1:] if a != "--json"]
    as_json = "--json" in argv
    if not args:
        print(__doc__)
        return 2
    text = sys.stdin.read() if args[0] == "-" else open(args[0], errors="replace").read()
    hits = diagnose(text)
    print(json.dumps(hits, indent=2) if as_json else render(hits))
    return 0 if hits else 2


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv))
    except BrokenPipeError:  # piped to head/grep — exit quietly
        sys.stderr.close()
        sys.exit(0)
