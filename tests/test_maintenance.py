"""Exercise the updater's decisions in real temporary Git repositories; only network access is faked."""
import io
import json
import subprocess

import pytest

from maintenance import agents, check, updater
from maintenance.updater import Blocked


MANIFEST = "sample/requirements.txt"
APP = "sample/app.py"
NO_EDITS = {"round": 0, "changes": [], "edits": []}


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    (root / "sample").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / MANIFEST).write_bytes(b"requests>=2,<3\nmsal>=1.28,<2  # keep\n")
    (root / APP).write_bytes(b"import msal\nprint('a')\nprint('b')\n")
    (root / "tests" / "test_daemon.py").write_bytes(b"pass\n")
    monkeypatch.chdir(root)
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output"))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    commit()
    return root


def commit():
    for command in (["init", "-q"], ["config", "core.autocrlf", "false"], ["add", "-A"],
                    ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "base"]):
        subprocess.run(["git"] + command, check=True)


def proposal(version="1.33.0"):
    return {"base": updater.git("rev-parse", "HEAD").strip(), "updates": [
        {"manifest": MANIFEST, "name": "msal", "from": "1.28", "version": version,
         "requirement": "msal>={},<2  # keep".format(version)}]}


@pytest.mark.parametrize("line,version,expected", [
    ("msal>=1.28,<2", "1.33.0", "msal>=1.33.0,<2"),
    ("msal==1.28.0", "1.33.0", "msal==1.33.0"),
    ("msal[broker] >= 1.28, < 2 ; python_version > '3'", "2.1.0",
     "msal[broker] >= 2.1.0, < 3 ; python_version > '3'")])
def test_raises_only_the_floor(line, version, expected):
    assert updater.raised(line, version) == expected


@pytest.mark.parametrize("path,text", [
    (MANIFEST, "msal>=1.28,!=1.30,<2\n"), (MANIFEST, "msal\n"), (MANIFEST, "msal-other>=1\n"),
    ("web/app.csproj", '<PackageReference Include="Microsoft.Identity.Web" Version="1.0" />'),
    ("pyproject.toml", 'dependencies = ["msal>=1.28"]')])
def test_unsupported_declarations_block(repo, path, text):
    (repo / path).parent.mkdir(exist_ok=True)
    (repo / path).write_text(text)
    subprocess.run(["git", "add", "-A"], check=True)
    with pytest.raises(Blocked):
        updater.inventory()


def test_release_selection(monkeypatch):
    def files(requires=">=3.7", yanked=False):
        return [{"yanked": yanked, "requires_python": requires}]

    feed = {"1.28.0": files(), "1.30.0": files(), "1.31.0": files(), "1.32.0": files(yanked=True),
            "1.33.0": files(), "1.34.0": files(), "1.35.0b1": files(), "1.40.0": files(">=3.10"),
            "1.41.0": files(None)}
    tags = ["1.28.0", "1.30.0", "1.31.0", "1.32.0", "v1.33.0", "1.35.0b1", "v1.40.0", "1.41.0", "nightly"]
    monkeypatch.setattr(updater, "urlopen", lambda *a, **k: io.StringIO(json.dumps({"releases": feed})))
    monkeypatch.setattr(updater, "gh", lambda endpoint, pages=False: [
        {"tag_name": tag, "draft": False, "prerelease": False, "body": tag, "html_url": tag} for tag in tags
    ] if pages else {"sha": endpoint.rsplit("/", 1)[1]})
    result = updater.releases("msal", "1.28")
    assert [(r["version"], r["commit"]) for r in result["eligible"]] == [
        ("1.33.0", "v1.33.0"), ("1.31.0", "1.31.0")]
    assert [r["version"] for r in result["withheld"]] == ["1.41.0", "1.40.0", "1.34.0"]
    assert updater.releases("msal", "1.33.0")["eligible"] == []


def test_apply_is_exact_and_limited_to_the_sample(repo):
    edits = {"edits": [{"path": APP, "before": "print('a')", "after": "print('c')"}]}
    plan = proposal()
    tree = updater.apply(plan, edits)
    assert (repo / MANIFEST).read_bytes() == b"requests>=2,<3\nmsal>=1.33.0,<2  # keep\n"
    assert (repo / APP).read_bytes() == b"import msal\nprint('c')\nprint('b')\n"
    subprocess.run(["git", "reset", "-q", "--hard"], check=True)
    assert updater.apply(plan, edits) == tree
    with pytest.raises(Blocked, match="clean checkout"):
        updater.apply(plan, edits)


@pytest.mark.parametrize("edits", [
    [{"path": "tests/test_daemon.py", "before": "pass", "after": "1"}],
    [{"path": "sample/new.py", "before": "", "after": "1"}],
    [{"path": APP, "before": "print(", "after": "x("}],
    [{"path": APP, "before": "print('a')", "after": "print("}],
    [{"path": APP, "before": "'a')\nprint", "after": "'a')\nx"}, {"path": APP, "before": "print('b')", "after": "1"}]])
def test_invalid_edits_block(repo, edits):
    with pytest.raises(Blocked):
        updater.apply(proposal(), {"edits": edits})


@pytest.mark.parametrize("version,requirement", [
    ("1.27.0", "msal>=1.27.0,<2  # keep"), ("1.33.0", "msal>=1.33.0")])
def test_downgrade_or_rewritten_requirement_blocks(repo, version, requirement):
    plan = proposal(version)
    plan["updates"][0]["requirement"] = requirement
    with pytest.raises(Blocked, match="does not match"):
        updater.apply(plan, NO_EDITS)


@pytest.mark.parametrize("damage", [
    None, {"tree": "other"}, {"ok": False}, {"results": []}, "missing"])
def test_publisher_needs_every_runtime_on_the_same_tree(tmp_path, damage):
    for index, row in enumerate(updater.CONFIG["matrix"]):
        record = {"label": "{python}-{os}".format(**row), "base": "b", "tree": "t", "ok": True, "results": [1]}
        if index == 0 and damage == "missing":
            continue
        folder = tmp_path / str(index)
        folder.mkdir()
        updater.save(folder / "results.json", dict(record, **(damage or {}) if index == 0 else record))
    if damage is None:
        assert len(updater.verify_results(tmp_path, "b", "t")) == len(updater.CONFIG["matrix"])
    else:
        with pytest.raises(Blocked):
            updater.verify_results(tmp_path, "b", "t")


def test_advisories_compare_with_base_and_reject_missing_data(monkeypatch):
    monkeypatch.setattr(check, "resolve", lambda python, text, resolution: (("msal", text),))
    monkeypatch.setattr(check, "advisories", lambda packages: frozenset(
        {"old": {("msal", "A")}, "same": {("msal", "A")}, "worse": {("msal", "A"), ("msal", "B")}}[packages[0][1]]))
    assert check.regressions("python", {"r": "old"}, {"r": "same"}) == ([], [])
    assert check.regressions("python", {"r": "old"}, {"r": "worse"}) == (["r floor: msal B", "r latest: msal B"], [])
    monkeypatch.undo()
    for stdout in ("", '{"dependencies": []}', '{"dependencies": [{"name": "msal", "skip_reason": "x"}]}'):
        check.advisories.cache_clear()
        monkeypatch.setattr(check.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 1, stdout, "down"))
        with pytest.raises(Blocked, match="Advisory data"):
            check.advisories((("msal", "1.33.0"),))


@pytest.mark.parametrize("before,after,added,existing", [
    ({"floor": "", "latest": "X"}, {"floor": "X", "latest": "X"}, [], ["r floor: pkg X"]),
    ({"floor": "X", "latest": ""}, {"floor": "", "latest": "X"}, ["r latest: pkg X"], []),
    ({"floor": "", "latest": "X"}, {"floor": "Y", "latest": "X"}, ["r floor: pkg Y"], [])])
def test_only_what_a_normal_base_install_already_has_is_excused(monkeypatch, before, after, added, existing):
    monkeypatch.setattr(check, "resolve", lambda python, text, resolution: text[resolution])
    monkeypatch.setattr(check, "advisories", lambda packages: frozenset(("pkg", item) for item in packages))
    assert check.regressions("python", {"r": before}, {"r": after}) == (added, existing)


@pytest.fixture
def planner(repo, tmp_path, monkeypatch):
    """Run the real planning flow with a scripted agent, release feed, PR list and audit."""
    state = {"asked": [], "overlap": None, "regressions": [[], []], "versions": ["1.33.0", "1.32.0"]}
    monkeypatch.setattr(agents, "gh", lambda *a, **k: {"private": False, "default_branch": "main"})
    monkeypatch.setattr(agents, "overlap", lambda *a: state["overlap"])
    monkeypatch.setattr(agents, "install_cli", lambda folder: "copilot")
    monkeypatch.setattr(agents, "PYTHONS", ["3.12"])
    monkeypatch.setattr(agents, "releases", lambda *a: {
        "eligible": [{"version": v} for v in state["versions"]], "withheld": []})
    monkeypatch.setattr(agents, "regressions", lambda *a: (state["regressions"].pop(0), []))

    def cli(command, cwd, **kwargs):
        with open(cwd + "/releases.json") as file:
            version = json.load(file)["msal"]["eligible"][0]["version"]
        state["asked"].append(version)
        answer = {"reason": "why", "updates": [
            {"manifest": MANIFEST, "name": "msal", "requirement": "msal>={},<2  # keep".format(version)}]}
        if state.pop("bad_first_answer", False):
            answer["updates"][0]["requirement"] = "msal>=1.40.0"
        return subprocess.CompletedProcess(command, 0, "Here it is:\n" + json.dumps(answer), None)

    def start():
        agents.plan(tmp_path / "plan.json")
        return updater.load(tmp_path / "plan.json")

    run_real = subprocess.run
    monkeypatch.setattr(agents.subprocess, "run", lambda command, **k: (
        cli(command, **k) if command[0] == "copilot" else run_real(command, **k)))
    state["start"] = start
    return state


def test_planner_corrects_a_proposal_outside_policy(planner):
    planner["bad_first_answer"] = True
    plan = planner["start"]()
    assert plan["status"] == "update" and plan["updates"][0]["version"] == "1.33.0"
    assert planner["asked"] == ["1.33.0", "1.33.0"]


@pytest.mark.parametrize("change", [{"overlap": 7}, {"versions": []}])
def test_overlap_or_current_skips_without_ai(planner, change):
    planner.update(change)
    assert planner["start"]()["status"] == "skip"
    assert planner["asked"] == []


def test_new_advisory_tries_exactly_one_earlier_upgrade(planner):
    planner["regressions"] = [["new advisory"], []]
    plan = planner["start"]()
    assert plan["updates"][0]["version"] == "1.32.0" and plan["rejected"] == ["new advisory"]
    planner["regressions"] = [["new advisory"], ["another"]]
    with pytest.raises(Blocked, match="another"):
        planner["start"]()


def test_repair_keeps_passing_edits_and_rejects_unplanned_files(repo, tmp_path, monkeypatch):
    answers = []
    monkeypatch.setattr(agents, "install_cli", lambda folder: "copilot")
    monkeypatch.setattr(agents, "ask", lambda cli, context, role, task, accept: (
        accept(answers[0]), answers.pop(0))[1])
    probe, out = tmp_path / "probe", tmp_path / "edits.json"
    probe.mkdir()
    updater.save(tmp_path / "plan.json", dict(proposal(), evidence={}))
    updater.save(tmp_path / "previous.json", NO_EDITS)

    def repair(failures):
        updater.save(probe / "diagnostics.json", {"failures": failures})
        agents.repair(tmp_path / "plan.json", probe, tmp_path / "previous.json", out)
        return updater.load(out)

    assert repair([]) == dict(NO_EDITS, round=1)
    edit = {"path": APP, "before": "print('a')", "after": "print('c')"}
    answers[:] = [{"changes": [{"path": APP, "reason": "r"}]}, {"edits": [edit]}]
    assert repair(["failed"]) == {"round": 1, "changes": [{"path": APP, "reason": "r"}], "edits": [edit]}
    answers[:] = [{"changes": [{"path": "tests/test_daemon.py", "reason": "r"}]}]
    with pytest.raises(Blocked, match="production file"):
        repair(["failed"])


@pytest.mark.parametrize("step", ["install", "tests"])
def test_probe_gives_agents_only_failures_source_can_fix(repo, tmp_path, monkeypatch, step):
    failure = {"sample": "sample", "ok": False, "step": step, "packages": [], "output": "broken"}
    monkeypatch.setattr(check, "check_samples", lambda python: [failure])
    updater.save(tmp_path / "plan.json", dict(proposal(), updates=[]))
    updater.save(tmp_path / "edits.json", NO_EDITS)

    def probe():
        check.probe(tmp_path / "plan.json", tmp_path / "edits.json", tmp_path / "probe")

    if step == "install":
        with pytest.raises(Blocked, match="cannot fix"):
            probe()
    else:
        probe()
        assert len(updater.load(tmp_path / "probe" / "diagnostics.json")["failures"]) == 2
