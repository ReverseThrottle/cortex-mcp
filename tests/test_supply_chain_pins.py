import re
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
DEPENDABOT_PATH = REPO_ROOT / ".github" / "dependabot.yml"
DOCKERFILE_PATH = REPO_ROOT / "Dockerfile"

ACTION_SHA_RE = re.compile(r"^[^@]+@[0-9a-f]{40}$")
DOCKER_DIGEST_RE = re.compile(r"@sha256:[0-9a-f]{64}$")

EXPECTED_WORKFLOW_PERMISSIONS = {
    "ci.yml": {"contents": "read"},
    "publish-image.yml": {"contents": "read", "packages": "write"},
}


def _workflow_files() -> list[Path]:
    return sorted(p for p in WORKFLOWS_DIR.iterdir() if p.suffix in {".yml", ".yaml"})


def test_workflows_have_least_privilege_permissions() -> None:
    workflows = _workflow_files()
    assert workflows, "No workflow files found in .github/workflows/"

    for wf_path in workflows:
        data = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
        assert isinstance(data, dict), f"{wf_path.name} must parse to a YAML mapping"
        perms = data.get("permissions")
        assert isinstance(perms, dict), f"{wf_path.name} must define a top-level permissions dict"
        assert perms != "write-all" and "write-all" not in perms.values()
        if wf_path.name in EXPECTED_WORKFLOW_PERMISSIONS:
            assert perms == EXPECTED_WORKFLOW_PERMISSIONS[wf_path.name], (
                f"{wf_path.name} permissions {perms!r} != expected " f"{EXPECTED_WORKFLOW_PERMISSIONS[wf_path.name]!r}"
            )


def test_workflows_pin_third_party_actions_to_full_commit_sha() -> None:
    workflows = _workflow_files()
    assert workflows, "No workflow files found in .github/workflows/"

    checked = 0
    for wf_path in workflows:
        data = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
        jobs = data.get("jobs") or {}
        for job_name, job in jobs.items():
            if not isinstance(job, dict):
                continue
            for step in job.get("steps") or []:
                if not isinstance(step, dict):
                    continue
                uses = step.get("uses")
                if not uses or uses.startswith("./"):
                    continue
                checked += 1
                assert ACTION_SHA_RE.match(uses), (
                    f"{wf_path.name} job '{job_name}' uses unpinned action {uses!r}; "
                    "expected full 40-char lowercase hex commit SHA"
                )

    assert checked > 0, "Expected at least one third-party action reference across workflows"


def test_dependabot_monitors_pip_actions_and_docker() -> None:
    data = yaml.safe_load(DEPENDABOT_PATH.read_text(encoding="utf-8"))
    ecosystems = {entry["package-ecosystem"] for entry in data["updates"]}
    assert {"pip", "github-actions", "docker"}.issubset(
        ecosystems
    ), f"Dependabot ecosystems {ecosystems!r} missing required entries"


def test_dockerfile_pins_base_images_by_sha256_digest() -> None:
    from_lines: list[str] = []
    for raw_line in DOCKERFILE_PATH.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.upper().startswith("FROM "):
            from_lines.append(line)

    assert from_lines, "No FROM instruction found in Dockerfile"

    for line in from_lines:
        tokens = line.split()[1:]
        # Skip optional --platform=... flags
        while tokens and tokens[0].startswith("--"):
            tokens.pop(0)
        assert tokens, f"Malformed FROM instruction: {line!r}"
        image_ref = tokens[0]
        assert DOCKER_DIGEST_RE.search(
            image_ref
        ), f"Dockerfile FROM image {image_ref!r} must be pinned with @sha256:<64-hex>"
