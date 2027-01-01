"""Discover, verify, apply and publish-check MSAL-family updates.

Nothing in this module executes sample or package code.
"""
import ast
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.request import urlopen

from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version


CONFIG = json.loads(Path(__file__).with_name("config.json").read_text())
PYTHONS = sorted({row["python"] for row in CONFIG["matrix"]}, key=Version)
# Only these two shapes can be raised without guessing the author's intent.
DECLARATION = re.compile(
    r"(?P<head>\s*[\w.-]+(?:\[[^\]]*\])?\s*(?:>=|==)\s*)(?P<floor>\d+(?:\.\d+)*)"
    r"(?:(?P<comma>\s*,\s*<\s*)(?P<cap>\d+(?:\.\d+)*))?(?P<tail>\s*(?:;.*|#.*)?)")
OTHER_MANIFESTS = re.compile(
    r"pyproject\.toml|setup\.(py|cfg)|Pipfile(\.lock)?|(poetry|uv|pdm)\.lock|pylock.*\.toml"
    r"|environment\.ya?ml|constraints.*\.txt|requirements.*\.in|package(-lock)?\.json|yarn\.lock"
    r"|pnpm-lock\.yaml|.*\.(cs|fs|vb)proj|.*\.(props|targets)|packages\.(config|lock\.json)|pom\.xml"
    r"|.*\.gradle(\.kts)?|go\.mod", re.I)


class Blocked(Exception):
    """The update cannot proceed without a person."""


def git(*args):
    return subprocess.run(["git"] + list(args), check=True, stdout=subprocess.PIPE,
                          encoding="utf-8").stdout


def gh(endpoint, pages=False):
    command = ["gh", "api", endpoint] + (["--paginate", "--slurp"] if pages else [])
    data = json.loads(subprocess.run(command, check=True, stdout=subprocess.PIPE,
                                     encoding="utf-8").stdout)
    return [item for page in data for item in page] if pages else data


def read(path):
    with open(path, encoding="utf-8", newline="") as file:
        return file.read()


def write(path, text):
    with open(path, "w", encoding="utf-8", newline="") as file:
        file.write(text)


def load(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def save(path, value):
    write(path, json.dumps(value, indent=2) + "\n")


def parse(text, path="requirements"):
    """Return {package: {floor, line}} for the MSAL family in one requirements file."""
    found = {}
    for line in text.splitlines():
        requirement = re.split(r"(?:^|\s)#", line)[0].strip()
        if "msal" not in requirement.lower():
            continue
        try:
            name = canonicalize_name(Requirement(requirement).name)
        except InvalidRequirement:
            name = None
        match = DECLARATION.fullmatch(line)
        if name not in CONFIG["packages"] or name in found or not match:
            raise Blocked("Unsupported MSAL declaration in {}: {}".format(path, requirement))
        found[name] = {"floor": match["floor"], "line": line}
    return found


def inventory():
    """Find every tracked manifest that uses the family; refuse formats we cannot update."""
    found = {}
    for path in filter(None, git("ls-files", "-z").split("\0")):
        name = path.rsplit("/", 1)[-1]
        if re.fullmatch(r"requirements[\w.-]*\.txt", name):
            packages = parse(read(path), path)
            if packages:
                found[path] = packages
        elif OTHER_MANIFESTS.fullmatch(name) and re.search(
                r"\bmsal\b|Microsoft\.Identity\.", read(path), re.I):
            raise Blocked("MSAL or IdWeb found in an unsupported manifest: " + path)
    return found


def raised(line, version):
    """Move only the floor, widening the cap when the target is a later major version."""
    match = DECLARATION.fullmatch(line)
    cap = match["cap"]
    if cap and Version(version) >= Version(cap):
        cap = str(Version(version).major + 1)
    return match["head"] + version + ((match["comma"] + cap) if cap else "") + match["tail"]


def releases(name, floor):
    """Return at most two verified stable upgrades, newest first, and why newer ones are withheld."""
    source = CONFIG["packages"][name]
    published = {}
    for release in gh("repos/{}/releases?per_page=100".format(source), pages=True):
        try:
            version = Version(release["tag_name"])
        except InvalidVersion:
            continue
        if not release["draft"] and not release["prerelease"] and not version.is_prerelease:
            published[version] = release
    with urlopen("https://pypi.org/pypi/{}/json".format(name), timeout=30) as response:
        feed = json.load(response)["releases"]
    eligible, withheld = [], []
    for text in sorted(feed, key=Version, reverse=True):
        version = Version(text)
        files = [item for item in feed[text] if not item["yanked"]]
        if version <= Version(floor) or len(eligible) == 2:
            break
        if version.is_prerelease or not files:
            continue
        runtimes = {item["requires_python"] or "" for item in files}
        dropped = [python for python in PYTHONS
                   if not all(python in SpecifierSet(spec) for spec in runtimes)]
        if dropped or "" in runtimes:
            reason = ("drops supported Python " + ", ".join(dropped)) if dropped else "no runtime metadata"
            withheld.append({"version": text, "reason": reason})
        elif version not in published:
            withheld.append({"version": text, "reason": "no matching stable GitHub release"})
        else:
            tag = published[version]["tag_name"]
            notes = {item["tag_name"]: (item["body"] or "")[:6000]
                     for key, item in sorted(published.items()) if Version(floor) < key <= version}
            eligible.append({"version": text, "requires_python": sorted(runtimes),
                             "commit": gh("repos/{}/commits/{}".format(source, tag))["sha"],
                             "url": published[version]["html_url"], "notes": notes})
    return {"eligible": eligible, "withheld": withheld}


def expected_updates(found, evidence, fallback=False):
    updates = []
    for path, packages in found.items():
        for name, entry in packages.items():
            options = evidence[name]["eligible"][int(fallback):]
            if options and Version(options[0]["version"]) > Version(entry["floor"]):
                version = options[0]["version"]
                updates.append({"manifest": path, "name": name, "from": entry["floor"],
                                "version": version,
                                "requirement": raised(entry["line"], version).strip()})
    return updates


def overlap(repository, paths):
    """Return the first open PR touching any of these paths."""
    for pull in gh("repos/{}/pulls?state=open&per_page=100".format(repository), pages=True):
        files = gh("repos/{}/pulls/{}/files?per_page=100".format(repository, pull["number"]), pages=True)
        if len(files) >= 3000:
            raise Blocked("PR #{} is too large to check for overlap".format(pull["number"]))
        touched = {name for item in files for name in (item["filename"], item.get("previous_filename"))}
        if touched & set(paths):
            return pull["number"]
    return None


def sources(plan):
    """Production Python files an agent may edit: only those beneath an updated manifest's sample."""
    folders = tuple({update["manifest"].rpartition("/")[0] + "/" for update in plan["updates"]})
    return {path: read(path) for path in git("ls-files", "-z", "*.py").split("\0")
            if path.startswith(folders)}


def project(edits, files):
    """Apply exact, unique, non-overlapping replacements; return only files that change."""
    spans = {}
    for edit in edits:
        path, before, after = edit["path"], edit["before"], edit["after"]
        if path not in files:
            raise Blocked("Edit outside the affected samples: {}".format(path))
        if not before or files[path].count(before) != 1:
            raise Blocked("'before' must occur exactly once in {}".format(path))
        start = files[path].index(before)
        spans.setdefault(path, []).append((start, start + len(before), after))
    changed = {}
    for path, items in spans.items():
        text, limit = files[path], len(files[path])
        for start, end, after in sorted(items, reverse=True):
            if end > limit:
                raise Blocked("Overlapping edits in {}".format(path))
            text, limit = text[:start] + after + text[end:], start
        try:
            ast.parse(text)
        except SyntaxError as error:
            raise Blocked("Invalid Python in {}: {}".format(path, error))
        if text == files[path]:
            raise Blocked("Edit changes nothing in {}".format(path))
        changed[path] = text
    return changed


def apply(plan, edits):
    """Rebuild the candidate on its exact base, stage it, and return its tree ID."""
    if git("rev-parse", "HEAD").strip() != plan["base"] or git("status", "--porcelain").strip():
        raise Blocked("Candidate must be applied to a clean checkout of its base")
    found, changed = inventory(), {}
    for update in plan["updates"]:
        path = update["manifest"]
        entry = found[path][update["name"]]
        line = raised(entry["line"], update["version"])
        if Version(update["version"]) <= Version(entry["floor"]) or line.strip() != update["requirement"]:
            raise Blocked("Plan does not match the base manifest: " + path)
        changed[path] = changed.get(path, read(path)).replace(entry["line"], line, 1)
    changed.update(project(edits["edits"], sources(plan)))
    for path, text in changed.items():
        write(path, text)
    git("add", "-u")
    if set(git("diff", "--cached", "--name-only", "-z").split("\0")) - {""} != set(changed):
        raise Blocked("Candidate changed files outside the plan")
    return git("write-tree").strip()


def verify_results(directory, base, tree):
    """Every supported runtime must have passed on exactly this tree."""
    records = {record["label"]: record for record in map(load, Path(directory).glob("*/results.json"))}
    expected = {"{python}-{os}".format(**row) for row in CONFIG["matrix"]}
    if set(records) != expected:
        raise Blocked("Missing validation evidence: {}".format(sorted(expected ^ set(records))))
    for label, record in records.items():
        if (record["ok"] is not True or record["base"] != base or record["tree"] != tree
                or not record["results"]):
            raise Blocked("Validation did not pass on this candidate: " + label)
    return records


def plain(text):
    """Keep agent text from mentioning people or linking unrelated issues."""
    return re.sub(r"[@#](?=\w)", "", text)


def describe(plan, edits, records, url):
    lines = ["Automated MSAL dependency update. **Human review required; this PR is never auto-merged.**", "",
             "| Manifest | Package | Old minimum | New minimum |", "| --- | --- | --- | --- |"]
    lines += ["| `{manifest}` | {name} | {from} | {version} |".format(**u) for u in plan["updates"]]
    lines += ["", plain(plan["reason"]), "", "### Source changes", ""]
    lines += (["- `{}`: {}".format(c["path"], plain(c["reason"])) for c in edits["changes"]]
              or ["None. The dependency-only change passed every sample check."])
    lines += ["", "### Evidence", "",
              "- [Workflow run]({}) on base `{}`, tree `{}`".format(
                  url, plan["base"], next(iter(records.values()))["tree"]),
              "- Passed on " + ", ".join(sorted(records)),
              "- Each runtime tested both the new minimum and the latest version pip resolves, and found no "
              "production advisory that the base does not already have."]
    for name, evidence in plan["evidence"].items():
        chosen = {u["version"] for u in plan["updates"] if u["name"] == name}
        lines += ["- {} {}: [release]({}), commit `{}`".format(name, r["version"], r["url"], r["commit"])
                  for r in evidence["eligible"] if r["version"] in chosen]
    for name, evidence in plan["evidence"].items():
        if evidence["withheld"]:
            lines += ["", "### Newer {} releases not used as the minimum".format(name), ""]
            lines += ["- {version}: {reason}".format(**item) for item in evidence["withheld"]]
    existing = {}
    for label, record in sorted(records.items()):
        for finding in record["existing"]:
            existing.setdefault(finding, []).append(label)
    if existing:
        lines += ["", "### Advisories this update does not fix", "",
                  "The new minimum resolves to these, and so does a normal install of the base:", ""]
        lines += ["- {} ({})".format(finding, ", ".join(labels)) for finding, labels in sorted(existing.items())]
    if plan["rejected"]:
        lines += ["", "An earlier stable release was chosen because the newest one added advisories: "
                  + ", ".join(plan["rejected"])]
    return "\n".join(lines) + "\n"


def output(**values):
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as file:
        file.writelines("{}={}\n".format(key, value) for key, value in values.items())


def summarize(text):
    print(text, flush=True)
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as file:
        file.write(text + "\n\n")


def publish_check(plan_file, edits_file, results):
    """Recheck everything against live state, then commit the candidate locally."""
    plan, edits = load(plan_file), load(edits_file)
    repository, base = os.environ["GITHUB_REPOSITORY"], plan["base"]
    tree = apply(plan, edits)
    records = verify_results(results, base, tree)
    branch = gh("repos/" + repository)["default_branch"]
    if gh("repos/{}/commits/{}".format(repository, branch))["sha"] != base:
        raise Blocked("The default branch moved; run the workflow again")
    for update in plan["updates"]:
        now, then = ({r["version"]: r["commit"] for r in evidence["eligible"]} for evidence in
                     (releases(update["name"], update["from"]), plan["evidence"][update["name"]]))
        if update["version"] not in now or now[update["version"]] != then[update["version"]]:
            raise Blocked("Release evidence changed for " + update["name"])
    changed = [path for path in git("diff", "--cached", "--name-only", "-z").split("\0") if path]
    duplicate = overlap(repository, changed)
    if duplicate:
        summarize("Skipped publication: open PR #{} now overlaps.".format(duplicate))
        return output(publish="false")
    title = "Update " + ", ".join(sorted({"{name} to {version}".format(**u) for u in plan["updates"]}))
    git("-c", "user.name=MSAL sample maintenance",
        "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com",
        "commit", "-qm", title, "-m",
        "Co-authored-by: Copilot <223556219+Copilot@users.noreply.github.com>")
    if git("rev-parse", "HEAD^{tree}").strip() != tree:
        raise Blocked("Commit does not contain the validated tree")
    url = "{GITHUB_SERVER_URL}/{GITHUB_REPOSITORY}/actions/runs/{GITHUB_RUN_ID}".format(**os.environ)
    write(Path(os.environ["RUNNER_TEMP"]) / "pr-body.md", describe(plan, edits, records, url))
    output(publish="true", title=title, branch=branch)


def run(actions):
    """Dispatch argv to one of the module's commands and report blocks clearly."""
    try:
        actions[sys.argv[1]](*sys.argv[2:])
    except Blocked as error:
        print("::error::BLOCKED: " + str(error).replace("\n", " "))
        sys.exit(1)


if __name__ == "__main__":
    run({"apply": lambda plan, edits: print(apply(load(plan), load(edits))),
         "publish-check": publish_check})
