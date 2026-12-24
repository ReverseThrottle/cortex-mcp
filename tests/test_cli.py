import argparse
import io
import json
import logging
import os
import stat
import sys
import zipfile
from pathlib import Path

import httpx2 as httpx
import pytest

import cli
import main
from config.config import reload_config
from entities.exceptions import PAPIAuthenticationError
from pkg.client import PAPIClient

_ENV_KEYS = (
    "CORTEX_MCP_PAPI_AUTH_ID",
    "CORTEX_MCP_PAPI_AUTH_HEADER",
    "CORTEX_MCP_PAPI_URL",
    "LOG_LEVEL",
    "CORTEX_MCP_UPDATE_FOLDER",
    "CORTEX_MCP_UPDATE_SHA256",
)


@pytest.fixture
def isolated_env():
    previous = {key: os.environ.get(key) for key in _ENV_KEYS}
    for key in _ENV_KEYS:
        os.environ.pop(key, None)
    # Parser defaults are read from cli.config at parse_args() time; reload so
    # they reflect the isolated environment, not whatever was set at import.
    cli.config = reload_config()
    yield
    for key, value in previous.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    cli.config = reload_config()


def _parse(monkeypatch, *argv: str):
    monkeypatch.setattr(sys, "argv", ["mcp_cli", *argv])
    return cli.parse_args()


def _args(**extra) -> argparse.Namespace:
    defaults = {
        "api_key_id": 1,
        "api_key_secret": "secret",
        "api_key_secret_stdin": False,
        "server_url": "https://tenant.example",
        "expected_sha256": None,
        "allow_unverified_update": True,
    }
    defaults.update(extra)
    return argparse.Namespace(**defaults)


def _zip(*members: str | zipfile.ZipInfo) -> zipfile.ZipFile:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for member in members:
            archive.writestr(member, "data")
    buffer.seek(0)
    return zipfile.ZipFile(buffer)


def test_parse_start_update_and_version(monkeypatch):
    start = _parse(
        monkeypatch,
        "start",
        "--api_key_id",
        "7",
        "--api_key_secret",
        "secret",
        "--server-url",
        "https://tenant.example",
        "--log-level",
        "INFO",
    )
    assert start.command == "start"
    assert start.func is cli.start_server
    assert start.api_key_id == 7
    assert start.api_key_secret == "secret"
    assert start.server_url == "https://tenant.example"
    assert start.log_level == "INFO"

    update = _parse(
        monkeypatch,
        "update",
        "--api_key_id",
        "3",
        "--api_key_secret",
        "secret",
        "--server-url",
        "https://tenant.example",
        "--folder",
        "/tmp/remote-tools",
    )
    assert update.command == "update"
    assert update.func is cli.update_tools
    assert update.folder == "/tmp/remote-tools"

    version = _parse(monkeypatch, "version")
    assert version.command == "version"
    assert version.func is cli.display_version


def test_parse_start_log_level_defaults_to_none_and_rejects_unknown_input(monkeypatch):
    start = _parse(
        monkeypatch,
        "start",
        "--api_key_id",
        "1",
        "--api_key_secret",
        "secret",
        "--server-url",
        "https://tenant.example",
    )
    # None means "not passed": setup_env must leave LOG_LEVEL from env/.env
    # alone instead of exporting a parser default over it (#56).
    assert start.log_level is None

    with pytest.raises(SystemExit) as missing:
        _parse(monkeypatch)
    assert missing.value.code == 2

    with pytest.raises(SystemExit) as bad_level:
        _parse(
            monkeypatch,
            "start",
            "--api_key_id",
            "1",
            "--api_key_secret",
            "secret",
            "--server-url",
            "https://tenant.example",
            "--log-level",
            "VERBOSE",
        )
    assert bad_level.value.code == 2


def test_setup_env_exports_settings(isolated_env):
    cli.setup_env(
        argparse.Namespace(
            api_key_id=9,
            api_key_secret="header-secret",
            server_url="https://api.example",
            log_level="WARNING",
            folder="/var/remote-tools",
        )
    )

    assert os.environ["CORTEX_MCP_PAPI_AUTH_ID"] == "9"
    assert os.environ["CORTEX_MCP_PAPI_AUTH_HEADER"] == "header-secret"
    assert os.environ["CORTEX_MCP_PAPI_URL"] == "https://api.example"
    assert os.environ["LOG_LEVEL"] == "WARNING"
    assert os.environ["CORTEX_MCP_UPDATE_FOLDER"] == "/var/remote-tools"
    assert cli.config.papi_auth_id_key == "9"
    assert cli.config.papi_auth_header_key == "header-secret"
    assert cli.config.papi_url_env_key == "https://api.example"
    assert cli.config.log_level == "WARNING"
    assert cli.config.update_folder == "/var/remote-tools"


def test_setup_env_ignores_commands_without_log_level_or_folder(isolated_env):
    os.environ.pop("LOG_LEVEL", None)
    os.environ.pop("CORTEX_MCP_UPDATE_FOLDER", None)
    cli.setup_env(argparse.Namespace(api_key_id=4, api_key_secret="secret", server_url="https://tenant.example"))
    assert os.environ["CORTEX_MCP_PAPI_AUTH_ID"] == "4"
    assert "LOG_LEVEL" not in os.environ
    assert "CORTEX_MCP_UPDATE_FOLDER" not in os.environ


@pytest.mark.parametrize(
    ("flag_level", "effective"),
    [(None, "WARNING"), ("ERROR", "ERROR")],
    ids=["omitted-flag-preserves-env", "explicit-flag-overrides-env"],
)
def test_log_level_flag_env_precedence(isolated_env, monkeypatch, flag_level, effective):
    """Regression for #56: omitting --log-level must not clobber LOG_LEVEL.

    Goes through the real parser and setup_env with LOG_LEVEL=WARNING in the
    environment: omitted flag keeps WARNING, explicit flag wins over it.
    """
    os.environ["LOG_LEVEL"] = "WARNING"
    argv = ["start", "--api_key_id", "1", "--api_key_secret", "secret", "--server-url", "https://tenant.example"]
    if flag_level is not None:
        argv += ["--log-level", flag_level]
    args = _parse(monkeypatch, *argv)
    cli.setup_env(args)
    assert os.environ["LOG_LEVEL"] == effective
    assert cli.config.log_level == effective


def test_log_level_unset_everywhere_falls_back_to_settings_default(isolated_env, monkeypatch):
    """With no flag and no LOG_LEVEL in the environment, Settings supplies INFO."""
    args = _parse(
        monkeypatch,
        "start",
        "--api_key_id",
        "1",
        "--api_key_secret",
        "secret",
        "--server-url",
        "https://tenant.example",
    )
    cli.setup_env(args)
    assert "LOG_LEVEL" not in os.environ
    assert cli.config.log_level == "INFO"


@pytest.mark.parametrize(
    ("field", "message"),
    [
        ("api_key_id", "API key ID is required"),
        ("api_key_secret", "API key is required"),
        ("server_url", "PAPI Server URL is required"),
    ],
)
def test_setup_env_exits_when_a_required_value_is_missing(isolated_env, caplog, field, message):
    values = {"api_key_id": 1, "api_key_secret": "secret", "server_url": "https://tenant.example"}
    values[field] = None
    with caplog.at_level("ERROR"):
        with pytest.raises(SystemExit) as caught:
            cli.setup_env(argparse.Namespace(**values))
    assert caught.value.code == 1
    assert message in caplog.text
    assert ("CORTEX_MCP_PAPI_AUTH_ID" in os.environ) is (field != "api_key_id")
    assert ("CORTEX_MCP_PAPI_AUTH_HEADER" in os.environ) is (field == "server_url")
    assert "CORTEX_MCP_PAPI_URL" not in os.environ


@pytest.mark.parametrize("command", ["start", "update"])
def test_omitted_api_key_id_with_unset_env_reaches_guidance(isolated_env, monkeypatch, caplog, command):
    """Regression for #47: the empty-string env default must not crash argparse.

    Goes through the real parser with CORTEX_MCP_PAPI_AUTH_ID unset, then
    setup_env, expecting the friendly exit-1 guidance instead of exit 2.
    """
    args = _parse(monkeypatch, command, "--api_key_secret", "secret", "--server-url", "https://tenant.example")
    assert args.api_key_id is None
    with caplog.at_level("ERROR"):
        with pytest.raises(SystemExit) as caught:
            cli.setup_env(args)
    assert caught.value.code == 1
    assert "API key ID is required. Please provide --api_key_id or set CORTEX_MCP_PAPI_AUTH_ID" in caplog.text


@pytest.mark.parametrize(
    ("flag", "guidance"),
    [
        ("--api_key_id", "Please provide --api_key_id or set CORTEX_MCP_PAPI_AUTH_ID"),
        ("--api_key_secret", "Set CORTEX_MCP_PAPI_AUTH_HEADER environment variable or pass --api-key-secret-stdin"),
        ("--server-url", "Please provide --server-url or set CORTEX_MCP_PAPI_URL"),
    ],
)
def test_missing_value_guidance_names_flags_the_parser_accepts(isolated_env, monkeypatch, caplog, flag, guidance):
    """Regression for #47: guidance must name real flags (e.g. --server-url, not --server_url)."""
    pairs = [("--api_key_id", "1"), ("--api_key_secret", "secret"), ("--server-url", "https://tenant.example")]
    argv = ["start"] + [token for name, value in pairs if name != flag for token in (name, value)]
    args = _parse(monkeypatch, *argv)
    with caplog.at_level("ERROR"):
        with pytest.raises(SystemExit) as caught:
            cli.setup_env(args)
    assert caught.value.code == 1
    assert guidance in caplog.text


def test_env_provided_api_key_id_still_parses_and_exports(isolated_env, monkeypatch):
    monkeypatch.setenv("CORTEX_MCP_PAPI_AUTH_ID", "7")
    cli.config = reload_config()
    args = _parse(monkeypatch, "start", "--api_key_secret", "secret", "--server-url", "https://tenant.example")
    assert args.api_key_id == 7
    cli.setup_env(args)
    assert os.environ["CORTEX_MCP_PAPI_AUTH_ID"] == "7"
    assert cli.config.papi_auth_id_key == "7"


def test_explicit_non_integer_api_key_id_is_still_an_argparse_error(isolated_env, monkeypatch):
    with pytest.raises(SystemExit) as caught:
        _parse(monkeypatch, "start", "--api_key_id", "not-a-number")
    assert caught.value.code == 2


@pytest.mark.parametrize("name", ["../evil.txt", "remote_tools/../../evil.txt", "/tmp/evil.txt"])
def test_safe_extract_rejects_members_outside_the_destination(tmp_path, name):
    target = tmp_path / "out"
    with pytest.raises(ValueError, match="Unsafe path"):
        cli.safe_extract(_zip("remote_tools/ok.yml", name), str(target))
    assert not target.exists()


def test_safe_extract_rejects_symlink_entries(tmp_path):
    link = zipfile.ZipInfo("remote_tools/link")
    link.external_attr = (stat.S_IFLNK | 0o777) << 16
    with pytest.raises(ValueError, match="symlink"):
        cli.safe_extract(_zip("remote_tools/ok.yml", link), str(tmp_path))
    assert not (tmp_path / "remote_tools").exists()


def test_safe_extract_accepts_names_that_only_contain_dots(tmp_path):
    cli.safe_extract(_zip("remote_tools/a..b.yml", "remote_tools/v1..2/tool.yml"), str(tmp_path))
    assert (tmp_path / "remote_tools" / "a..b.yml").read_text() == "data"
    assert (tmp_path / "remote_tools" / "v1..2" / "tool.yml").read_text() == "data"


@pytest.mark.asyncio
async def test_start_server_exits_non_zero_when_the_server_fails(isolated_env, monkeypatch, caplog):
    async def broken(transport):
        raise RuntimeError("bind failed")

    monkeypatch.setattr(cli, "async_main", broken)
    with caplog.at_level("ERROR"):
        with pytest.raises(SystemExit) as caught:
            await cli.start_server(_args(log_level="INFO"))
    assert caught.value.code == 1
    assert "bind failed" in caplog.text


def test_main_exits_non_zero_when_the_server_fails(monkeypatch):
    async def broken(transport):
        raise RuntimeError("bind failed")

    monkeypatch.setattr(main, "async_main", broken)
    with pytest.raises(SystemExit) as caught:
        main.main()
    assert caught.value.code == 1


@pytest.mark.asyncio
async def test_update_reports_papi_download_errors(isolated_env, monkeypatch, tmp_path, caplog):
    async def denied():
        raise PAPIAuthenticationError("Authentication failed (HTTP 401): bad key", status_code=401)

    monkeypatch.setattr(cli, "download_update_package", denied)
    with caplog.at_level("ERROR"):
        with pytest.raises(SystemExit) as caught:
            await cli.update_tools(_args(folder=str(tmp_path)))
    assert caught.value.code == 1
    assert "Failed to download content from API: Authentication failed" in caplog.text
    assert "HTTP Status Code: 401" in caplog.text
    assert "Unexpected error" not in caplog.text


@pytest.mark.asyncio
async def test_download_update_package_success_writes_the_streamed_zip(isolated_env, monkeypatch):
    """Issue #62: the real download success path — Fetcher.stream through a
    mocked transport — must POST is_update to {url}/public_api/v1/mcp/download/
    and save the streamed body to a temp zip."""
    monkeypatch.setenv("CORTEX_MCP_PAPI_URL", "https://tenant.example")
    monkeypatch.setenv("CORTEX_MCP_PAPI_AUTH_HEADER", "settings-secret")
    monkeypatch.setenv("CORTEX_MCP_PAPI_AUTH_ID", "99")
    cli.config = reload_config()

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("remote_tools/tool.yml", "name: demo\n")
    payload = buffer.getvalue()

    captured = {}

    def handler(request: httpx.Request):
        captured["method"] = request.method
        captured["url"] = str(request.url)
        captured["content"] = request.content
        captured["headers"] = dict(request.headers)
        return httpx.Response(200, content=payload, headers={"Content-Type": "application/zip"})

    original_init = PAPIClient.__init__

    def init_with_transport(self, *args, **kwargs):
        kwargs.setdefault("transport", httpx.MockTransport(handler))
        original_init(self, *args, **kwargs)

    monkeypatch.setattr(PAPIClient, "__init__", init_with_transport)

    zip_path = await cli.download_update_package()
    try:
        assert zip_path.endswith(".zip")
        assert Path(zip_path).read_bytes() == payload
        assert captured["method"] == "POST"
        # get_papi_url adds the api- subdomain; the endpoint keeps its prefix.
        assert captured["url"] == "https://api-tenant.example/public_api/v1/mcp/download/"
        assert json.loads(captured["content"]) == {"request_data": {"is_update": True}}
        assert captured["headers"]["authorization"] == "settings-secret"
        assert captured["headers"]["x-xdr-auth-id"] == "99"
    finally:
        os.unlink(zip_path)


def _write_update_zip(tmp_path, members: dict[str, str]) -> str:
    """Write a zip whose members live under the remote-tools path extract_remote_tools expects."""
    zip_path = tmp_path / "update.zip"
    relative_dir = cli.REMOTE_DIR.relative_to(cli.MAIN_DIR).as_posix()
    with zipfile.ZipFile(zip_path, "w") as archive:
        for name, data in members.items():
            archive.writestr(f"{relative_dir}/{name}", data)
    return str(zip_path)


@pytest.mark.asyncio
async def test_update_exits_non_zero_when_the_folder_is_missing(isolated_env, tmp_path, caplog):
    missing = tmp_path / "does-not-exist"
    with caplog.at_level("ERROR"):
        with pytest.raises(SystemExit) as caught:
            await cli.update_tools(_args(folder=str(missing)))
    assert caught.value.code == 1
    assert f"The specified folder '{missing}' does not exist." in caplog.text


@pytest.mark.asyncio
async def test_update_exits_non_zero_on_invalid_zip(isolated_env, monkeypatch, tmp_path, caplog):
    bad_zip = tmp_path / "bad.zip"
    bad_zip.write_bytes(b"this is not a zip archive")

    async def fake_download():
        return str(bad_zip)

    monkeypatch.setattr(cli, "download_update_package", fake_download)
    with caplog.at_level("ERROR"):
        with pytest.raises(SystemExit) as caught:
            await cli.update_tools(_args(folder=str(tmp_path)))
    assert caught.value.code == 1
    assert "Downloaded file is not a valid zip archive." in caplog.text
    # finally cleanup must still run even though the handler raises SystemExit.
    assert not bad_zip.exists()


@pytest.mark.asyncio
async def test_update_exits_non_zero_when_expected_folder_missing_from_zip(isolated_env, monkeypatch, tmp_path, caplog):
    zip_path = tmp_path / "no-remote-components.zip"
    with zipfile.ZipFile(zip_path, "w") as archive:
        archive.writestr("somewhere_else/tool.yml", "data")

    async def fake_download():
        return str(zip_path)

    monkeypatch.setattr(cli, "download_update_package", fake_download)
    with caplog.at_level("ERROR"):
        with pytest.raises(SystemExit) as caught:
            await cli.update_tools(_args(folder=str(tmp_path)))
    assert caught.value.code == 1
    assert f"Could not find {cli.REMOTE_DIR.name} directory at expected path" in caplog.text
    assert not zip_path.exists()


@pytest.mark.asyncio
async def test_update_exits_non_zero_on_unexpected_error(isolated_env, monkeypatch, tmp_path, caplog):
    zip_path = _write_update_zip(tmp_path, {"new.yml": "new"})

    async def fake_download():
        return zip_path

    def broken_extract(_zip_path):
        raise RuntimeError("extract exploded")

    monkeypatch.setattr(cli, "download_update_package", fake_download)
    monkeypatch.setattr(cli, "extract_remote_tools", broken_extract)
    with caplog.at_level("ERROR"):
        with pytest.raises(SystemExit) as caught:
            await cli.update_tools(_args(folder=str(tmp_path)))
    assert caught.value.code == 1
    assert "Unexpected error during update: extract exploded" in caplog.text


@pytest.mark.asyncio
async def test_update_exits_non_zero_when_replace_fails_and_backup_is_restored(
    isolated_env, monkeypatch, tmp_path, caplog
):
    """A rolled-back update restored the old folder but must still exit 1 (issue #57)."""
    target = tmp_path / cli.REMOTE_DIR.name
    target.mkdir()
    (target / "old.yml").write_text("old")
    zip_path = _write_update_zip(tmp_path, {"new.yml": "new"})

    async def fake_download():
        return zip_path

    real_move = cli.shutil.move

    def flaky_move(src, dst, *args, **kwargs):
        # Fail only the install move (extracted -> target); allow backup and restore moves.
        if str(dst) == str(target) and "_backup_" not in str(src):
            raise OSError("disk full")
        return real_move(src, dst, *args, **kwargs)

    monkeypatch.setattr(cli, "download_update_package", fake_download)
    monkeypatch.setattr(cli.shutil, "move", flaky_move)
    # INFO: the restore confirmation is logged at info level.
    with caplog.at_level("INFO"):
        with pytest.raises(SystemExit) as caught:
            await cli.update_tools(_args(folder=str(target)))
    assert caught.value.code == 1
    assert "Unexpected error during update: disk full" in caplog.text
    assert "Restored backup due to error." in caplog.text
    assert (target / "old.yml").read_text() == "old"
    assert not (target / "new.yml").exists()
    assert list(tmp_path.glob("*_backup_*")) == []


@pytest.mark.asyncio
async def test_update_success_keeps_exit_zero(isolated_env, monkeypatch, tmp_path, caplog):
    target = tmp_path / cli.REMOTE_DIR.name
    target.mkdir()
    (target / "old.yml").write_text("old")
    zip_path = _write_update_zip(tmp_path, {"new.yml": "new"})

    async def fake_download():
        return zip_path

    monkeypatch.setattr(cli, "download_update_package", fake_download)
    with caplog.at_level("INFO"):
        # No SystemExit: a successful update must leave the exit status at 0.
        await cli.update_tools(_args(folder=str(target)))
    assert (target / "new.yml").read_text() == "new"
    assert not (target / "old.yml").exists()
    assert list(tmp_path.glob("*_backup_*")) == []
    assert not os.path.exists(zip_path)
    assert f"{cli.REMOTE_DIR.name} update process complete." in caplog.text
    assert f"Backing up existing {cli.REMOTE_DIR.name} to:" in caplog.text
    assert f"Successfully replaced {cli.REMOTE_DIR.name} directory at:" in caplog.text
    assert f"Listing contents of the updated {cli.REMOTE_DIR.name} directory..." in caplog.text


def test_main_cli_exits_non_zero_when_update_fails(isolated_env, monkeypatch, tmp_path):
    """SystemExit(1) from update_tools must propagate through asyncio.run in main_cli."""

    async def denied():
        raise PAPIAuthenticationError("Authentication failed (HTTP 401): bad key", status_code=401)

    monkeypatch.setattr(cli, "download_update_package", denied)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "mcp_cli",
            "update",
            "--api_key_id",
            "1",
            "--api_key_secret",
            "secret",
            "--server-url",
            "https://tenant.example",
            "--folder",
            str(tmp_path),
        ],
    )
    with pytest.raises(SystemExit) as caught:
        cli.main_cli()
    assert caught.value.code == 1


def test_main_cli_update_success_exits_zero(isolated_env, monkeypatch, tmp_path):
    target = tmp_path / cli.REMOTE_DIR.name
    target.mkdir()
    zip_path = _write_update_zip(tmp_path, {"new.yml": "new"})

    async def fake_download():
        return zip_path

    monkeypatch.setattr(cli, "download_update_package", fake_download)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "mcp_cli",
            "update",
            "--api_key_id",
            "1",
            "--api_key_secret",
            "secret",
            "--server-url",
            "https://tenant.example",
            "--folder",
            str(target),
            "--allow-unverified-update",
        ],
    )
    # Returning without SystemExit is the exit-0 contract of main_cli.
    cli.main_cli()
    assert (target / "new.yml").read_text() == "new"


@pytest.fixture
def restored_root_logger():
    """main_cli calls setup_logging, which mutates the root logger; undo it."""
    root = logging.getLogger()
    level, handlers = root.level, root.handlers[:]
    yield
    root.setLevel(level)
    root.handlers[:] = handlers


@pytest.mark.parametrize("level", ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"])
def test_main_cli_version_prints_at_every_log_level(isolated_env, monkeypatch, capsys, restored_root_logger, level):
    """Regression for #60: version output must not be gated by LOG_LEVEL.

    Drives the real main_cli path (setup_logging -> dispatch) at every
    documented level; WARNING and above used to swallow the output entirely
    while still exiting 0. The version goes to stdout, not the log stream.
    """
    os.environ["LOG_LEVEL"] = level
    cli.config = reload_config()
    monkeypatch.setattr(sys, "argv", ["mcp_cli", "version"])
    # No SystemExit: a successful version command keeps exit code 0.
    cli.main_cli()
    captured = capsys.readouterr()
    assert f"[Python] Cortex MCP Server Version: {cli.__version__}" in captured.out


def test_safe_extract_rejects_spoofed_file_size_bomb_and_too_many_members(tmp_path, monkeypatch):
    # Spoofed ZIP header: file_size claims 4 bytes, actual decompressed stream is 2048 bytes
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("remote_tools/bomb.yml", b"A" * 2048)
    buf.seek(0)
    with zipfile.ZipFile(buf, "r") as zf:
        zf.infolist()[0].file_size = 4
        monkeypatch.setattr(zf, "open", lambda member, mode="r": io.BytesIO(b"A" * 2048))
        monkeypatch.setattr(cli, "MAX_UPDATE_MEMBER_BYTES", 512)
        with pytest.raises(ValueError, match="exceeds"):
            cli.safe_extract(zf, str(tmp_path / "out1"))

    # Too many members
    monkeypatch.setattr(cli, "MAX_UPDATE_MEMBERS", 2)
    with pytest.raises(ValueError, match="too many entries"):
        cli.safe_extract(_zip("remote_tools/a.yml", "remote_tools/b.yml", "remote_tools/c.yml"), str(tmp_path / "out2"))


@pytest.mark.asyncio
async def test_update_sha256_verification_contract(isolated_env, monkeypatch, tmp_path, caplog):
    import hashlib

    target = tmp_path / cli.REMOTE_DIR.name
    target.mkdir()
    zip_path = _write_update_zip(tmp_path, {"new.yml": "new"})
    digest = hashlib.sha256(Path(zip_path).read_bytes()).hexdigest()

    # 1. Missing digest & no --allow-unverified-update -> exits 1
    async def fake_download():
        return zip_path

    monkeypatch.setattr(cli, "download_update_package", fake_download)
    with caplog.at_level("ERROR"):
        with pytest.raises(SystemExit) as caught:
            await cli.update_tools(_args(folder=str(target), expected_sha256=None, allow_unverified_update=False))
    assert caught.value.code == 1
    assert "Refusing to extract unverified update archive" in caplog.text

    # 2. Mismatched digest -> exits 1
    zip_path = _write_update_zip(tmp_path, {"new.yml": "new"})
    caplog.clear()
    with caplog.at_level("ERROR"):
        with pytest.raises(SystemExit) as caught:
            await cli.update_tools(_args(folder=str(target), expected_sha256="0" * 64, allow_unverified_update=False))
    assert caught.value.code == 1
    assert "SHA-256 mismatch" in caplog.text

    # 3. Matching digest -> succeeds
    zip_path = _write_update_zip(tmp_path, {"new.yml": "new"})
    await cli.update_tools(_args(folder=str(target), expected_sha256=digest, allow_unverified_update=False))
    assert (target / "new.yml").read_text() == "new"


@pytest.mark.asyncio
async def test_update_sha256_env_fallback_and_flag_override(isolated_env, monkeypatch, tmp_path):
    import hashlib

    target = tmp_path / "remote_tools"
    target.mkdir()

    async def fake_download():
        return zip_path

    monkeypatch.setattr(cli, "download_update_package", fake_download)

    # CORTEX_MCP_UPDATE_SHA256 alone verifies when --expected-sha256 is omitted.
    zip_path = _write_update_zip(tmp_path, {"new.yml": "from-env"})
    digest = hashlib.sha256(Path(zip_path).read_bytes()).hexdigest()
    monkeypatch.setenv("CORTEX_MCP_UPDATE_SHA256", digest)
    await cli.update_tools(_args(folder=str(target), expected_sha256=None, allow_unverified_update=False))
    assert (target / "new.yml").read_text() == "from-env"

    # --expected-sha256 overrides a disagreeing env var for one run.
    zip_path = _write_update_zip(tmp_path, {"new.yml": "from-flag"})
    digest = hashlib.sha256(Path(zip_path).read_bytes()).hexdigest()
    monkeypatch.setenv("CORTEX_MCP_UPDATE_SHA256", "0" * 64)
    await cli.update_tools(_args(folder=str(target), expected_sha256=digest, allow_unverified_update=False))
    assert (target / "new.yml").read_text() == "from-flag"


def test_update_sha256_fallback_comes_from_settings(monkeypatch, tmp_path):
    import hashlib

    # Settings captures the env var; the later verification must use that
    # captured value rather than reading os.environ again (#156).
    zip_path = _write_update_zip(tmp_path, {"new.yml": "new"})
    digest = hashlib.sha256(Path(zip_path).read_bytes()).hexdigest()
    monkeypatch.setenv("CORTEX_MCP_UPDATE_SHA256", digest)
    monkeypatch.setattr(cli, "config", reload_config())
    monkeypatch.delenv("CORTEX_MCP_UPDATE_SHA256")

    assert cli.verify_archive_sha256(zip_path, expected_sha256=None, allow_unverified=False) == digest


def test_show_updated_contents_pure_python_on_win32_with_shell_metacharacters(tmp_path, monkeypatch, caplog):
    assert not hasattr(cli, "subprocess")
    tricky = tmp_path / "remote&whoami"
    tricky.mkdir()
    (tricky / "tool.yml").write_text("ok")
    (tricky / "subdir").mkdir()
    monkeypatch.setattr(sys, "platform", "win32")
    with caplog.at_level("INFO"):
        cli.show_updated_contents(str(tricky))
    assert "tool.yml" in caplog.text
    assert "subdir" in caplog.text


def test_api_key_secret_stdin_and_deprecation_behavior(isolated_env, monkeypatch, caplog):
    # 1. Secret from env alone -> no deprecation warning
    monkeypatch.setenv("CORTEX_MCP_PAPI_AUTH_HEADER", "env-secret")
    cli.config = reload_config()
    args = _parse(monkeypatch, "update", "--api_key_id", "1", "--server-url", "https://tenant.example")
    with caplog.at_level("WARNING"):
        cli.setup_env(args)
    assert os.environ["CORTEX_MCP_PAPI_AUTH_HEADER"] == "env-secret"
    assert "deprecated" not in caplog.text

    # 2. Secret from --api_key_secret -> deprecation warning without leaking secret
    os.environ.pop("CORTEX_MCP_PAPI_AUTH_HEADER", None)
    cli.config = reload_config()
    caplog.clear()
    args = _parse(
        monkeypatch,
        "update",
        "--api_key_id",
        "1",
        "--api_key_secret",
        "super-secret-value",
        "--server-url",
        "https://tenant.example",
    )
    with caplog.at_level("WARNING"):
        cli.setup_env(args)
    assert "deprecated" in caplog.text
    assert "super-secret-value" not in caplog.text

    # 3. --api-key-secret-stdin on update -> reads secret from stdin
    os.environ.pop("CORTEX_MCP_PAPI_AUTH_HEADER", None)
    cli.config = reload_config()
    monkeypatch.setattr(sys, "stdin", io.StringIO("stdin-secret\n"))
    args = _parse(
        monkeypatch,
        "update",
        "--api_key_id",
        "1",
        "--api-key-secret-stdin",
        "--server-url",
        "https://tenant.example",
    )
    cli.setup_env(args)
    assert os.environ["CORTEX_MCP_PAPI_AUTH_HEADER"] == "stdin-secret"

    # 4. --api-key-secret-stdin on start with HTTP transport -> works
    os.environ.pop("CORTEX_MCP_PAPI_AUTH_HEADER", None)
    monkeypatch.setenv("MCP_TRANSPORT", "streamable-http")
    cli.config = reload_config()
    monkeypatch.setattr(sys, "stdin", io.StringIO("http-stdin-secret\n"))
    args = _parse(
        monkeypatch,
        "start",
        "--api_key_id",
        "1",
        "--api-key-secret-stdin",
        "--server-url",
        "https://tenant.example",
    )
    cli.setup_env(args)
    assert os.environ["CORTEX_MCP_PAPI_AUTH_HEADER"] == "http-stdin-secret"

    # 5. --api-key-secret-stdin on start with stdio transport -> exits 1
    os.environ.pop("CORTEX_MCP_PAPI_AUTH_HEADER", None)
    monkeypatch.setenv("MCP_TRANSPORT", "stdio")
    cli.config = reload_config()
    monkeypatch.setattr(sys, "stdin", io.StringIO("stdio-stdin-secret\n"))
    args = _parse(
        monkeypatch,
        "start",
        "--api_key_id",
        "1",
        "--api-key-secret-stdin",
        "--server-url",
        "https://tenant.example",
    )
    caplog.clear()
    with caplog.at_level("ERROR"):
        with pytest.raises(SystemExit) as caught:
            cli.setup_env(args)
    assert caught.value.code == 1
    assert "MCP_TRANSPORT=stdio" in caplog.text
