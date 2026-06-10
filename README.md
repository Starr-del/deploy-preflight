# deploy-preflight

**Catch the deploy failure before you deploy.** Ten offline skills for Claude Code that statically analyze your project for the mistakes that break first deploys — missing env vars, committed secrets, irreversible migrations, CORS holes, lockfile drift, DNS cutover errors — *before* you push.

**Zero credentials. Zero network. Zero dependencies.** Every script is stdlib-only Python 3.8+. Nothing is installed, nothing phones home, no API keys are read. Your code never leaves your machine.

## Why this exists

Existing deploy tooling for Claude Code (the official Vercel plugin, log-fetching skills, CLI wrappers) operates *after* the failure: it needs your account, your tokens, and a deploy that already broke. This pack is the other half — deterministic preflight checks that run on the repo itself, the way a linter does. The two compose: this pack prevents the failure classes that are preventable; the API tools debug whatever's left.

## The 10 skills

| Skill | Catches | Run it when |
|---|---|---|
| **rollback-readiness** | 8-check deploy-safety score, 0–100 | Before every push. Start here. |
| **deploy-log-doctor** | Classifies failed build logs (11 failure signatures) | A build just failed |
| **env-drift** | Env vars missing / undocumented / unused / leaked to client bundles | First deploy, new teammate, "undefined in prod" |
| **secret-preflight** | Committed API keys, tokens, private keys (pattern + entropy) | Before any push to a shared/public repo |
| **migration-reversibility** | Irreversible SQL, deploy-window breakers, lock-taking indexes | Any release containing schema changes |
| **cors-auditor** | Wildcard+credentials, reflected origins, null-origin allowlists | Any API serving a browser frontend |
| **ci-workflow-doctor** | pull_request_target exfiltration, unpinned actions, missing deploy concurrency | Editing GitHub Actions |
| **lockfile-doctor** | Multiple lockfiles, manager mismatch, git/file/wildcard deps | "Works on my machine" |
| **dns-cutover** | Wrong/missing/stale records for Vercel, Netlify, CF Pages, GH Pages | Pointing a custom domain |
| **bundle-weight** | Heavyweight deps with native replacements, duplicate-purpose libraries | Slow builds, slow cold starts |

Each skill = `SKILL.md` (instructions Claude loads on demand) + a tested CLI script. Every script supports `--json` for structured output and uses consistent exit codes: `0` clean, `1` findings, `2` usage error.

## Install

```bash
# Claude Code — copy the skills you want (or all of them):
mkdir -p .claude/skills
cp -r skills/* .claude/skills/

# Or use any script standalone, no Claude required:
python3 skills/rollback-readiness/scripts/readiness.py .
```

## Quick start

```bash
# the capstone check — run before pushing
python3 skills/rollback-readiness/scripts/readiness.py .

# a deploy just failed — paste the log
pbpaste | python3 skills/deploy-log-doctor/scripts/diagnose_log.py -

# about to point your domain
python3 skills/dns-cutover/scripts/dns_cutover.py plan yourdomain.com vercel
```

## Tested

`tests/run_tests.py` runs 105 assertions across all 10 scripts — positive cases (dirty fixtures must be flagged) and negative cases (clean fixtures must pass silently):

```bash
python3 tests/run_tests.py
```

## Built against documented failures

The checks aren't hypothetical — they map to the failure classes documented across thousands of real AI-built deployments: Supabase service_role keys and other secrets shipped in frontend bundles, tables exposed because Row Level Security was never enabled, hardcoded localhost URLs, env vars that exist locally and nowhere else, and irreversible migrations run against production. secret-preflight decodes JWTs offline and escalates service_role keys specifically; migration-reversibility audits RLS on Supabase projects; env-drift catches client-bundle leaks, localhost URLs, and server env reads inside 'use client' components.

## Design rules

1. **Offline always.** If a check would need the network, it doesn't belong here.
2. **Stdlib only.** `pip install` is itself a deploy step that can fail.
3. **Precision over recall.** A preflight tool that cries wolf gets deleted. Clean fixtures must pass with zero findings; suppression comments (`secret-preflight: allow`) exist for the rest.
4. **Every finding teaches.** Output explains *why* it breaks deploys, not just *that* it matched.

## Prior art, honestly

The official Vercel plugin and marketplace skills for deploy/log/env management are good at what they do — live operations against your account. This pack deliberately doesn't compete there. If you need to fetch logs from Vercel's API, use those; if you want to catch the failure before it exists, use this.

## Disclaimer

This software is provided **"as is", without warranty of any kind**, per the [MIT License](LICENSE). By using it you accept that:

- These are **static, heuristic checks**. They can and will produce false negatives (real problems missed) and occasional false positives. A clean run is **not** a guarantee that your deployment is safe, secure, or free of exposed secrets, and must not be treated as one.
- This is **not a security audit, not penetration testing, and not legal, security, or compliance advice**. Static analysis cannot detect runtime issues such as broken authentication logic or data exposed through legitimate endpoints. For anything handling real user data, get a proper security review.
- **You are solely responsible** for your deployments, your data, your keys, and the consequences of acting (or not acting) on this tool's output. The authors and contributors accept no liability for any damages, losses, breaches, or downtime arising from use of this software.
- Findings about third-party platforms (Vercel, Netlify, Supabase, GitHub, Cloudflare) reflect their behavior at time of writing and may be outdated. Always confirm against the platform's current documentation.

MIT licensed.
