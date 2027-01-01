"""Test samples and compare production advisories on one interpreter. Runs without credentials."""
import json
import os
import subprocess
import sys
import tempfile
from functools import lru_cache
from pathlib import Path

from packaging.utils import canonicalize_name
from packaging.version import Version

from maintenance.updater import (Blocked, PYTHONS, apply, git, inventory, load, parse, read, run, save,
                                 summarize)


def pins(text, resolution):
    """'floor' pins each MSAL package to its declared minimum; 'latest' leaves pip free."""
    if resolution == "latest":
        return ""
    return "".join("{}=={}\n".format(name, entry["floor"]) for name, entry in parse(text).items())


def resolve(python, text, resolution):
    """Ask pip what it would install, using wheels only so no package code runs."""
    with tempfile.TemporaryDirectory() as folder:
        folder = Path(folder)
        (folder / "requirements.txt").write_text(text)
        (folder / "constraints.txt").write_text(pins(text, resolution))
        result = subprocess.run(
            [python, "-m", "pip", "install", "--dry-run", "--ignore-installed", "--only-binary=:all:",
             "--quiet", "--report", str(folder / "report.json"), "-r", str(folder / "requirements.txt"),
             "-c", str(folder / "constraints.txt")],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", errors="replace")
        if result.returncode:
            raise Blocked("Cannot resolve {} dependencies on {}: {}".format(
                resolution, python, result.stdout[-1500:]))
        report = load(folder / "report.json")
    return tuple(sorted((canonicalize_name(item["metadata"]["name"]), item["metadata"]["version"])
                        for item in report["install"]))


@lru_cache(maxsize=None)
def advisories(packages):
    """Return {(package, advisory)}; incomplete audit output is an error, never a pass."""
    with tempfile.TemporaryDirectory() as folder:
        file = Path(folder) / "requirements.txt"
        file.write_text("".join("{}=={}\n".format(*package) for package in packages))
        result = subprocess.run(
            [sys.executable, "-m", "pip_audit", "-r", str(file), "--no-deps", "--disable-pip",
             "--strict", "--format", "json", "--progress-spinner", "off"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8", errors="replace")
    try:
        audited = json.loads(result.stdout)["dependencies"]
        seen = {(canonicalize_name(item["name"]), item["version"]) for item in audited}
        found = {(canonicalize_name(item["name"]), vuln["id"]) for item in audited for vuln in item["vulns"]}
    except (ValueError, KeyError):
        raise Blocked("Advisory data is unavailable: " + result.stderr[-1000:])
    if seen != set(packages):
        raise Blocked("Advisory data is incomplete")
    return frozenset(found)


def regressions(python, before, after):
    """Return (added, existing) advisories for both resolutions.

    A normal install is compared strictly with the base's normal install. Raising the minimum also moves the
    transitive packages in the floor install, so a finding there that the base's normal install on this
    interpreter already has is reported as existing rather than added.
    """
    added, existing = [], []
    for path, text in after.items():
        old = {resolution: advisories(resolve(python, before[path], resolution)) if path in before else frozenset()
               for resolution in ("floor", "latest")}
        for resolution in ("floor", "latest"):
            for finding in sorted(advisories(resolve(python, text, resolution)) - old[resolution]):
                known = resolution == "floor" and finding in old["latest"]
                (existing if known else added).append("{} {}: {} {}".format(path, resolution, *finding))
    return added, existing


def base_manifests(base, paths):
    tracked = set(git("ls-tree", "-r", "--name-only", "-z", base).split("\0"))
    return {path: git("show", "{}:{}".format(base, path)) for path in paths if path in tracked}


def check_samples(python):
    """Install, compile and test every sample at its floor and at the latest resolution."""
    results = []
    for path in inventory():
        for resolution in ("floor", "latest"):
            with tempfile.TemporaryDirectory() as folder:
                results.append(check_sample(python, path, resolution, Path(folder)))
            print("{sample} {resolution}: {status} {packages}".format(
                status="PASS" if results[-1]["ok"] else "FAIL", **results[-1]), flush=True)
            if not results[-1]["ok"]:
                print(results[-1]["output"], flush=True)
    return results


def check_sample(python, path, resolution, folder):
    sample = path.rpartition("/")[0] or "."
    (folder / "constraints.txt").write_text(pins(read(path), resolution))
    exe = str(folder / "venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python"))
    pip = [exe, "-m", "pip", "--disable-pip-version-check"]
    record = {"sample": sample, "resolution": resolution, "ok": False, "packages": [], "output": ""}
    steps = {
        "venv": [python, "-m", "venv", str(folder / "venv")],
        "install": pip + ["install", "-q", "-r", path, "-c", str(folder / "constraints.txt")],
        "freeze": pip + ["freeze"],
        "dependency check": pip + ["check"],
        "compile": [exe, "-m", "compileall", "-q", sample],
        "test tools": pip + ["install", "-q", "pytest"],
        # pytest fails when nothing matches, so a sample without tests cannot pass.
        "tests": [exe, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests/test_daemon.py", "-k", sample],
    }
    for name, command in steps.items():
        result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                encoding="utf-8", errors="replace", timeout=600)
        if result.returncode:
            record.update(step=name, output="{} failed\n{}".format(name, result.stdout[-8000:]))
            return record
        if name == "freeze":
            record["packages"] = [line for line in result.stdout.splitlines() if "==" in line]
    return dict(record, ok=True)


def validate(python, base, label, destination):
    """Check the staged candidate (or PR head) and record which tree was tested."""
    tree = git("write-tree").strip()
    results = check_samples(python)
    after = {path: read(path) for path in inventory()}
    before = base_manifests(base, after)
    added, existing = regressions(python, before, after) if before != after else ([], [])
    if git("diff", "--name-only").strip():
        raise Blocked("Checks modified the candidate")
    passed = bool(results) and all(item["ok"] for item in results) and not added
    save(destination, {"label": label, "base": base, "tree": tree, "ok": passed,
                       "results": results, "regressions": added, "existing": existing})
    summarize("**{}** {}: {}/{} sample checks passed; {} added advisories".format(
        label, "PASS" if passed else "FAIL", sum(item["ok"] for item in results), len(results), len(added)))
    if not passed:
        raise Blocked("Validation failed. " + "; ".join(added))


def probe(plan_file, edits_file, destination):
    """Collect real failures and SDK sources for the repair agents. Failures are data here."""
    plan, edits = load(plan_file), load(edits_file)
    folder, results = Path(destination), []
    folder.mkdir(parents=True)
    if edits.get("round") and not edits["edits"]:
        save(folder / "diagnostics.json", {"failures": []})
        summarize("The dependency-only change already passed; nothing to repair.")
        return
    apply(plan, edits)
    for version in (PYTHONS[0], PYTHONS[-1]):
        results += [dict(item, python=version) for item in check_samples("python" + version)]
    failures = [item for item in results if not item["ok"]]
    for item in failures:
        if item["step"] not in ("compile", "tests"):
            raise Blocked("Source edits cannot fix this: {sample} on Python {python}, {output}".format(**item))
    save(folder / "diagnostics.json", {"failures": failures})
    if failures:
        for name in {update["name"] for update in plan["updates"]}:
            versions = {u[key] for u in plan["updates"] if u["name"] == name for key in ("from", "version")}
            versions |= {line.split("==")[1] for item in results for line in item["packages"]
                         if canonicalize_name(line.split("==")[0]) == name}
            for version in sorted(versions, key=Version):
                subprocess.run([sys.executable, "-m", "pip", "install", "-q", "--no-deps", "--no-compile",
                                "--only-binary=:all:", "--target", str(folder / "sdk" / (name + "-" + version)),
                                "{}=={}".format(name, version)], check=True)
    summarize("Probe on Python {} and {}: {} of {} checks failed.".format(
        PYTHONS[0], PYTHONS[-1], len(failures), len(results)))


if __name__ == "__main__":
    run({"validate": validate, "probe": probe})
