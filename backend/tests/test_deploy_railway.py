"""A deploy turns the pipeline red unless Railway actually runs the image.

#1660: CI's prune step deleted the platform manifest an image index pointed at, Railway failed to
pull the tag at ``CREATE_CONTAINER``, the previous container kept answering ``/healthz``, and the
pipeline went green. #1711: a tag can move after it is checked, so Railway is handed the digest of
the manifest that was checked. ``scripts/deploy-railway.sh`` is run here against a stub ``curl``
that plays both GHCR and Railway, and its log is what reached them.
"""

import hashlib
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
DEPLOY = REPO_ROOT / "scripts" / "deploy-railway.sh"
WORKFLOWS = REPO_ROOT / ".github" / "workflows"

IMAGE = "ghcr.io/alexsiri7/reli:abc123"
CHILDREN = ("sha256:aaaa", "sha256:bbbb")
INDEX = '{"manifests":[{"digest":"sha256:aaaa"},{"digest":"sha256:bbbb"}]}\n'
PINNED = f"ghcr.io/alexsiri7/reli@sha256:{hashlib.sha256(INDEX.encode()).hexdigest()}"
ROLLBACK = REPO_ROOT / "docs" / "ROLLBACK.md"
SIGNER = "https://github.com/alexsiri7/reli/.github/workflows/ci.yml@refs/heads/main"

STUB_CURL = """#!/usr/bin/env bash
args="$*"
printf '%s\\n' "${args//$'\\n'/ }" >> "$STUB/log"
prev=
for arg in "$@"; do
  [ "$prev" = -o ] && exec > "$arg"
  prev=$arg
done
case "$*" in
  *ghcr.io/token*) echo '{"token":"t"}' ;;
  */manifests/abc123*)
    [ -e "$STUB/no-tag" ] && exit 22
    cat "$STUB/index" ;;
  */manifests/sha256:*)
    url=${!#}
    digest=${url##*/manifests/}
    grep -qx "$digest" "$STUB/missing" 2>/dev/null && exit 22
    [ "ghcr.io/alexsiri7/reli@$digest" = "$PINNED" ] && cat "$STUB/index"
    exit 0 ;;
  *serviceInstanceUpdate*) echo '{"data":{"serviceInstanceUpdate":true}}' ;;
  *serviceInstanceDeployV2*) echo '{"data":{"serviceInstanceDeployV2":"dep-1"}}' ;;
  *'deployment(id'*)
    n=$(( $(cat "$STUB/polls" 2>/dev/null || echo 0) + 1 ))
    echo "$n" > "$STUB/polls"
    echo "{\\"data\\":{\\"deployment\\":{\\"status\\":\\"$(sed -n "${n}p" "$STUB/statuses")\\"}}}" ;;
  *) exit 1 ;;
esac
"""

STUB_COSIGN = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$STUB/cosign-log"
[ -e "$STUB/unsigned" ] && exit 1
exit 0
"""

_JQ = shutil.which("jq")
pytestmark = pytest.mark.skipif(
    _JQ is None and not os.environ.get("CI"),
    reason="the deploy script needs jq; under CI its absence is a failure, not a skip",
)


def test_jq_is_on_path():
    """GitHub Actions sets CI=true. There a missing jq fails here by name rather than as nine
    'command not found' failures or, worse, nine silent skips."""
    assert _JQ is not None


def _deploy(
    tmp_path: Path,
    statuses: list[str],
    *,
    image: str = IMAGE,
    index: str = INDEX,
    missing: tuple[str, ...] = (),
    no_tag: bool = False,
    signer: str | None = None,
    unsigned: bool = False,
) -> tuple[subprocess.CompletedProcess, list[str]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, stub in (("curl", STUB_CURL), ("cosign", STUB_COSIGN)):
        (bin_dir / name).write_text(stub)
        (bin_dir / name).chmod(0o755)
    (tmp_path / "statuses").write_text("".join(f"{s}\n" for s in statuses))
    (tmp_path / "index").write_text(index)
    (tmp_path / "missing").write_text("".join(f"{d}\n" for d in missing))
    if no_tag:
        (tmp_path / "no-tag").touch()
    if unsigned:
        (tmp_path / "unsigned").touch()
    inherited = {k: v for k, v in os.environ.items() if k != "SIGNER_IDENTITY"}
    result = subprocess.run(
        ["bash", str(DEPLOY), image],
        env={
            **inherited,
            **({"SIGNER_IDENTITY": signer} if signer else {}),
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "STUB": str(tmp_path),
            "PINNED": PINNED,
            "GITHUB_OUTPUT": str(tmp_path / "output"),
            "RAILWAY_TOKEN": "token",
            "SERVICE_ID": "svc",
            "ENV_ID": "env",
            "RAILWAY_POLL_INTERVAL": "0",
            "RAILWAY_POLL_ATTEMPTS": "5",
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    log = (tmp_path / "log").read_text().splitlines() if (tmp_path / "log").exists() else []
    return result, log


def _reached_railway(log: list[str]) -> bool:
    return any("backboard.railway.app" in line for line in log)


def test_a_tag_that_does_not_exist_is_never_deployed(tmp_path):
    result, log = _deploy(tmp_path, ["SUCCESS"], no_tag=True)

    assert result.returncode != 0
    assert f"::error::Image {IMAGE} does not exist" in result.stdout
    assert not _reached_railway(log)


def test_an_index_whose_image_manifest_was_deleted_is_never_deployed(tmp_path):
    """The #1660 shape: the tag resolves, but the platform image it indexes is gone."""
    result, log = _deploy(tmp_path, ["SUCCESS"], missing=(CHILDREN[0],))

    assert result.returncode != 0
    assert f"references {CHILDREN[0]}" in result.stdout
    assert not _reached_railway(log)


@pytest.mark.parametrize("status", ["FAILED", "CRASHED", "REMOVED"])
def test_a_failed_railway_deployment_fails_the_job(tmp_path, status):
    result, _ = _deploy(tmp_path, ["DEPLOYING", status])

    assert result.returncode != 0
    assert f"::error::Railway deployment dep-1 ended {status}" in result.stdout


def test_a_deployment_that_goes_live_passes(tmp_path):
    result, log = _deploy(tmp_path, ["QUEUED", "DEPLOYING", "SUCCESS"])

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Railway deployment dep-1 is live" in result.stdout
    railway = [line for line in log if "backboard.railway.app" in line]
    assert "serviceInstanceUpdate" in railway[0]
    assert PINNED in railway[0]
    assert IMAGE not in railway[0]
    assert "serviceInstanceDeployV2" in railway[1]
    assert len(railway) == 2 + 3
    assert (tmp_path / "output").read_text() == f"image={PINNED}\n"


def test_a_digest_that_staging_deployed_is_deployed_as_it_stands(tmp_path):
    result, log = _deploy(tmp_path, ["SUCCESS"], image=PINNED)

    assert result.returncode == 0, result.stdout + result.stderr
    railway = [line for line in log if "backboard.railway.app" in line]
    assert PINNED in railway[0]


def test_a_digest_whose_manifest_does_not_hash_to_it_is_never_deployed(tmp_path):
    """The registry is trusted for availability, not for content: a digest names exact bytes."""
    forged = "ghcr.io/alexsiri7/reli@sha256:" + "0" * 64
    result, log = _deploy(tmp_path, ["SUCCESS"], image=forged)

    assert result.returncode != 0
    assert f"for {forged} — refusing to deploy" in result.stdout
    assert not _reached_railway(log)


def test_an_image_ci_did_not_sign_is_never_deployed(tmp_path):
    """#1817: a moved tag points at real, pullable bytes; only the signature says CI built them."""
    result, log = _deploy(tmp_path, ["SUCCESS"], signer=SIGNER, unsigned=True)

    assert result.returncode != 0
    assert f"{PINNED} carries no signature from {SIGNER}" in result.stdout
    assert not _reached_railway(log)
    assert not (tmp_path / "output").exists(), "production deploys whatever staging wrote here"


def test_a_signed_image_is_checked_by_the_digest_it_deploys(tmp_path):
    result, log = _deploy(tmp_path, ["SUCCESS"], signer=SIGNER)

    assert result.returncode == 0, result.stdout + result.stderr
    [verify] = (tmp_path / "cosign-log").read_text().splitlines()
    assert verify.startswith(f"verify {PINNED} ")
    assert f"--certificate-identity {SIGNER}" in verify
    assert "--certificate-oidc-issuer https://token.actions.githubusercontent.com" in verify
    assert IMAGE not in verify
    assert _reached_railway(log)


def test_without_a_signer_the_deploy_checks_no_signature(tmp_path):
    """The manual rollback in docs/ROLLBACK.md, which may target an image built before signing."""
    result, _ = _deploy(tmp_path, ["SUCCESS"])

    assert result.returncode == 0, result.stdout + result.stderr
    assert not (tmp_path / "cosign-log").exists()


def test_a_deployment_that_never_settles_fails(tmp_path):
    result, _ = _deploy(tmp_path, ["DEPLOYING"] * 5)

    assert result.returncode != 0
    assert "::error::Railway deployment dep-1 did not finish" in result.stdout


def test_ci_never_deletes_published_images():
    """#1660: ``delete-package-versions`` counts an index's child manifests as versions of their own,
    so an unchanged image's platform manifest — old-dated, re-referenced by the new index — was
    deleted as "old", leaving the freshly pushed tag unpullable."""
    ci = yaml.safe_load((WORKFLOWS / "ci.yml").read_text())
    offenders = [
        f"{name}:{step.get('name')}"
        for name, job in ci["jobs"].items()
        for step in job.get("steps", [])
        if str(step.get("uses", "")).startswith("actions/delete-package-versions")
    ]
    assert offenders == []


def test_ci_signs_the_digest_it_pushed():
    """Every deploy refuses an unsigned image, so a sign step dropped, or signing the tag rather
    than the pushed digest, stops the pipeline rather than weakening it."""
    publish = yaml.safe_load((WORKFLOWS / "ci.yml").read_text())["jobs"]["publish"]
    steps = {step.get("name"): step for step in publish["steps"]}

    assert publish["permissions"]["packages"] == "write"
    assert publish["permissions"]["id-token"] == "write"
    assert steps["Build and push image"]["id"] == "push"
    assert steps["Build and push image"]["with"]["push"] is True
    assert steps["Sign image"]["run"] == 'cosign sign --yes "ghcr.io/alexsiri7/reli@${DIGEST}"'
    assert steps["Sign image"]["env"]["DIGEST"] == "${{ steps.push.outputs.digest }}"


def test_both_deploy_jobs_go_through_the_checked_deploy():
    pipeline = yaml.safe_load((WORKFLOWS / "staging-pipeline.yml").read_text())
    steps = {step.get("name"): step for job in pipeline["jobs"].values() for step in job["steps"]}

    for name in ("Deploy staging image to Railway", "Deploy production image to Railway"):
        assert "./scripts/deploy-railway.sh" in steps[name]["run"]
    assert pipeline["jobs"]["deploy-staging"]["outputs"]["deploy_image"] == "${{ steps.deploy.outputs.image }}"
    assert steps["Deploy staging image to Railway"]["id"] == "deploy"
    production = steps["Deploy production image to Railway"]
    assert production["env"]["DEPLOY_IMAGE"] == "${{ needs.deploy-staging.outputs.deploy_image }}"
    assert production["run"] == './scripts/deploy-railway.sh "$DEPLOY_IMAGE"'
    for job, name in (
        ("deploy-staging", "Deploy staging image to Railway"),
        ("deploy-production", "Deploy production image to Railway"),
    ):
        job_steps = pipeline["jobs"][job]["steps"]
        names = [step.get("name") for step in job_steps]
        installer = next(
            i for i, step in enumerate(job_steps) if str(step.get("uses", "")).startswith("sigstore/cosign-installer@")
        )
        assert installer < names.index(name)
    assert pipeline["env"]["SIGNER_IDENTITY"] == SIGNER
    assert not any("SIGNER_IDENTITY" in step.get("env", {}) for step in steps.values())
    assert not any("serviceInstanceDeploy(" in step.get("run", "") for step in steps.values()), (
        "serviceInstanceDeploy returns no deployment id, so nothing can wait on its outcome"
    )


def test_the_rollback_runbook_names_the_signer_the_pipeline_checks():
    assert f"SIGNER_IDENTITY={SIGNER}" in ROLLBACK.read_text()
