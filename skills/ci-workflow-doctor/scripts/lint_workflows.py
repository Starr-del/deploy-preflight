#!/usr/bin/env python3
"""ci-workflow-doctor: lint GitHub Actions workflows for deploy-breaking mistakes.

Offline. Stdlib only (line-structured YAML heuristics — no yaml dependency,
which keeps this pack zero-install). Checks .github/workflows/*.yml for:

  - MUTABLE_ACTION_REF: third-party action pinned to a branch/major tag instead
    of a SHA (supply-chain + surprise-breakage risk)
  - MISSING_CONCURRENCY: a deploy job with no concurrency group — two pushes
    deploy in parallel and the OLDER one can finish last
  - SECRET_IN_RUN: ${{ secrets.X }} interpolated directly into a run: script
    (leaks via shell tracing/error echo; pass via env: instead)
  - PR_TARGET_WITH_CHECKOUT: pull_request_target + checkout of PR head — the
    classic workflow that lets a fork PR exfiltrate your secrets
  - NO_TIMEOUT: job without timeout-minutes (hung deploys burn minutes and
    block the queue)
  - UNPINNED_RUNNER: runs-on: ubuntu-latest for deploy jobs (image rolls under
    you; pin to e.g. ubuntu-24.04 for reproducible deploys)

Usage:
    python3 lint_workflows.py <repo_root_or_workflows_dir> [--json]

Exit codes: 0 clean, 1 findings, 2 usage error.
"""
import json
import os
import re
import sys

DEPLOY_HINTS = re.compile(r"(deploy|release|publish|production|prod\b)", re.I)
OFFICIAL_OWNERS = ("actions/", "github/", "docker/")
SHA_RE = re.compile(r"@[0-9a-f]{40}\b")
USES_RE = re.compile(r"^\s*(?:-\s+)?uses:\s*([^\s#]+)")
SECRET_IN_RUN_RE = re.compile(r"\$\{\{\s*secrets\.[A-Za-z0-9_]+\s*\}\}")


def parse_jobs(lines):
    """Heuristic split of a workflow file into (jobname, start, end, indent)."""
    jobs = []
    jobs_idx = None
    for i, ln in enumerate(lines):
        if re.match(r"^jobs:\s*(#.*)?$", ln):
            jobs_idx = i
            break
    if jobs_idx is None:
        return jobs
    job_indent = None
    current = None
    for i in range(jobs_idx + 1, len(lines)):
        ln = lines[i]
        if not ln.strip() or ln.lstrip().startswith("#"):
            continue
        indent = len(ln) - len(ln.lstrip())
        if indent == 0:  # left the jobs: block
            break
        m = re.match(r"^(\s+)([A-Za-z0-9_-]+):\s*(#.*)?$", ln)
        if m and (job_indent is None or len(m.group(1)) == job_indent):
            # job keys sit at the first indent level under jobs:
            if job_indent is None:
                job_indent = len(m.group(1))
            if len(m.group(1)) == job_indent:
                if current:
                    current["end"] = i
                    jobs.append(current)
                current = {"name": m.group(2), "start": i, "end": len(lines)}
    if current:
        jobs.append(current)
    return jobs


def lint_file(path, rel):
    text = open(path, errors="replace").read()
    lines = text.split("\n")
    findings = []

    def add(fid, sev, line, title, advice):
        findings.append({"id": fid, "severity": sev, "file": rel,
                         "line": line, "title": title, "advice": advice})

    has_concurrency_top = bool(re.search(r"^concurrency:", text, re.M))
    is_pr_target = bool(re.search(r"^\s*pull_request_target\s*:?", text, re.M))

    # file-level scans
    for i, ln in enumerate(lines, 1):
        m = USES_RE.match(ln)
        if m:
            ref = m.group(1)
            if "@" in ref and not ref.startswith("./"):
                owner_ok = ref.startswith(OFFICIAL_OWNERS)
                if not SHA_RE.search(ref) and not owner_ok:
                    add("MUTABLE_ACTION_REF", "high", i,
                        f"Third-party action not pinned to a SHA: {ref}",
                        "Pin to a full commit SHA (uses: owner/action@<40-char-sha>). "
                        "Tags and branches can be force-pushed by a compromised "
                        "maintainer — your deploy then runs their code with your secrets.")
        if "run:" in ln or re.match(r"^\s{6,}", ln):
            if SECRET_IN_RUN_RE.search(ln) and "env:" not in ln:
                # only flag when inside a run scalar, approximated by context
                window = "\n".join(lines[max(0, i - 6):i])
                if re.search(r"run:\s*\|?", window):
                    add("SECRET_IN_RUN", "high", i,
                        "Secret interpolated directly into a run: script",
                        "Pass it via the step's env: block and reference it as a "
                        "shell variable ($MY_SECRET). Direct ${{ secrets.* }} "
                        "interpolation can leak through set -x, error messages, "
                        "and command logging.")
        if is_pr_target and re.search(r"uses:\s*actions/checkout", ln):
            window = "\n".join(lines[i:i + 6])
            if re.search(r"ref:.*(head|github\.event\.pull_request)", window):
                add("PR_TARGET_WITH_CHECKOUT", "critical", i,
                    "pull_request_target checks out PR head code",
                    "This runs untrusted fork code WITH access to your secrets. "
                    "Use plain pull_request, or never check out the PR ref in a "
                    "pull_request_target workflow.")

    # job-level scans
    for job in parse_jobs(lines):
        body = "\n".join(lines[job["start"]:job["end"]])
        jl = job["start"] + 1
        is_deployish = bool(DEPLOY_HINTS.search(job["name"])) or bool(
            re.search(r"(vercel|netlify|wrangler|fly deploy|aws s3 sync|gcloud .*deploy|kubectl apply)", body, re.I))
        if "timeout-minutes" not in body:
            add("NO_TIMEOUT", "low", jl,
                f"Job '{job['name']}' has no timeout-minutes",
                "A hung step runs for GitHub's 6-hour default, burning minutes and "
                "blocking queued deploys. Set timeout-minutes: 15 (or what fits).")
        if is_deployish:
            if not has_concurrency_top and "concurrency" not in body:
                add("MISSING_CONCURRENCY", "high", jl,
                    f"Deploy job '{job['name']}' has no concurrency group",
                    "Two rapid pushes deploy in parallel and can finish out of "
                    "order — the older build wins. Add:\n"
                    "      concurrency:\n        group: deploy-${{ github.ref }}\n"
                    "        cancel-in-progress: true")
            m = re.search(r"runs-on:\s*(\S+)", body)
            if m and m.group(1).strip("'\"") in ("ubuntu-latest", "macos-latest", "windows-latest"):
                add("UNPINNED_RUNNER", "low", jl,
                    f"Deploy job '{job['name']}' uses {m.group(1)}",
                    "-latest images roll forward on GitHub's schedule; deploys "
                    "should be reproducible. Pin the image, e.g. runs-on: ubuntu-24.04.")
    return findings


def analyze(target):
    candidate = os.path.join(target, ".github", "workflows")
    if os.path.isdir(candidate):
        wf_dir = candidate
    else:
        # allow pointing directly at a workflows dir
        has_yml = any(fn.endswith((".yml", ".yaml")) for fn in os.listdir(target))
        if not has_yml:
            return None
        wf_dir = target
    findings = []
    for fn in sorted(os.listdir(wf_dir)):
        if fn.endswith((".yml", ".yaml")):
            findings.extend(lint_file(os.path.join(wf_dir, fn), fn))
    return findings


def render(findings):
    if findings is None:
        return "No .github/workflows directory found."
    if not findings:
        return "Clean: workflows pass all deploy-safety checks."
    order = {"critical": 0, "high": 1, "medium": 2, "low": 3}
    out = [f"{len(findings)} workflow finding(s):\n"]
    for h in sorted(findings, key=lambda x: (order[x["severity"]], x["file"], x["line"])):
        out.append(f"[{h['severity'].upper()}] {h['title']} — {h['file']}:{h['line']}")
        out.append(f"    {h['advice']}\n")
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
