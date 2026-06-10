# SHIP.md — exact steps to publish this repo

Total time: ~25 minutes. Do steps 1–3 today; 4–6 can follow within the week.

## 1. Push to GitHub (5 min)

```bash
cd deploy-preflight
git init
git add .
git commit -m "deploy-preflight v0.1.0 — 10 offline deploy-safety skills, 105 tests"
```

Create the repo (either):
```bash
# with GitHub CLI:
gh repo create deploy-preflight --public --source=. --push \
  --description "Offline deploy-safety skills for Claude Code. Zero credentials, zero network, zero dependencies."
# or manually: github.com/new → name: deploy-preflight → public → then:
git remote add origin https://github.com/<YOUR_USERNAME>/deploy-preflight.git
git branch -M main
git push -u origin main
```

Then on the repo page:
- Add topics: `claude-code`, `claude-skills`, `claude`, `deployment`, `devops`, `static-analysis`
- Confirm the README renders and the test badge claim (105 tests) matches — run `python3 tests/run_tests.py` once more before pushing.

## 2. Tag a release (2 min)

```bash
git tag -a v0.1.0 -m "Initial release: 10 skills, 105 passing tests"
git push origin v0.1.0
```
On GitHub → Releases → Draft new release → choose v0.1.0 → paste the skill table from README → Publish. Directories prefer projects with releases.

## 3. Verify install path works (3 min)

In any project with Claude Code:
```bash
mkdir -p .claude/skills && cp -r /path/to/deploy-preflight/skills/* .claude/skills/
```
Open Claude Code, ask: "is this project ready to deploy?" — confirm it triggers rollback-readiness. If it doesn't trigger, the descriptions need another pass; file yourself an issue.

## 4. Submit to directories (10 min)

Each is a small PR or form. Submit to, in priority order:
1. **awesome-claude-code** (hesreallyhim) — PR adding one line under Skills. Follow their CONTRIBUTING.md format exactly; mis-formatted PRs get closed.
2. **claude.com/plugins** ecosystem / marketplace repos — check current submission process in each repo's CONTRIBUTING.
3. **awesome-skills / claudemarketplaces.com** style directories — most have a submit form; emphasize the trust angle: *no network, no credentials, no install*.

One-liner to reuse: "deploy-preflight — 10 offline deploy-safety skills (env drift, secrets, migrations, CORS, CI, DNS). Stdlib-only Python, zero credentials, 105 tests."

## 5. The launch post (one, not five)

Single post, one screenshot: a failed Vercel log piped into deploy-log-doctor producing the diagnosis. Text skeleton:

> Every Claude Code deploy skill I found needs your API keys and works *after* the build failed. I built the opposite: 10 offline static checks that catch the failure before you push. No network, no creds, stdlib Python, 105 tests. [link]

Post to: r/ClaudeAI, then X. If traction, Show HN with the same screenshot.

## 6. After launch

- Respond to every issue within 24h for the first two weeks — early responsiveness is what converts visitors to stars.
- Inevitable comment: "this is just gitleaks/actionlint." Prepared answer: correct — those are better at their single domains; this is the curated, zero-install, agent-native preflight layer that composes them into one pass for Claude Code. Link to them in the README (already done in Prior art).

## Definition of shipped

Public repo + release tag + at least one directory submission + one post. Not before.
