#!/usr/bin/env python3
"""lockfile-doctor: catch package-manager drift that causes "works on my machine"
deploy failures.

Offline. Stdlib only. Checks:
  - MULTIPLE_LOCKFILES: package-lock.json + pnpm-lock.yaml + yarn.lock coexisting
    (platform picks one; teammates use another; versions silently diverge)
  - NO_LOCKFILE: package.json with no lockfile at all (every deploy resolves
    fresh versions — builds are non-reproducible by definition)
  - PM_FIELD_MISMATCH: packageManager field disagrees with the lockfile present
  - NO_ENGINES: no engines.node (build machine picks its own Node)
  - GIT_DEP: dependency pinned to a git URL/branch (non-reproducible + slow installs)
  - FILE_DEP: file:/link: dependency that won't exist on the build machine
  - WILDCARD_DEP: "*" or "latest" version ranges

Usage:
    python3 lockfile_doctor.py <project_root> [--json]

Exit codes: 0 clean, 1 findings, 2 usage error.
"""
import json
import os
import re
import sys

LOCKFILES = {
    "package-lock.json": "npm",
    "npm-shrinkwrap.json": "npm",
    "pnpm-lock.yaml": "pnpm",
    "yarn.lock": "yarn",
    "bun.lockb": "bun",
    "bun.lock": "bun",
}


def load_pkg(root):
    p = os.path.join(root, "package.json")
    if not os.path.isfile(p):
        return None
    try:
        return json.load(open(p, errors="replace"))
    except json.JSONDecodeError as e:
        return {"__parse_error__": str(e)}


def analyze(root):
    findings = []

    def add(fid, sev, title, advice):
        findings.append({"id": fid, "severity": sev, "title": title, "advice": advice})

    pkg = load_pkg(root)
    if pkg is None:
        return {"findings": [], "note": "No package.json found — nothing to check."}
    if "__parse_error__" in pkg:
        add("PKG_JSON_INVALID", "critical",
            f"package.json is not valid JSON: {pkg['__parse_error__']}",
            "Fix the syntax error; every install and deploy fails until this parses.")
        return {"findings": findings}

    present = [lf for lf in LOCKFILES if os.path.isfile(os.path.join(root, lf))]
    managers = sorted({LOCKFILES[lf] for lf in present})

    if not present:
        add("NO_LOCKFILE", "high",
            "No lockfile committed",
            "Without a lockfile every install resolves the newest matching versions "
            "— local and deploy can differ on any day. Run your package manager's "
            "install once and commit the lockfile it produces.")
    if len(managers) > 1:
        add("MULTIPLE_LOCKFILES", "high",
            f"Lockfiles from multiple package managers: {', '.join(present)}",
            "The deploy platform will pick one (usually by precedence you didn't "
            "choose) while developers use another, so installed versions diverge. "
            "Pick one manager, delete the other lockfiles, and add them to .gitignore.")

    pm_field = pkg.get("packageManager", "")
    if pm_field and managers:
        declared = pm_field.split("@")[0]
        if declared not in managers:
            add("PM_FIELD_MISMATCH", "medium",
                f'packageManager declares "{pm_field}" but lockfile(s) are from: {", ".join(managers)}',
                "Corepack-enabled environments will use the declared manager, which "
                "can't read the other manager's lockfile. Align the field with the "
                "lockfile you actually commit.")

    has_nvmrc = any(os.path.isfile(os.path.join(root, f)) for f in (".nvmrc", ".node-version"))
    if (("engines" not in pkg or "node" not in pkg.get("engines", {})) and not has_nvmrc):
        add("NO_ENGINES", "medium",
            "No engines.node in package.json (and no .nvmrc)",
            'The build machine picks its own Node version, which changes under you. '
            'Add e.g. "engines": {"node": ">=20 <21"} and an .nvmrc to match.')

    deps = {}
    for section in ("dependencies", "devDependencies"):
        deps.update({k: (v, section) for k, v in pkg.get(section, {}).items()
                     if isinstance(v, str)})
    for name, (spec, section) in sorted(deps.items()):
        if re.match(r"^(git(\+\w+)?:|github:|https?://.*\.git|[\w-]+/[\w.-]+#)", spec):
            add("GIT_DEP", "medium",
                f"{name} ({section}) pinned to a git ref: {spec}",
                "Branch refs move; even commit pins make installs slow and break if "
                "the repo vanishes. Prefer a published version, or pin to an exact "
                "commit SHA if git is unavoidable.")
        elif spec.startswith(("file:", "link:", "portal:")):
            add("FILE_DEP", "high",
                f"{name} ({section}) points at a local path: {spec}",
                "That path exists on your machine, not the build machine — deploy "
                "install fails. Use a workspace setup or publish the package.")
        elif spec in ("*", "latest", "x"):
            add("WILDCARD_DEP", "medium",
                f"{name} ({section}) has wildcard version \"{spec}\"",
                "Any release, including a breaking major, satisfies this — your next "
                "deploy can pull code you've never run. Pin a real range.")

    return {"findings": findings, "lockfiles": present, "managers": managers}


def render(result):
    if "note" in result:
        return result["note"]
    f = result["findings"]
    if not f:
        return ("Clean: single package manager ({}), lockfile committed, engines "
                "pinned, no fragile dependency specs.".format(
                    ", ".join(result.get("managers") or ["?"])))
    order = {"critical": 0, "high": 1, "medium": 2, "low": 3}
    out = [f"{len(f)} finding(s):\n"]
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
