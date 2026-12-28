"""Contracts for path-routed CI workflows.

PyYAML follows YAML 1.1 and may parse the unquoted GitHub Actions ``on`` key
as boolean ``True``.  The loader below normalizes that quirk before assertions.
"""

import os
from pathlib import Path
import re
import subprocess

import pytest

yaml = pytest.importorskip(
    "yaml",
    reason="CI workflow contracts run where the YAML test dependency is installed",
)


ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
BROWSER_ACTION = ".github/actions/browser-test-env/action.yml"


def load_workflow(name):
    workflow = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    if "on" not in workflow and True in workflow:
        workflow["on"] = workflow.pop(True)
    return workflow


def parsed_filters(workflow):
    filter_step = next(
        step for step in workflow["jobs"]["changes"]["steps"]
        if step.get("id") == "filter"
    )
    return yaml.safe_load(filter_step["with"]["filters"]), filter_step


def compact(expression):
    return re.sub(r"\s+", " ", expression).strip()


def test_browser_lanes_share_one_path_list():
    """The browser lanes differ only in the workflow files they add to one path list."""
    full_e2e = parsed_filters(load_workflow("full-e2e.yml"))[0]
    shared = full_e2e["browser"][:-1]
    assert BROWSER_ACTION.replace("action.yml", "**") in shared
    assert full_e2e == {"browser": shared + [".github/workflows/full-e2e.yml"]}
    assert parsed_filters(load_workflow("test.yml"))[0]["browser"] == shared + [
        ".github/workflows/full-e2e.yml", ".github/workflows/test.yml",
    ]
    assert load_workflow("visual-review.yml")["on"]["pull_request"]["paths"] == shared + [
        "scripts/visual_review.py", ".github/workflows/visual-review.yml",
    ]


def test_full_e2e_detector_concurrency_and_summary_contract():
    workflow = load_workflow("full-e2e.yml")
    filter_step = parsed_filters(workflow)[1]

    assert re.fullmatch(r"dorny/paths-filter@[0-9a-f]{40}", filter_step["uses"])
    assert workflow["concurrency"]["group"] == (
        "full-e2e-${{ github.event.pull_request.number || github.run_id }}"
    )
    cancel_in_progress = compact(workflow["concurrency"]["cancel-in-progress"])
    assert cancel_in_progress == compact("""
        ${{
          github.event_name == 'pull_request' &&
          (
            github.event.action != 'labeled' ||
            github.event.label.name == 'full-e2e'
          )
        }}
    """)
    assert workflow["jobs"]["full-e2e"]["name"] == "full-e2e"
    assert workflow["jobs"]["full-e2e"]["permissions"] == {
        "contents": "read",
        "checks": "read",
    }

    required = compact(workflow["jobs"]["full-e2e"]["env"]["E2E_REQUIRED"])
    expected = compact("""
        ${{
          github.event_name == 'schedule' ||
          github.event_name == 'workflow_dispatch' ||
          (
            github.event_name == 'pull_request' &&
            (
              (github.event.action == 'labeled' && github.event.label.name == 'full-e2e') ||
              (
                github.event.action != 'labeled' &&
                (
                  contains(github.event.pull_request.labels.*.name, 'full-e2e') ||
                  needs.changes.outputs.browser == 'true'
                )
              )
            )
          )
        }}
    """)
    assert required == expected

    shard_if = compact(workflow["jobs"]["e2e-shards"]["if"])
    required_body = required.removeprefix("${{ ").removesuffix(" }}")
    assert "always() && !cancelled()" in shard_if
    assert "needs.changes.result == 'success'" in shard_if
    assert required_body in shard_if
    preserve = next(
        step for step in workflow["jobs"]["full-e2e"]["steps"]
        if step["name"] == "Preserve prior browser gate on unrelated labels"
    )
    preserve_if = compact(preserve["if"])
    assert "github.event.action == 'labeled'" in preserve_if
    assert "github.event.label.name != 'full-e2e'" in preserve_if
    assert re.fullmatch(r"actions/github-script@[0-9a-f]{40}", preserve["uses"])
    preserve_script = preserve["with"]["script"]
    for contract in (
        "check_name: 'full-e2e'",
        "filter: 'all'",
        "run.status === 'completed'",
        "run.app?.slug === 'github-actions'",
        "if (!previous)",
        "previous.conclusion !== 'success'",
        "core.setFailed",
    ):
        assert contract in preserve_script


def test_docker_paths_tags_manual_and_concurrency_contract():
    workflow = load_workflow("docker.yml")
    triggers = workflow["on"]

    assert triggers["push"]["branches"] == ["main"]
    assert triggers["push"]["tags"] == ["v*"]
    image_inputs = {"app/**", "tools/**", "requirements.txt", "Dockerfile", ".dockerignore", "entrypoint.sh"}
    assert image_inputs | {".github/workflows/docker.yml"} <= set(triggers["push"]["paths"])
    assert triggers["workflow_dispatch"] is None
    assert workflow["concurrency"] == {
        "group": "docker-${{ github.ref }}",
        "cancel-in-progress": "${{ github.ref == 'refs/heads/main' }}",
    }
    metadata = next(
        step["with"]
        for step in workflow["jobs"]["build-and-push"]["steps"]
        if step.get("id") == "meta"
    )
    metadata_tags = metadata["tags"]
    # The action's own default would add :latest to every tag build.
    assert metadata["flavor"] == "latest=false"
    assert (
        "type=raw,value=latest,enable=${{ github.ref == 'refs/heads/main'"
        " || steps.release.outputs.main_tip == 'true' }}"
    ) in metadata_tags
    assert "type=ref,event=tag" in metadata_tags
    assert "type=sha,enable=${{ github.event_name == 'workflow_dispatch'" in metadata_tags
    assert "type=raw,value=stable,enable=${{ steps.release.outputs.newest == 'true' }}" in metadata_tags


def test_docker_stable_tag_follows_only_the_newest_release():
    steps = load_workflow("docker.yml")["jobs"]["build-and-push"]["steps"]
    ids = [step.get("id") for step in steps]
    checkout = next(step for step in steps if step.get("name") == "Checkout")
    release = next(step for step in steps if step.get("id") == "release")

    assert checkout["with"]["fetch-depth"] == 0
    assert ids.index("release") < ids.index("meta")
    assert 'if [[ "$GITHUB_REF" == refs/tags/v* ]]; then' in release["run"]
    assert "git tag --list 'v*' --sort=-v:refname | head -n 1" in release["run"]
    assert 'echo "newest=$newest" >> "$GITHUB_OUTPUT"' in release["run"]


@pytest.mark.skipif(os.name == "nt", reason="The workflow step runs in bash on Linux")
def test_release_builds_only_move_tags_they_are_current_for(tmp_path):
    """Rebuilding an older release must not move :latest or :stable back."""
    steps = load_workflow("docker.yml")["jobs"]["build-and-push"]["steps"]
    script = next(step["run"] for step in steps if step.get("id") == "release")
    origin, clone = tmp_path / "origin", tmp_path / "clone"

    def git(*args, cwd=origin):
        identity = ("-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false")
        subprocess.run(["git", *identity, *args], cwd=cwd, check=True, capture_output=True)

    def outputs(ref):
        output = tmp_path / "output"
        output.write_text("")
        git("checkout", "-q", ref.removeprefix("refs/tags/").replace("refs/heads/main", "origin/main"), cwd=clone)
        environment = {**os.environ, "GITHUB_REF": ref, "GITHUB_OUTPUT": str(output)}
        subprocess.run(["bash", "-e", "-c", script], cwd=clone, env=environment, check=True)
        return dict(line.split("=") for line in output.read_text().splitlines())

    origin.mkdir()
    git("init", "-q", "-b", "main")
    for tag in ("v2026-01-01.1", "v2026-01-02.1"):
        git("commit", "-q", "--allow-empty", "-m", tag)
        git("tag", tag)
    git("clone", "-q", str(origin), str(clone), cwd=tmp_path)

    assert outputs("refs/tags/v2026-01-02.1") == {"newest": "true", "main_tip": "true"}
    assert outputs("refs/tags/v2026-01-01.1") == {"newest": "false", "main_tip": "false"}
    assert outputs("refs/heads/main") == {"newest": "false", "main_tip": "false"}

    # main moves on while the release is still building
    git("commit", "-q", "--allow-empty", "-m", "next")
    assert outputs("refs/tags/v2026-01-02.1") == {"newest": "true", "main_tip": "false"}


def test_test_workflow_detector_schedule_and_output_contracts():
    workflow = load_workflow("test.yml")
    triggers = workflow["on"]
    filters, filter_step = parsed_filters(workflow)

    assert triggers["schedule"] == [{"cron": "23 4 * * 1"}]
    assert "paths-ignore" not in triggers["push"]
    assert "paths-ignore" not in triggers["pull_request"]
    assert workflow["jobs"]["changes"]["if"] == "github.event_name != 'schedule'"
    assert workflow["jobs"]["changes"]["permissions"] == {
        "contents": "read",
        "pull-requests": "read",
    }
    assert workflow["jobs"]["changes"]["outputs"] == {
        name: f"${{{{ steps.filter.outputs.{name} }}}}" for name in filters
    }
    assert re.fullmatch(r"dorny/paths-filter@[0-9a-f]{40}", filter_step["uses"])
    assert filter_step["with"]["predicate-quantifier"] == "some-with-excludes"

    docs_run = next(
        step["run"] for step in workflow["jobs"]["docs"]["steps"]
        if step["name"] == "Run documentation contract tests"
    )
    for test_file in (
        "tests/test_public_launch_surface.py",
        "tests/test_defensive_review_docs.py",
        "tests/test_windows_packaging.py",
        "tests/test_wiki_docs.py",
    ):
        assert test_file in docs_run


def _glob_regex(pattern):
    """paths-filter style glob: ``**`` spans directories, ``*`` stays inside one."""
    parts = re.split(r"(\*\*/?|\*)", pattern)
    regex = "".join(
        ".*" if part.startswith("**") else "[^/]*" if part == "*" else re.escape(part)
        for part in parts
    )
    return re.compile(regex + r"(/.*)?$")


def test_js_lane_runs_for_every_file_the_js_suite_reads():
    """A change to a module script or template the JS suite loads must start that suite."""
    patterns = [_glob_regex(pattern) for pattern in parsed_filters(load_workflow("test.yml"))[0]["js"]]
    read_paths = set()
    for test_file in sorted((ROOT / "tests" / "js").glob("*.js")):
        read_paths.update(re.findall(r"['\"`]((?:app|scripts)/[^'\"`$]+)['\"`]", test_file.read_text(encoding="utf-8")))
    assert read_paths
    # Directory references ("app/static/js") stand for the files inside them.
    uncovered = sorted(
        path for path in read_paths
        if not any(regex.match(path) or regex.match(path.rstrip("/") + "/file") for regex in patterns)
    )
    assert uncovered == []


def test_docs_job_reads_the_published_wiki_and_other_lanes_deselect_it():
    workflow = load_workflow("test.yml")
    docs = workflow["jobs"]["docs"]
    clone = next(step for step in docs["steps"] if step["name"] == "Check out the published Wiki")
    run = next(step for step in docs["steps"] if step["name"] == "Run documentation contract tests")

    assert "git clone --depth 1 https://github.com/itsDNNS/docsight.wiki.git" in clone["run"]
    assert '"$RUNNER_TEMP/docsight.wiki"' in clone["run"]
    assert run["env"]["DOCSIGHT_WIKI_DIR"] == "${{ runner.temp }}/docsight.wiki"
    assert docs["steps"].index(clone) < docs["steps"].index(run)
    assert "github.event_name == 'schedule'" in compact(docs["if"])
    assert '-m "not wiki"' in _run_step("test", "Run tests")["run"]
    assert '-m "not linux_only and not wiki"' in _run_step("test-windows", "Run portable Windows tests")["run"]
    markers = (ROOT / "pytest.ini").read_text(encoding="utf-8")
    assert "    wiki: " in markers


def test_test_workflow_jobs_are_routed_through_the_detector():
    jobs = load_workflow("test.yml")["jobs"]
    routes = {
        "docs": "docs",
        "test": "python",
        "test-windows": "python",
        "mobile-e2e": "browser",
        "test-js": "js",
        "locks": "locks",
    }

    for job_name, output in routes.items():
        condition = compact(jobs[job_name]["if"])
        assert jobs[job_name]["needs"] == "changes"
        assert condition.startswith("always() && !cancelled() &&")
        assert "needs.changes.result == 'success'" in condition
        assert f"needs.changes.outputs.{output} == 'true'" in condition

    audit_if = compact(jobs["audit"]["if"])
    assert jobs["audit"]["needs"] == "changes"
    assert audit_if.startswith("always() && !cancelled() &&")
    assert "github.event_name == 'schedule'" in audit_if
    assert "needs.changes.result == 'success'" in audit_if
    assert "needs.changes.outputs.deps == 'true'" in audit_if


def test_tests_summary_is_always_present_and_fails_closed():
    summary = load_workflow("test.yml")["jobs"]["tests-summary"]
    assert summary["name"] == "tests-summary"
    assert set(summary["needs"]) == {
        "changes",
        "docs",
        "test",
        "test-windows",
        "mobile-e2e",
        "test-js",
        "audit",
        "locks",
    }
    assert summary["if"] == "always()"

    step = summary["steps"][0]
    script = step["run"]
    assert set(step["env"]) == {
        "EVENT_NAME",
        "CHANGES_RESULT",
        "DOCS_CHANGED",
        "PYTHON_CHANGED",
        "BROWSER_CHANGED",
        "JS_CHANGED",
        "DEPS_CHANGED",
        "LOCKS_CHANGED",
        "DOCS_RESULT",
        "PYTHON_RESULT",
        "WINDOWS_RESULT",
        "BROWSER_RESULT",
        "JS_RESULT",
        "DEPS_RESULT",
        "LOCKS_RESULT",
    }
    assert 'result in {"failure", "cancelled"}' in script
    assert 'event_name == "schedule"' in script
    assert 'routes["deps"][1] != "success"' in script
    assert 'changes_result != "success"' in script
    # The Windows suite runs for Python changes, so those require it as well.
    assert '"windows": (os.environ["PYTHON_CHANGED"], os.environ["WINDOWS_RESULT"])' in script
    assert 'changed not in {"true", "false"}' in script
    assert 'changed == "true" and result != "success"' in script


def test_visual_review_is_read_only_and_informational():
    workflow = load_workflow("visual-review.yml")
    assert workflow["permissions"] == {"contents": "read"}
    job = workflow["jobs"]["visual-review"]
    assert "permissions" not in job and "continue-on-error" not in job
    steps = {step["name"]: step for step in job["steps"]}
    # Both builds get the same demo data and the same browser clock.
    start = steps["Start both builds with the same demo data"]["run"]
    assert "DOCSIGHT_DEMO_SEED=7" in start and 'DOCSIGHT_DEMO_NOW="$now"' in start
    # No live poll may land between the base and the pull request capture.
    assert "POLL_INTERVAL=86400" in start
    # Both builds sit behind the login page, which the review captures before signing in.
    assert re.search(r'ADMIN_PASSWORD=.\$REVIEW_PASSWORD\b', start)
    capture = steps["Capture the base and the pull request"]["run"]
    assert capture.count('--password "$REVIEW_PASSWORD"') == 2
    assert steps["Check out the base"]["with"]["ref"] == "${{ github.event.pull_request.base.sha || github.sha }}"
    assert steps["Upload screenshots and differences"]["if"] == "always()"


def _steps(path):
    document = yaml.safe_load((ROOT / path).read_text(encoding="utf-8"))
    if "runs" in document:
        return document["runs"]["steps"]
    return [step for job in document["jobs"].values() for step in job.get("steps", [])]


@pytest.mark.parametrize("path", [
    *(f".github/workflows/{name}" for name in ("full-e2e.yml", "docker.yml", "test.yml", "visual-review.yml")),
    BROWSER_ACTION,
])
def test_changed_workflows_keep_every_action_sha_pinned(path):
    uses = [step["uses"] for step in _steps(path) if "uses" in step]
    assert uses
    assert all(re.fullmatch(r"\./.+|[^@]+@[0-9a-f]{40}", action) for action in uses)


def test_browser_jobs_install_chromium_from_the_cache():
    """A slow Ubuntu mirror must not decide how long a browser job takes."""
    setups, runs = {}, []
    for name in ("full-e2e.yml", "test.yml", "visual-review.yml"):
        for job_id, job in load_workflow(name)["jobs"].items():
            for step in job["steps"]:
                runs.append(step.get("run", ""))
                if step.get("uses", "").endswith("/browser-test-env"):
                    setups[job_id] = (step["uses"], step.get("with"))
    assert setups == {
        "e2e-shards": ("./.github/actions/browser-test-env", None),
        "mobile-e2e": ("./.github/actions/browser-test-env", None),
        "visual-review": ("./head/.github/actions/browser-test-env", {"root": "head"}),
    }
    assert not any("playwright install" in run or "install_playwright_chromium" in run for run in runs)

    # mobile-e2e and e2e-shards rely on the default checkout root.
    assert yaml.safe_load((ROOT / BROWSER_ACTION).read_text(encoding="utf-8"))["inputs"]["root"]["default"] == "."
    python, runner_image, cache, install = _steps(BROWSER_ACTION)
    assert python["uses"].startswith("actions/setup-python@")
    assert "${{ inputs.root }}/requirements-test.txt" in python["with"]["cache-dependency-path"]
    assert runner_image["id"] == "runner-image"
    assert cache["uses"].startswith("actions/cache@")
    assert "~/.cache/ms-playwright" in cache["with"]["path"]
    assert "~/.cache/playwright-apt" in cache["with"]["path"]
    assert "steps.runner-image.outputs.version" in cache["with"]["key"]
    assert install["working-directory"] == "${{ inputs.root }}"
    assert "bash scripts/install_playwright_chromium.sh" in install["run"]
    # A Playwright bump that misses the cache key would restore the old browser.
    version = re.search(r" playwright==(\S+)", install["run"]).group(1)
    assert cache["with"]["key"].startswith(f"playwright-chromium-{version}-")


def test_the_chromium_install_script_caches_the_apt_archives_and_lists():
    script = (ROOT / "scripts" / "install_playwright_chromium.sh").read_text(encoding="utf-8")
    assert "Dir::Cache::Archives" in script and "Dir::State::Lists" in script
    assert 'archives="$cache/archives"' in script and 'lists="$cache/lists"' in script
    assert 'sudo chown -R "$(id -u):$(id -g)" "$cache"' in script


def test_a_warm_cache_installs_chromium_without_asking_a_mirror():
    script = (ROOT / "scripts" / "install_playwright_chromium.sh").read_text(encoding="utf-8")
    browser = script.index("python -m playwright install chromium")
    offline = script.index("apt-get install -y --no-install-recommends --no-download $packages")
    fallback = script.index("until install_from_mirror; do")
    assert browser < offline < fallback
    # Only the mirror fallback refreshes the package lists.
    mirror = script[script.index("install_from_mirror() {"):script.index("\n}\n", script.index("install_from_mirror() {"))]
    commands = "\n".join(line for line in script.splitlines() if not line.lstrip().startswith("#"))
    assert commands.count("apt-get update") == 1 and "apt-get update" in mirror
    assert "--with-deps" not in commands


def test_a_stalled_mirror_install_is_killed_and_retried():
    script = (ROOT / "scripts" / "install_playwright_chromium.sh").read_text(encoding="utf-8")
    assert "sudo timeout --kill-after=10 300 apt-get update" in script
    assert "sudo timeout --kill-after=10 600 apt-get install -y --no-install-recommends $packages" in script
    assert 'if [ "$attempt" -ge 3 ]; then' in script


def test_the_chromium_install_script_does_not_wait_on_a_silent_mirror():
    script = (ROOT / "scripts" / "install_playwright_chromium.sh").read_text(encoding="utf-8")
    config = script.index("80docsight-network")
    assert config < script.index("until install_from_mirror; do")
    for setting in ('Acquire::http::Timeout "30";', 'Acquire::https::Timeout "30";', 'Acquire::Retries "3";'):
        assert setting in script, setting


@pytest.mark.parametrize("workflow", ["test.yml", "full-e2e.yml", "visual-review.yml"])
def test_every_job_has_a_time_limit(workflow):
    """Without one, a hung step holds a runner for GitHub's six-hour maximum."""
    jobs = load_workflow(workflow)["jobs"]
    missing = [name for name, job in jobs.items() if "timeout-minutes" not in job]
    assert missing == []


def _run_step(job, name):
    return next(step for step in load_workflow("test.yml")["jobs"][job]["steps"] if step["name"] == name)


def test_workflows_are_linted_with_a_pinned_checksummed_actionlint():
    step = _run_step("test", "Lint workflows with actionlint")
    assert re.fullmatch(r"\d+\.\d+\.\d+", step["env"]["ACTIONLINT_VERSION"])
    assert re.fullmatch(r"[0-9a-f]{64}", step["env"]["ACTIONLINT_SHA256"])
    assert "sha256sum --check --strict" in step["run"]
    steps = [s["name"] for s in load_workflow("test.yml")["jobs"]["test"]["steps"]]
    assert steps.index("Lint workflows with actionlint") < steps.index("Run tests")


def test_linux_suite_runs_in_parallel_with_hash_locked_xdist():
    assert "-n auto" in _run_step("test", "Run tests")["run"]
    assert "pytest-xdist" in (ROOT / "requirements-test.in").read_text(encoding="utf-8").split()
    assert "pytest-xdist==" in (ROOT / "requirements-test.txt").read_text(encoding="utf-8")


def test_windows_lane_runs_the_full_portable_suite_in_parallel():
    assert load_workflow("test.yml")["jobs"]["test-windows"]["timeout-minutes"] == 20
    run = _run_step("test-windows", "Run portable Windows tests")["run"]
    assert "-n auto" in run
    assert '-m "not linux_only and not wiki"' in run
    windows_tests = ROOT / "packaging" / "windows"
    assert "pytest-xdist" in (windows_tests / "requirements-test-windows.in").read_text(encoding="utf-8").split()
    assert "pytest-xdist==" in (windows_tests / "requirements-test-windows.txt").read_text(encoding="utf-8")


def test_windows_lane_keeps_test_temp_files_off_the_slow_system_drive():
    env = _run_step("test-windows", "Run portable Windows tests")["env"]
    assert env["TEMP"] == "${{ runner.temp }}"
    assert env["TMP"] == "${{ runner.temp }}"


def test_linux_jobs_and_locks_use_the_python_the_docker_image_ships():
    """Dependabot moves the image's Python; locks and Linux CI must follow, or the shipped version goes untested."""
    images = set(re.findall(r"^FROM python:(\d+\.\d+)", (ROOT / "Dockerfile").read_text(encoding="utf-8"), re.M))
    versions = {name: re.search(r"--python-version (\S+)", (ROOT / name).read_text(encoding="utf-8"))[1]
                for name in ("requirements.txt", "requirements-test.txt")}
    for path in sorted(WORKFLOWS.glob("*.yml")):
        for job_id, job in load_workflow(path.name)["jobs"].items():
            if "windows" in str(job.get("runs-on", "")):
                continue
            for index, step in enumerate(job.get("steps", [])):
                if "python-version" in step.get("with", {}):
                    versions[f"{path.name}:{job_id}:{index}"] = step["with"]["python-version"]
    for index, step in enumerate(yaml.safe_load((ROOT / BROWSER_ACTION).read_text(encoding="utf-8"))["runs"]["steps"]):
        if "python-version" in step.get("with", {}):
            versions[f"{BROWSER_ACTION}:{index}"] = step["with"]["python-version"]

    assert len(images) == 1 and any(":" in key for key in versions)
    assert versions == dict.fromkeys(versions, images.pop())


def test_docker_image_is_started_before_it_is_pushed():
    names = [step.get("name", "") for step in load_workflow("docker.yml")["jobs"]["build-and-push"]["steps"]]
    assert names.index("Start the image and wait for its health check") < names.index("Build and push")
