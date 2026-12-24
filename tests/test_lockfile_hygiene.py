"""Guard that poetry.lock resolves security-sensitive dependencies at or above OSV-fixed floors."""

import pathlib

import pytest

try:
    from packaging.version import Version as _ParseVersion
except ImportError:  # pragma: no cover

    def _parse_version(raw: str) -> tuple[int, ...]:
        return tuple(int(part) for part in raw.split("."))

else:

    def _parse_version(raw: str) -> object:
        return _ParseVersion(raw)


ROOT = pathlib.Path(__file__).resolve().parents[1]
LOCKFILE = ROOT / "poetry.lock"

SECURITY_FLOORS: dict[str, str] = {
    "anyio": "4.14.2",
    "cryptography": "50.0.0",
    "dnspython": "2.9.2",
    "docutils": "0.23.1",
    "joserfc": "1.8.0",
    "opentelemetry-api": "1.46.1",
    "pygments": "2.20.0",
    "pyjwt": "2.15.0",
    "python-dotenv": "1.2.2",
    "requests": "2.33.0",
    "urllib3": "2.8.0",
}


def _load_lockfile_packages() -> list[dict]:
    import tomllib

    data = tomllib.loads(LOCKFILE.read_text(encoding="utf-8"))
    packages = data.get("package", [])
    assert packages, "poetry.lock has no [[package]] entries"
    return packages


@pytest.mark.parametrize("package_name,min_version", sorted(SECURITY_FLOORS.items()))
def test_locked_package_meets_security_floor(package_name: str, min_version: str) -> None:
    """Every [[package]] entry (including marker splits) must meet or exceed its OSV-fixed floor."""
    packages = _load_lockfile_packages()
    matching = [pkg for pkg in packages if str(pkg.get("name", "")).lower() == package_name]
    assert matching, f"{package_name} not found in poetry.lock"

    floor = _parse_version(min_version)
    violations: list[str] = []
    for pkg in matching:
        version_str = str(pkg["version"])
        if _parse_version(version_str) < floor:  # type: ignore[operator]
            markers = pkg.get("markers")
            marker_note = f" (markers={markers!r})" if markers else ""
            violations.append(f"{version_str}{marker_note}")

    assert not violations, f"poetry.lock pins {package_name} below security floor {min_version}: " + ", ".join(
        violations
    )
