"""The quality gates must be able to fail — and to pass.

Both halves of #1416: a CI step that backgrounds its gates and then bare-`wait`s always exits 0,
and a gate function whose first failing command is masked by a later passing one. Plus the
opposite failure: a gate that cannot reach its tools fails every build without ever running them.
"""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
GATES = REPO_ROOT / "scripts" / "gates.sh"
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
DEPENDABOT = REPO_ROOT / ".github" / "dependabot.yml"

BACKGROUNDED = re.compile(r"(?<![&>])&(?![&>])")
UV_SYNC = re.compile(r"uv sync[^\n&|;]*")
BARE_WAIT = re.compile(r"(?:^|[;&|]|\bthen\b|\bdo\b)\s*wait\s*(?:$|[;&|\n])", re.MULTILINE)
# An ``/api`` path as a URL, not as a repository path: ``backend/api.py`` is prose a workflow may
# name, and ``api.github.com`` has no leading slash.
API_ROUTE = re.compile(r"""/api(?:/|(?=["'\s]|$))""")
# ``ntfy.sh`` used as a URL without ``https://`` in front of it. curl guesses ``http`` for a bare
# host, and the topic name is the channel's whole credential.
PLAINTEXT_NTFY = re.compile(r"""(?<!https://)\bntfy\.sh/""")
PINNED_ACTION = re.compile(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}")
NPX_PACKAGE = re.compile(r"\bnpx\s+(?:-\S+\s+)*(\S+)")
EXACT_VERSION = re.compile(r".@\d+\.\d+\.\d+$")
DIGEST_PINNED = re.compile(r"\S+@sha256:[0-9a-f]{64}")
RELI_IMAGE = "ghcr.io/alexsiri7/reli"
FRONTEND_AUDITS = ("npm audit --omit=dev", "python3 ../scripts/npm_audit.py")
PUBLISH_ONLY = "github.event_name == 'push' && github.ref == 'refs/heads/main'"

# What `gates.sh` needs on PATH before it reaches a stage. Every venv tool goes through
# `uv run`, because CI never activates the venv.
SANDBOX_TOOLS = ("bash", "git")


def _sandbox_bin(tmp_path: Path, failing_invocation: str) -> Path:
    """A PATH holding only the gate's genuine externals plus a stub `uv`.

    `ruff` and `mypy` are unreachable here, exactly as on CI's PATH, so a gate that stopped routing
    them through `uv run` would fail the passing case with command-not-found. The stub fails any
    `uv` call whose arguments start with `failing_invocation`.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in SANDBOX_TOOLS:
        real = shutil.which(tool)
        assert real, f"{tool} is not installed; the gate needs it"
        (bin_dir / tool).symlink_to(real)
    for venv_tool in ("ruff", "mypy"):
        assert shutil.which(venv_tool, path=str(bin_dir)) is None
    stub = bin_dir / "uv"
    stub.write_text(f'#!/usr/bin/env bash\ncase "$*" in "{failing_invocation}"*) exit 1 ;; esac\nexit 0\n')
    stub.chmod(0o755)
    return bin_dir


def _run_gate(bin_dir: Path, stage: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [str(bin_dir / "bash"), str(GATES), stage],
        cwd=REPO_ROOT,
        env={**os.environ, "PATH": str(bin_dir)},
        capture_output=True,
        text=True,
        timeout=60,
    )


@pytest.mark.parametrize(
    ("stage", "failing_invocation"),
    [
        ("lint", "run ruff check"),
        ("lint", "run ruff format"),
        ("typecheck", "run mypy"),
    ],
)
def test_gate_fails_when_any_tool_invocation_fails(tmp_path, stage, failing_invocation):
    result = _run_gate(_sandbox_bin(tmp_path, failing_invocation), stage)

    assert result.returncode != 0, f"`uv {failing_invocation}` failed but the gate reported {result.stdout}"
    assert f"FAILED: {stage}" in result.stdout


@pytest.mark.parametrize("stage", ["lint", "typecheck"])
def test_gate_passes_when_its_tools_succeed(tmp_path, stage):
    """Guards the other direction: a gate that cannot find its tools fails every build."""
    result = _run_gate(_sandbox_bin(tmp_path, failing_invocation="never-an-invocation"), stage)

    assert result.returncode == 0, result.stderr
    assert f"PASSED: {stage}" in result.stdout


def _workflow_run_steps(directory: Path = WORKFLOWS) -> list[tuple[str, str]]:
    steps = []
    workflows = (p for p in directory.iterdir() if p.suffix in (".yml", ".yaml"))
    for workflow in sorted(workflows):
        for job in yaml.safe_load(workflow.read_text())["jobs"].values():
            for step in job.get("steps", []):
                if "run" in step:
                    steps.append((f"{workflow.name}:{step.get('name', 'unnamed')}", step["run"]))
    return steps


def _backgrounding_steps(steps: list[tuple[str, str]]) -> list[str]:
    return [name for name, run in steps if BACKGROUNDED.search(run) or BARE_WAIT.search(run)]


def test_there_are_workflow_steps_to_scan():
    assert len(_workflow_run_steps()) >= 5


def test_no_workflow_step_backgrounds_a_command():
    """A backgrounded gate reports through `wait`, which discards its exit code."""
    offenders = _backgrounding_steps(_workflow_run_steps())
    assert offenders == [], f"these steps cannot fail on a backgrounded command: {offenders}"


def _plaintext_ntfy_steps(steps: list[tuple[str, str]]) -> list[str]:
    return [name for name, run in steps if PLAINTEXT_NTFY.search(run)]


def test_no_workflow_step_posts_to_ntfy_over_plaintext():
    """#1541: a scheme-less ``ntfy.sh/$NTFY_TOPIC`` sends the topic — the channel's only secret — in the clear."""
    offenders = _plaintext_ntfy_steps(_workflow_run_steps())
    assert offenders == [], f"these steps reach ntfy.sh without https://: {offenders}"


def _graph_reading_workflows(directory: Path = WORKFLOWS) -> list[str]:
    """Workflows naming an ``/api`` route anywhere — in a ``run:`` script or in an ``env:`` URL."""
    workflows = (p for p in directory.iterdir() if p.suffix in (".yml", ".yaml"))
    return [w.name for w in sorted(workflows) if API_ROUTE.search(w.read_text())]


def test_no_workflow_reads_the_graph_into_github_actions():
    """#1484: this repository is public, so no runner may hold the owner's Things."""
    offenders = _graph_reading_workflows()
    assert offenders == [], f"these workflows read an /api route: {offenders}"


def _jobs_on_default_token_grants(directory: Path = WORKFLOWS) -> list[str]:
    """Jobs whose ``GITHUB_TOKEN`` scope is neither set at the top of the workflow nor on the job."""
    workflows = (p for p in directory.iterdir() if p.suffix in (".yml", ".yaml"))
    offenders: list[str] = []
    for workflow in sorted(workflows):
        document = yaml.safe_load(workflow.read_text())
        if "permissions" in document:
            continue
        offenders.extend(
            f"{workflow.name}:{name}" for name, job in document["jobs"].items() if "permissions" not in job
        )
    return offenders


def test_every_workflow_job_declares_its_token_permissions():
    """#1539: a job without a ``permissions`` block runs on the repository default, not a chosen minimum."""
    offenders = _jobs_on_default_token_grants()
    assert offenders == [], f"these jobs run on the default GITHUB_TOKEN grants: {offenders}"


def test_the_permissions_scan_sees_a_job_left_on_the_default_grants(tmp_path):
    """A top-level block covers every job in its workflow; without one, each job must declare its own."""
    (tmp_path / "covered.yml").write_text("permissions:\n  contents: read\njobs:\n  x:\n    steps: []\n")
    (tmp_path / "bare.yml").write_text(
        "jobs:\n  x:\n    permissions:\n      contents: read\n    steps: []\n  y:\n    steps: []\n"
    )
    assert _jobs_on_default_token_grants(tmp_path) == ["bare.yml:y"]


def _unpinned_actions(directory: Path = WORKFLOWS) -> list[str]:
    workflows = (p for p in directory.iterdir() if p.suffix in (".yml", ".yaml"))
    offenders: list[str] = []
    for workflow in sorted(workflows):
        for job in yaml.safe_load(workflow.read_text())["jobs"].values():
            # A job-level ``uses:`` calls a reusable workflow and has no steps of its own.
            for uses in [job.get("uses"), *(step.get("uses") for step in job.get("steps", []))]:
                if uses and not PINNED_ACTION.fullmatch(uses):
                    offenders.append(f"{workflow.name}:{uses}")
    return offenders


def test_every_action_is_pinned_to_a_commit():
    """#1711: a tag can be moved to unreviewed code without the workflow changing; a commit cannot."""
    offenders = _unpinned_actions()
    assert offenders == [], f"these steps use an action by a movable ref: {offenders}"


def test_the_pin_scan_sees_an_action_used_by_its_tag(tmp_path):
    (tmp_path / "w.yml").write_text(
        "jobs:\n  x:\n    steps:\n"
        "      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1\n"
        "      - uses: actions/setup-node@v7\n"
        "  y:\n    uses: some-org/some-repo/.github/workflows/build.yml@v3\n"
    )
    assert _unpinned_actions(tmp_path) == [
        "w.yml:actions/setup-node@v7",
        "w.yml:some-org/some-repo/.github/workflows/build.yml@v3",
    ]


def _compose_files(directory: Path = REPO_ROOT) -> list[Path]:
    return sorted(directory.glob("docker-compose*.yml"))


def _is_reli_image(image: str) -> bool:
    return re.split("[:@]", image)[0] == RELI_IMAGE


def _unpinned_images(
    dockerfile: Path = REPO_ROOT / "Dockerfile",
    directory: Path = WORKFLOWS,
    compose_directory: Path = REPO_ROOT,
) -> list[str]:
    offenders: list[str] = []
    stages: set[str] = set()
    for line in dockerfile.read_text().splitlines():
        words = line.split()
        instruction = words[0].upper() if words else ""
        if instruction == "FROM":
            image, *rest = [word for word in words[1:] if not word.startswith("--platform=")]
            if image not in stages and not DIGEST_PINNED.fullmatch(image):
                offenders.append(f"{dockerfile.name}:{image}")
            if rest[:1] and rest[0].upper() == "AS":
                stages.add(rest[1])
        elif instruction == "COPY":
            for source in (word.removeprefix("--from=") for word in words if word.startswith("--from=")):
                if source not in stages and not DIGEST_PINNED.fullmatch(source):
                    offenders.append(f"{dockerfile.name}:{source}")
    workflows = (p for p in directory.iterdir() if p.suffix in (".yml", ".yaml"))
    for workflow in sorted(workflows):
        for job in yaml.safe_load(workflow.read_text())["jobs"].values():
            container = job.get("container")
            images = [container.get("image") if isinstance(container, dict) else container]
            images += [service.get("image") for service in job.get("services", {}).values()]
            offenders += [f"{workflow.name}:{i}" for i in images if i and not DIGEST_PINNED.fullmatch(i)]
    for compose_file in _compose_files(compose_directory):
        for service in yaml.safe_load(compose_file.read_text())["services"].values():
            service_image = service.get("image", "")
            # Reli's own image is selected via ${RELI_IMAGE_TAG:-latest}; only third-party images
            # are pinned in compose files here (#1984).
            if service_image and not _is_reli_image(service_image) and not DIGEST_PINNED.fullmatch(service_image):
                offenders.append(f"{compose_file.name}:{service_image}")
    return offenders


def test_every_image_is_pinned_to_a_digest():
    """#1814/#1984: a tag can be repointed to other content without the Dockerfile, workflow, or
    compose file changing; a digest cannot."""
    offenders = _unpinned_images()
    assert offenders == [], f"these images are pulled by a movable tag: {offenders}"


def test_the_image_pin_scan_sees_an_image_used_by_its_tag(tmp_path):
    digest = "sha256:" + "0" * 64
    (tmp_path / "Dockerfile").write_text(
        f"FROM --platform=linux/amd64 python:3.12-slim@{digest} AS a\n"
        "FROM node:22-slim\n"
        "COPY --from=a /x /x\n"
        "COPY --from=ghcr.io/x/y:1 /y /y\n"
        "from debian:12\n"
    )
    workflows = tmp_path / "workflows"
    workflows.mkdir()
    (workflows / "w.yml").write_text(
        "jobs:\n"
        "  x:\n    container: mcr.microsoft.com/playwright:v1\n"
        f"  y:\n    container:\n      image: mcr.microsoft.com/playwright:v1@{digest}\n"
        "    services:\n      db:\n        image: postgres:16-alpine\n"
    )
    (tmp_path / "docker-compose.yml").write_text(
        "services:\n"
        "  app:\n    image: ghcr.io/alexsiri7/reli:${RELI_IMAGE_TAG:-latest}\n"
        "  built:\n    build: .\n"
        f"  pinned:\n    image: postgres:16-alpine@{digest}\n"
        "  unpinned:\n    image: postgres:16-alpine\n"
        "  lookalike:\n    image: ghcr.io/alexsiri7/reli-docs:latest\n"
    )
    (tmp_path / "docker-compose.staging.yml").write_text("services:\n  cache:\n    image: redis:7-alpine\n")
    assert _unpinned_images(tmp_path / "Dockerfile", workflows, tmp_path) == [
        "Dockerfile:node:22-slim",
        "Dockerfile:ghcr.io/x/y:1",
        "Dockerfile:debian:12",
        "w.yml:mcr.microsoft.com/playwright:v1",
        "w.yml:postgres:16-alpine",
        "docker-compose.staging.yml:redis:7-alpine",
        "docker-compose.yml:postgres:16-alpine",
        "docker-compose.yml:ghcr.io/alexsiri7/reli-docs:latest",
    ]


@pytest.mark.parametrize("ecosystem", ["docker", "docker-compose"])
def test_dependabot_moves_the_pinned_base_images(ecosystem):
    """#1203/#1814/#1984: the digests above only receive security patches if something moves them."""
    updates = yaml.safe_load(DEPENDABOT.read_text())["updates"]
    entries = [u for u in updates if u["package-ecosystem"] == ecosystem]
    assert "/" in {u["directory"] for u in entries}
    # A limit of 0 is Dependabot's switch for pausing an ecosystem's version updates outright.
    assert all(u.get("open-pull-requests-limit") != 0 for u in entries)
    # A rule without update-types ignores every update to the images it names.
    blocking = [
        rule
        for u in entries
        for rule in u.get("ignore", [])
        if "version-update:semver-patch" in rule.get("update-types", ["version-update:semver-patch"])
    ]
    assert blocking == [], f"these ignore rules stop a patched image from landing: {blocking}"


def test_the_snapshot_command_names_the_image_ci_renders_in():
    """The snapshots are valid only from the frontend job's container, so CLAUDE.md's regeneration
    command must name the same tag and digest."""
    container = yaml.safe_load((WORKFLOWS / "ci.yml").read_text())["jobs"]["frontend"]["container"]
    assert f"{container} \\\n" in (REPO_ROOT / "CLAUDE.md").read_text()


def test_every_npx_package_names_an_exact_version():
    """#1711: ``npx pkg@latest`` runs whatever the registry serves that day."""
    offenders = [
        f"{name}:{package}"
        for name, run in _workflow_run_steps()
        for package in NPX_PACKAGE.findall(run)
        if not EXACT_VERSION.search(package)
    ]
    assert offenders == [], f"these steps run an unpinned npx package: {offenders}"


def test_ci_grants_its_default_token_nothing_beyond_read():
    """The scan above accepts any top-level block; this holds ci.yml's to the read-only grant #1539 chose."""
    document = yaml.safe_load((WORKFLOWS / "ci.yml").read_text())
    assert document["permissions"] == {"contents": "read"}


def test_the_deploy_runs_only_off_a_push_to_this_repositorys_main():
    """#1574: ``head_branch`` is the PR's head branch, and a fork's default branch is ``main``, so a
    pull request from a fork's ``main`` passes a ``head_branch == 'main'`` check alone."""
    pipeline = yaml.safe_load((WORKFLOWS / "staging-pipeline.yml").read_text())
    gate = " ".join(pipeline["jobs"]["deploy-staging"]["if"].split())

    assert gate == (
        "(github.event_name == 'workflow_dispatch' && github.ref == 'refs/heads/main') || "
        "(github.event.workflow_run.conclusion == 'success' && "
        "github.event.workflow_run.event == 'push' && "
        "github.event.workflow_run.head_branch == 'main' && "
        "github.event.workflow_run.head_repository.full_name == github.repository)"
    )


def _has_write_permission(permissions: object) -> bool:
    if permissions == "write-all":
        return True
    if isinstance(permissions, dict):
        return any(level == "write" for level in permissions.values())
    return False


def _pull_request_write_jobs(directory: Path = WORKFLOWS) -> list[str]:
    """Jobs in a ``pull_request`` workflow that hold write permissions without a push-to-main gate."""
    workflows = (p for p in directory.iterdir() if p.suffix in (".yml", ".yaml"))
    offenders: list[str] = []
    for workflow in sorted(workflows):
        document = yaml.safe_load(workflow.read_text())
        # PyYAML reads the bare key ``on`` as the boolean True.
        if "pull_request" not in (document.get(True) or ()):
            continue
        default_perms = document.get("permissions", {})
        for name, job in document["jobs"].items():
            perms = job.get("permissions", default_perms)
            gate = " ".join(str(job.get("if", "")).split())
            if _has_write_permission(perms) and gate != PUBLISH_ONLY:
                offenders.append(f"{workflow.name}:{name}")
    return offenders


def test_no_pull_request_job_holds_write_permissions():
    """#1982: a job that runs on pull_request must not receive write-scoped tokens or OIDC signing authority."""
    offenders = _pull_request_write_jobs()
    assert offenders == [], f"these PR-reachable jobs hold write permissions: {offenders}"


def test_the_pull_request_permissions_scan_catches_ungated_write_jobs(tmp_path):
    (tmp_path / "pr.yml").write_text(
        "on:\n"
        "  push:\n"
        "    branches: [main]\n"
        "  pull_request:\n"
        "    branches: [main]\n"
        "permissions:\n"
        "  contents: read\n"
        "jobs:\n"
        "  ok:\n"
        "    steps: []\n"
        "  gated:\n"
        f"    if: {PUBLISH_ONLY}\n"
        "    permissions:\n"
        "      contents: read\n"
        "      packages: write\n"
        "      id-token: write\n"
        "    steps: []\n"
        "  leaked:\n"
        "    permissions:\n"
        "      contents: read\n"
        "      packages: write\n"
        "    steps: []\n"
        "  wide:\n"
        "    permissions: write-all\n"
        "    steps: []\n"
    )
    (tmp_path / "main-only.yml").write_text(
        "on: workflow_dispatch\njobs:\n  deploy:\n    permissions:\n      deployments: write\n    steps: []\n"
    )
    assert _pull_request_write_jobs(tmp_path) == ["pr.yml:leaked", "pr.yml:wide"]


def _checkouts_persisting_credentials(directory: Path = WORKFLOWS) -> list[str]:
    """``actions/checkout`` steps that leave ``GITHUB_TOKEN`` persisted in ``.git/config``."""
    workflows = (p for p in directory.iterdir() if p.suffix in (".yml", ".yaml"))
    offenders: list[str] = []
    for workflow in sorted(workflows):
        for job_name, job in yaml.safe_load(workflow.read_text())["jobs"].items():
            for step in job.get("steps", []):
                uses = str(step.get("uses", ""))
                if (
                    uses.startswith("actions/checkout@")
                    and (step.get("with") or {}).get("persist-credentials") is not False
                ):
                    offenders.append(f"{workflow.name}:{job_name}")
    return offenders


def test_every_checkout_drops_persisted_credentials():
    """#1982: no workflow needs git push credentials on disk, so every checkout must drop them."""
    offenders = _checkouts_persisting_credentials()
    assert offenders == [], f"these checkouts persist GITHUB_TOKEN in .git/config: {offenders}"


def test_the_checkout_scan_catches_persisted_credentials(tmp_path):
    (tmp_path / "w.yml").write_text(
        "jobs:\n"
        "  clean:\n"
        "    steps:\n"
        "      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1\n"
        "        with:\n"
        "          persist-credentials: false\n"
        "  default:\n"
        "    steps:\n"
        "      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1\n"
        "  explicit:\n"
        "    steps:\n"
        "      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1\n"
        "        with:\n"
        "          persist-credentials: true\n"
    )
    assert _checkouts_persisting_credentials(tmp_path) == ["w.yml:default", "w.yml:explicit"]


def test_a_dispatched_ci_run_builds_the_image_without_publishing_it():
    """#1661: the daily build-drift check dispatches CI on main, which must exercise the image build
    without pushing to GHCR — the push is what a deploy follows."""
    ci = yaml.safe_load((WORKFLOWS / "ci.yml").read_text())
    # PyYAML reads the bare key ``on`` as the boolean True.
    assert "workflow_dispatch" in ci[True]

    build = ci["jobs"]["build"]
    # A job-level gate would skip the whole build on a dispatch while the run still reports success.
    assert "if" not in build
    assert build.get("permissions", ci["permissions"]) == {"contents": "read"}
    build_steps = {step["name"]: step for step in build["steps"] if "name" in step}
    assert build_steps["Build image"].get("if") is None
    assert build_steps["Build image"]["with"]["push"] is False
    assert not any(
        step.get("uses", "").startswith(("docker/login-action@", "sigstore/cosign-installer@"))
        for step in build["steps"]
    )

    publish = ci["jobs"]["publish"]
    assert publish["if"] == PUBLISH_ONLY
    needs = publish["needs"]
    assert "build" in ([needs] if isinstance(needs, str) else needs)
    publish_steps = {step["name"]: step for step in publish["steps"] if "name" in step}
    assert publish_steps["Log in to GitHub Container Registry"].get("if") is None
    assert publish_steps["Build and push image"]["with"]["push"] is True
    assert publish_steps["Install cosign"].get("if") is None
    assert publish_steps["Sign image"].get("if") is None


def test_the_verified_and_published_image_builds_match():
    """#1982: ``build`` verifies PRs and ``publish`` pushes on ``main``; their build declarations
    must stay identical apart from ``push`` and ``tags`` so PRs test the image that ships."""
    ci = yaml.safe_load((WORKFLOWS / "ci.yml").read_text())
    build_steps = {step["name"]: step for step in ci["jobs"]["build"]["steps"] if "name" in step}
    publish_steps = {step["name"]: step for step in ci["jobs"]["publish"]["steps"] if "name" in step}
    build_step = build_steps["Build image"]
    publish_step = publish_steps["Build and push image"]

    assert publish_step["uses"] == build_step["uses"]
    assert {k: v for k, v in publish_step["with"].items() if k not in ("push", "tags")} == {
        k: v for k, v in build_step["with"].items() if k != "push"
    }


def test_the_graph_read_scan_tells_a_deploy_route_from_a_repository_path(tmp_path):
    """Without the negatives the scan would fail on any workflow that merely names ``backend/api.py``."""
    (tmp_path / "reads.yml").write_text('jobs:\n  x:\n    steps:\n      - run: curl "$URL/api/things"\n')
    (tmp_path / "innocent.yml").write_text(
        "jobs:\n  x:\n    steps:\n"
        "      - run: gh api https://api.github.com/repos/alexsiri7/reli\n"
        "      - run: ruff check backend/api.py\n"
        '      - run: curl "$URL/healthz"\n'
    )

    assert _graph_reading_workflows(tmp_path) == ["reads.yml"]


@pytest.mark.parametrize("extension", [".yml", ".yaml"])
def test_the_scan_covers_both_workflow_extensions(tmp_path, extension):
    """GitHub Actions runs `.yaml` workflows too; a scan that skips them protects nothing."""
    (tmp_path / f"deploy{extension}").write_text(
        "jobs:\n"
        "  gate:\n"
        "    steps:\n"
        "      - name: Lint & Typecheck\n"
        "        run: ./scripts/gates.sh lint & ./scripts/gates.sh typecheck & wait\n"
    )

    assert _backgrounding_steps(_workflow_run_steps(tmp_path)) == [f"deploy{extension}:Lint & Typecheck"]


def _uv_sync_invocations() -> list[tuple[str, str]]:
    """Every dependency install CI performs — the workflow steps plus the gate script they call."""
    sources = _workflow_run_steps() + [(GATES.name, GATES.read_text())]
    return [(name, match.group().strip()) for name, script in sources for match in UV_SYNC.finditer(script)]


def test_there_are_installs_to_scan():
    assert len(_uv_sync_invocations()) >= 4


def test_every_ci_install_rejects_a_lockfile_that_pyproject_has_outgrown():
    """#1432: `--frozen` installs `uv.lock` whatever `pyproject.toml` now says, so a dependabot
    bump that raises a constraint without relocking ships the old version green."""
    offenders = [f"{name}: {command}" for name, command in _uv_sync_invocations() if "--locked" not in command]
    assert offenders == [], f"these installs accept a stale lockfile: {offenders}"


def test_dependabot_bumps_the_lockfile_alongside_pyproject():
    """The `pip` ecosystem edits `pyproject.toml` alone (#1422, #1427); `uv` relocks with it, so the
    installs above stay green through a bump instead of failing on drift dependabot cannot fix."""
    ecosystems = {update["package-ecosystem"] for update in yaml.safe_load(DEPENDABOT.read_text())["updates"]}

    assert "uv" in ecosystems
    assert "pip" not in ecosystems, "the pip ecosystem raises pyproject-only bumps that leave uv.lock behind"


def test_the_frontend_lockfile_is_updated_and_scanned_like_the_backend_one():
    """#1540: `frontend/package-lock.json` gets the same dependabot bumps and vulnerability scan
    `uv.lock` does, rather than being patched by hand when someone happens to look."""
    updates = yaml.safe_load(DEPENDABOT.read_text())["updates"]
    assert {u["directory"] for u in updates if u["package-ecosystem"] == "npm"} == {"/frontend"}

    ci = yaml.safe_load((WORKFLOWS / "ci.yml").read_text())
    audit_steps = [
        step for job in ci["jobs"].values() for step in job["steps"] if step.get("run", "").startswith(FRONTEND_AUDITS)
    ]
    assert [step.get("working-directory") for step in audit_steps] == ["frontend", "frontend"]


def test_the_deploy_waits_on_a_dependency_audit():
    """#1815: the audits run in the CI run whose success the staging pipeline follows, on every
    push rather than only on a lockfile change, so a vulnerable pin stops the deploy. #1880: the
    frontend's shipped dependencies are audited with no exception, and its whole tree with only the
    advisories `scripts/npm_audit.py` names and gives a reason for — test_npm_audit.py holds that
    script to failing on every other one."""
    ci = yaml.safe_load((WORKFLOWS / "ci.yml").read_text())
    pipeline = yaml.safe_load((WORKFLOWS / "staging-pipeline.yml").read_text())
    # PyYAML reads the bare key ``on`` as the boolean True.
    assert pipeline[True]["workflow_run"]["workflows"] == [ci["name"]]

    for command in ("pip-audit", *FRONTEND_AUDITS):
        jobs = [
            job for job in ci["jobs"].values() if any(step.get("run", "").startswith(command) for step in job["steps"])
        ]
        assert len(jobs) == 1, command
        [step] = [step for step in jobs[0]["steps"] if step.get("run", "").startswith(command)]
        # A trailing `|| true`, or any of these keys, would skip or excuse the audit while the run
        # still reports success.
        assert step["run"].strip() == command, command
        for silenced in (jobs[0], step):
            assert not {"if", "continue-on-error"} & set(silenced), command

    for event in ("push", "pull_request"):
        assert not {"paths", "paths-ignore"} & set(ci[True][event]), event
    assert "schedule" in ci[True]


def test_every_image_build_pulls_its_base_rather_than_trusting_the_cache():
    """#1712: the build resolves its digest-pinned base (#1814) from the registry rather than from
    whatever a builder cache holds."""
    ci = yaml.safe_load((WORKFLOWS / "ci.yml").read_text())
    builds = [
        (f"{job_name}:{step.get('name', 'unnamed')}", step)
        for job_name, job in ci["jobs"].items()
        for step in job.get("steps", [])
        if "docker/build-push-action@" in step.get("uses", "")
    ]
    assert builds, "found no image build to check"
    assert [name for name, step in builds if (step.get("with") or {}).get("pull") is not True] == []


def test_the_image_runs_as_reli_from_container_start():
    """#1712: a ``USER`` set before ``HEALTHCHECK`` and ``CMD`` keeps the probe and the server off root,
    where a ``gosu`` entrypoint dropped privilege only for the process it exec'd."""
    lines = [line.strip() for line in (REPO_ROOT / "Dockerfile").read_text().splitlines()]
    runtime = lines[max(i for i, line in enumerate(lines) if line.startswith("FROM ")) :]
    users = [i for i, line in enumerate(runtime) if line.startswith("USER ")]
    assert [runtime[i] for i in users] == ["USER reli"]
    for instruction in ("HEALTHCHECK ", "CMD "):
        assert users[0] < next(i for i, line in enumerate(runtime) if line.startswith(instruction)), instruction
    assert not any(line.startswith("ENTRYPOINT") for line in runtime)


def _unhardened_image_services(directory: Path = REPO_ROOT) -> list[str]:
    """Compose services that run Reli's image — pulled by name or built from this repository — and
    keep a Linux capability, may gain privileges, or can write their root filesystem."""
    offenders: list[str] = []
    for compose_file in _compose_files(directory):
        for name, service in yaml.safe_load(compose_file.read_text())["services"].items():
            runs_the_image = "build" in service or _is_reli_image(service.get("image", ""))
            hardened = (
                service.get("cap_drop") == ["ALL"]
                and "cap_add" not in service
                and "no-new-privileges:true" in service.get("security_opt", [])
                and service.get("read_only") is True
            )
            if runs_the_image and not hardened:
                offenders.append(f"{compose_file.name}:{name}")
    return offenders


def test_every_compose_service_running_the_image_is_hardened():
    """#1712: the server binds an unprivileged port, so it needs no Linux capability back. #1818: it
    writes no file and runs no setuid binary, so its root filesystem is read-only and no process in
    it gains privileges."""
    offenders = _unhardened_image_services()
    assert offenders == [], f"these services run the image without the hardening: {offenders}"


def test_the_hardening_scan_sees_a_service_running_the_image(tmp_path):
    (tmp_path / "docker-compose.yml").write_text(
        "services:\n"
        "  hardened:\n    image: ghcr.io/alexsiri7/reli:latest\n    cap_drop: [ALL]\n"
        "    security_opt: [no-new-privileges:true]\n    read_only: true\n"
        "  kept:\n    image: ghcr.io/alexsiri7/reli:latest\n"
        "  db:\n    image: postgres:16-alpine\n"
    )
    (tmp_path / "docker-compose.preview.yml").write_text(
        "services:\n"
        "  built:\n    build: .\n"
        "  readded:\n    image: ghcr.io/alexsiri7/reli:x\n    cap_drop: [ALL]\n    cap_add: [NET_RAW]\n"
        "    security_opt: [no-new-privileges:true]\n    read_only: true\n"
        "  writable:\n    image: ghcr.io/alexsiri7/reli:x\n    cap_drop: [ALL]\n"
        "    security_opt: [no-new-privileges:true]\n    read_only: false\n"
        "  escalating:\n    image: ghcr.io/alexsiri7/reli:x\n    cap_drop: [ALL]\n    read_only: true\n"
        "  untagged:\n    image: ghcr.io/alexsiri7/reli\n"
        "  pinned:\n    image: ghcr.io/alexsiri7/reli@sha256:0123\n"
        "  lookalike:\n    image: ghcr.io/alexsiri7/reli-docs:latest\n"
    )
    assert _unhardened_image_services(tmp_path) == [
        "docker-compose.preview.yml:built",
        "docker-compose.preview.yml:readded",
        "docker-compose.preview.yml:writable",
        "docker-compose.preview.yml:escalating",
        "docker-compose.preview.yml:untagged",
        "docker-compose.preview.yml:pinned",
        "docker-compose.yml:kept",
    ]


PIP_INSTALL = re.compile(r"\bpip3?\s+install\b([^\n&|;]*)")
EXACT_PIP_VERSION = re.compile(r"[A-Za-z0-9][\w.-]*(?:\[[\w,.-]+\])?==\d+(?:\.\d+)+")


def _pip_install_packages(directory: Path = WORKFLOWS) -> list[tuple[str, str]]:
    packages: list[tuple[str, str]] = []
    for name, run in _workflow_run_steps(directory):
        script = re.sub(r"(?m)(?:^|[ \t])#[^\n]*", "", run).replace("\\\n", " ")
        for args in PIP_INSTALL.findall(script):
            packages.extend((name, token.strip("\"'")) for token in args.split() if token != "--system")
    return packages


def _unpinned_pip_installs(directory: Path = WORKFLOWS) -> list[str]:
    return [
        f"{name}:{package}"
        for name, package in _pip_install_packages(directory)
        if not EXACT_PIP_VERSION.fullmatch(package)
    ]


def test_every_pip_install_names_an_exact_version():
    """#1983: unpinned or ranged ``pip install`` specs resolve whatever PyPI serves that day."""
    assert _pip_install_packages(), "found no pip installs to check"
    offenders = _unpinned_pip_installs()
    assert offenders == [], f"these steps install an unpinned Python package: {offenders}"


def test_the_pip_pin_scan_sees_unpinned_and_ranged_packages(tmp_path):
    (tmp_path / "w.yml").write_text(
        "jobs:\n"
        "  audit:\n"
        "    steps:\n"
        "      - name: Pinned\n"
        '        run: uv pip install --system pip-audit==2.10.1 "pip==26.3.1" # keep pinned\n'
        "      - name: First unpinned or ranged\n"
        "        run: |\n"
        "          # pip install ignored-comment\n"
        "          uv pip install --system pip-audit\n"
        '          uv pip install --system "pip>=26.1.2"\n'
        "      - name: Second unpinned\n"
        "        run: uv pip install --system pip-audit==2.10.1 some-tool\n"
        "      - name: Second ranged\n"
        '        run: uv pip install --system pip==26.3.1 "wheel>=0.1" "foo==1.*"\n'
        "      - name: Continuation\n"
        "        run: |\n"
        "          uv pip install --system \\\n"
        "            pip-audit==2.10.1 \\\n"
        "            other-tool\n"
        "      - name: Unsupported flag\n"
        "        run: python3 -m pip install --no-cache-dir foo==1.0.0\n"
    )
    assert _unpinned_pip_installs(tmp_path) == [
        "w.yml:First unpinned or ranged:pip-audit",
        "w.yml:First unpinned or ranged:pip>=26.1.2",
        "w.yml:Second unpinned:some-tool",
        "w.yml:Second ranged:wheel>=0.1",
        "w.yml:Second ranged:foo==1.*",
        "w.yml:Continuation:other-tool",
        "w.yml:Unsupported flag:--no-cache-dir",
    ]
