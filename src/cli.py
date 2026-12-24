import argparse
import asyncio
import hashlib
import hmac
import io
import json
import logging
import os
import shutil
import stat
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Optional

from config.config import Settings, get_config, reload_config
from entities.exceptions import PAPIClientError
from main import async_main
from pkg.setup_logging import setup_logging
from pkg.util import MAIN_DIR, REMOTE_DIR
from usecase.fetcher import Fetcher, get_papi_url
from version import __version__

config = get_config()
logger = logging.getLogger("CORTEX MCP CLI")

MAX_UPDATE_MEMBERS = 500
MAX_UPDATE_MEMBER_BYTES = 16 * 1024 * 1024  # 16 MiB
MAX_UPDATE_TOTAL_BYTES = 64 * 1024 * 1024  # 64 MiB
_EXTRACT_CHUNK_SIZE = 65536

# --- CLI Setup Functions ---


def setup_api_arguments(subparser: argparse.ArgumentParser):
    """
    Add API-related arguments to a subparser.

    Args:
        subparser: The argparse subparser to add arguments to
    """
    subparser.add_argument(
        "--api_key_id",
        type=int,
        # argparse applies `type` to string defaults, so the config's "" (env
        # unset) would crash with "invalid int value: ''" before setup_env can
        # print its guidance. None skips conversion; setup_env validates it.
        default=config.papi_auth_id_key or None,
        help="The ID of the api key (default: environment variable: CORTEX_MCP_PAPI_AUTH_ID).",
    )
    subparser.add_argument(
        "--api_key_secret",
        type=str,
        default=None,
        help="The API key (deprecated: visible in process list; prefer CORTEX_MCP_PAPI_AUTH_HEADER or --api-key-secret-stdin).",
    )
    subparser.add_argument(
        "--api-key-secret-stdin",
        action="store_true",
        default=False,
        help="Read the API key secret from standard input (one line). Cannot be used with stdio transport on 'start'.",
    )
    subparser.add_argument(
        "--server-url",
        type=str,
        default=config.papi_url_env_key,
        help="The server url (default: environment variable: CORTEX_MCP_PAPI_URL).",
    )
    subparser.add_argument(
        "--key-type",
        choices=["standard", "advanced"],
        default=None,
        help="API key type: 'standard' (default) or 'advanced' (default: environment variable: CORTEX_MCP_PAPI_KEY_TYPE).",
    )


def setup_commands(subparsers: argparse._SubParsersAction):
    """
    Defines the CLI commands, their arguments, and the functions they call.
    This function fulfills the "commands" part of your request.

    Args:
        subparsers: The argparse subparsers object to add commands to
    """
    # --- 'start' command ---
    start_parser: argparse.ArgumentParser = subparsers.add_parser("start", help="Start the MCP server.")
    setup_api_arguments(start_parser)
    start_parser.add_argument(
        "--log-level",
        # default=None so omitting the flag leaves LOG_LEVEL from env/.env
        # untouched (setup_env exports only when set). The help text derives
        # its fallback from the Settings default so the two cannot drift (#56).
        help=f"Log level (default: environment variable LOG_LEVEL, otherwise {Settings.model_fields['log_level'].default}).",
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        default=None,
    )

    start_parser.set_defaults(func=start_server)

    # --- 'update' command ---
    update_parser: argparse.ArgumentParser = subparsers.add_parser(
        "update", help=f"Update a folder containing cortex content (default is {REMOTE_DIR.name} folder)."
    )
    setup_api_arguments(update_parser)

    update_parser.add_argument(
        "--folder",
        default=config.update_folder,
        type=str,
        help=(
            f"The path to the content folder to be updated (default: {config.update_folder}; "
            "environment variable: CORTEX_MCP_UPDATE_FOLDER)."
        ),
    )
    update_parser.add_argument(
        "--expected-sha256",
        type=str,
        default=None,
        help="Expected SHA-256 hex digest of the update archive (default: environment variable: CORTEX_MCP_UPDATE_SHA256).",
    )
    update_parser.add_argument(
        "--allow-unverified-update",
        action="store_true",
        default=False,
        help="Explicitly allow extracting an update archive without SHA-256 verification when no digest is available.",
    )
    update_parser.set_defaults(func=update_tools)

    # --- 'version' command ---
    version_parser: argparse.ArgumentParser = subparsers.add_parser("version", help="display version information.")
    version_parser.set_defaults(func=display_version)


def setup_env(args: argparse.Namespace):
    """
    Setup environment variables for MCP server configuration.

    Args:
        args: Parsed command line arguments

    Raises:
        SystemExit: If required arguments are missing
    """
    global config

    # Validate required API key arguments
    if not args.api_key_id:
        logger.error(
            "[Python] Error: API key ID is required. Please provide --api_key_id or set CORTEX_MCP_PAPI_AUTH_ID environment variable."
        )
        sys.exit(1)
    os.environ["CORTEX_MCP_PAPI_AUTH_ID"] = str(args.api_key_id)

    if getattr(args, "api_key_secret_stdin", False) and args.api_key_secret is not None:
        logger.error("[Python] Error: --api-key-secret-stdin and --api_key_secret cannot be used together.")
        sys.exit(1)

    if getattr(args, "api_key_secret_stdin", False):
        if getattr(args, "command", None) == "start":
            from main import resolve_transport

            try:
                effective_transport = resolve_transport(os.environ.get("MCP_TRANSPORT", config.mcp_transport))
            except ValueError as exc:
                logger.error(f"[Python] Error: {exc}")
                sys.exit(1)
            if effective_transport == "stdio":
                logger.error(
                    "[Python] Error: --api-key-secret-stdin cannot be used with 'start' when MCP_TRANSPORT=stdio "
                    "because stdio uses standard input for MCP JSON-RPC. Use CORTEX_MCP_PAPI_AUTH_HEADER instead."
                )
                sys.exit(1)
        secret = sys.stdin.readline().rstrip("\r\n")
    elif args.api_key_secret is not None:
        if args.api_key_secret:
            logger.warning(
                "[Python] Warning: --api_key_secret is deprecated because command-line arguments are exposed in "
                "the OS process table. Use CORTEX_MCP_PAPI_AUTH_HEADER or --api-key-secret-stdin instead."
            )
        secret = args.api_key_secret
    else:
        secret = os.environ.get("CORTEX_MCP_PAPI_AUTH_HEADER", "") or config.papi_auth_header_key

    if not secret:
        logger.error(
            "[Python] Error: API key is required. Set CORTEX_MCP_PAPI_AUTH_HEADER environment variable or pass --api-key-secret-stdin."
        )
        sys.exit(1)
    os.environ["CORTEX_MCP_PAPI_AUTH_HEADER"] = secret

    if not args.server_url:
        logger.error(
            "[Python] Error: PAPI Server URL is required. Please provide --server-url or set CORTEX_MCP_PAPI_URL environment variable."
        )
        sys.exit(1)
    os.environ["CORTEX_MCP_PAPI_URL"] = args.server_url

    if hasattr(args, "log_level") and args.log_level:
        os.environ["LOG_LEVEL"] = args.log_level

    if hasattr(args, "key_type") and args.key_type:
        os.environ["CORTEX_MCP_PAPI_KEY_TYPE"] = args.key_type

    if hasattr(args, "folder") and args.folder:
        os.environ["CORTEX_MCP_UPDATE_FOLDER"] = args.folder

    config = reload_config()


def parse_args() -> argparse.Namespace:
    """
    Sets up the argument parser and parses the command-line arguments.

    Returns:
        Parsed command line arguments
    """
    parser: argparse.ArgumentParser = argparse.ArgumentParser(
        prog="mcp_cli",
        description="A command-line interface for managing the Cortex MCP application.",
        epilog="For help with a specific command, type: mcp_cli <command> --help",
    )
    subparsers: argparse._SubParsersAction = parser.add_subparsers(
        dest="command", required=True, help="Available commands"
    )
    setup_commands(subparsers)
    return parser.parse_args()


# --- Action Implementations ---


async def start_server(args: argparse.Namespace):
    """
    Contains the logic for the 'start' command.

    Args:
        args: Parsed command line arguments
    """
    setup_env(args)
    logger.info(
        "--- Starting MCP Server ---",
    )
    try:
        await async_main(config.mcp_transport)
    except asyncio.CancelledError:
        logger.error("\n[Python] Server closed successfully.")
    except KeyboardInterrupt:
        logger.error("\n[Python] Server interrupted by user.")
    except Exception as error:
        logger.error(f"\n[Shell] Failed to execute the MCP server as expected: {error}")
        sys.exit(1)


# --- Update Folder Helper Functions ---


async def download_update_package() -> str:
    """
    Downloads the update package from the Cortex API.

    Returns:
        Path to the downloaded temporary zip file

    Raises:
        PAPIClientError: If the download fails
    """
    logger.info("[Python] Requesting content update from Cortex API...")

    url = get_papi_url(config.papi_url_env_key)
    download_endpoint: str = f"{url}/public_api/v1/mcp/download/"

    fetcher: Fetcher = Fetcher(
        url=url,
        api_key_id=config.papi_auth_id_key,
        api_key=config.papi_auth_header_key,
        key_type=config.papi_key_type,
    )

    # Send POST request to download the zip file
    response: io.BytesIO = await fetcher.send_request(
        path=download_endpoint, data=json.dumps({"request_data": {"is_update": True}}), stream=True
    )

    logger.info("[Python] Download successful. Saving to temporary file...")

    # Create a temporary file to store the downloaded zip
    with tempfile.NamedTemporaryFile(delete=False, suffix=".zip") as temp_zip:
        temp_zip_path: str = temp_zip.name
        temp_zip.write(response.read())

    return temp_zip_path


def verify_archive_sha256(
    zip_path: str,
    *,
    expected_sha256: str | None,
    allow_unverified: bool,
) -> str:
    """Verify the SHA-256 digest of a downloaded update archive before extraction."""
    hasher = hashlib.sha256()
    with open(zip_path, "rb") as archive_file:
        while True:
            chunk = archive_file.read(_EXTRACT_CHUNK_SIZE)
            if not chunk:
                break
            hasher.update(chunk)
    actual = hasher.hexdigest().lower()

    expected = (
        (expected_sha256 if expected_sha256 is not None else os.environ.get("CORTEX_MCP_UPDATE_SHA256", ""))
        .strip()
        .lower()
    )
    if expected:
        if len(expected) != 64 or not all(c in "0123456789abcdef" for c in expected):
            raise ValueError("Invalid --expected-sha256 format: must be a 64-character hexadecimal SHA-256 digest.")
        if not hmac.compare_digest(actual, expected):
            raise ValueError(f"Update archive SHA-256 mismatch: expected {expected}, got {actual}")
        return actual

    if not allow_unverified:
        raise ValueError(
            f"Refusing to extract unverified update archive (sha256={actual}). "
            f"Pass --expected-sha256 {actual} (or set CORTEX_MCP_UPDATE_SHA256) after verifying the digest, "
            "or pass --allow-unverified-update to bypass integrity verification."
        )

    logger.warning(
        f"[Python] Warning: Extracting update archive without SHA-256 verification "
        f"(--allow-unverified-update; sha256={actual})."
    )
    return actual


def safe_extract(zip_ref: zipfile.ZipFile, extract_to: str):
    """
    Extracts the contents of the zip file from the Cortex MCP server ZIP file.
    Includes prevention against zip slip, symlink escapes, and decompression bombs.

    Every member must resolve inside ``extract_to``. Symlink entries are rejected.
    Actual decompressed bytes are counted during streaming extraction so spoofed
    ZIP headers cannot bypass size limits.

    Args:
        zip_ref: Cortex MCP server ZIP file.
        extract_to: Path to the directory to extract the zip file.
    """
    destination = Path(extract_to).resolve()
    members = zip_ref.infolist()
    if len(members) > MAX_UPDATE_MEMBERS:
        raise ValueError(f"Archive contains too many entries ({len(members)} > {MAX_UPDATE_MEMBERS})")

    for member in members:
        if not (destination / member.filename).resolve().is_relative_to(destination):
            raise ValueError(f"Unsafe path: {member.filename}")
        # The high 16 bits of external_attr hold the unix mode. A symlink can redirect later writes.
        if stat.S_ISLNK(member.external_attr >> 16):
            raise ValueError(f"Unsafe symlink: {member.filename}")
        if member.file_size > MAX_UPDATE_MEMBER_BYTES:
            raise ValueError(
                f"Archive member '{member.filename}' size ({member.file_size} bytes) exceeds the "
                f"{MAX_UPDATE_MEMBER_BYTES} byte cap."
            )

    total_bytes = 0
    for member in members:
        target = (destination / member.filename).resolve()
        if member.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        member_bytes = 0
        with zip_ref.open(member, "r") as src, open(target, "wb") as dst:
            while True:
                chunk = src.read(_EXTRACT_CHUNK_SIZE)
                if not chunk:
                    break
                member_bytes += len(chunk)
                total_bytes += len(chunk)
                if member_bytes > MAX_UPDATE_MEMBER_BYTES:
                    raise ValueError(
                        f"Archive member '{member.filename}' exceeds the {MAX_UPDATE_MEMBER_BYTES} byte cap."
                    )
                if total_bytes > MAX_UPDATE_TOTAL_BYTES:
                    raise ValueError(f"Archive total extracted size exceeds the {MAX_UPDATE_TOTAL_BYTES} byte cap.")
                dst.write(chunk)


def extract_remote_tools(zip_path: str) -> tuple[str, str]:
    """
    Extracts the zip file and returns the path to the remote_components directory.

    Args:
        zip_path: Path to the zip file to extract

    Returns:
        Tuple containing (temp_extract_dir, extracted remote_components path)

    Raises:
        zipfile.BadZipFile: If the zip file is invalid
        FileNotFoundError: If the remote_components directory is not found
    """
    logger.info("[Python] Extracting content...")

    # Create temporary directory for extraction
    temp_extract_dir: str = tempfile.mkdtemp()

    # Extract the zip file to temporary directory
    with zipfile.ZipFile(zip_path, "r") as zip_ref:
        safe_extract(zip_ref, temp_extract_dir)

    # Define the known path to remote components in the extracted content
    extracted_remote_tools_path: str = os.path.join(temp_extract_dir, REMOTE_DIR.relative_to(MAIN_DIR).as_posix())

    if not os.path.exists(extracted_remote_tools_path):
        raise FileNotFoundError(
            f"Could not find {REMOTE_DIR.name} directory at expected path: {extracted_remote_tools_path}"
        )

    logger.info(f"[Python] Found {REMOTE_DIR.name} directory at: {extracted_remote_tools_path}")
    return temp_extract_dir, extracted_remote_tools_path


def backup_existing_remote_tools(target_path: str) -> Optional[str]:
    """
    Creates a backup of the existing remote_components directory.

    Args:
        target_path: Path to the target remote_components directory

    Returns:
        Path to the backup directory, or None if no backup was needed
    """
    if not os.path.exists(target_path):
        return None

    backup_path: str = f"{target_path}_backup_{int(time.time())}"
    logger.info(f"[Python] Backing up existing {Path(target_path).name} to: {backup_path}")
    shutil.move(target_path, backup_path)
    return backup_path


def replace_remote_tools(extracted_path: str, target_path: str, backup_path: Optional[str] = None):
    """
    Replaces the target remote_components directory with the extracted one.

    Args:
        extracted_path: Path to the extracted remote_components directory
        target_path: Path where the remote_components directory should be placed
        backup_path: Path to the backup directory for rollback (optional)

    Raises:
        Exception: If the replacement fails, will attempt to restore backup
    """
    try:
        # Ensure the parent directory exists
        os.makedirs(os.path.dirname(target_path), exist_ok=True)

        # Move the new remote_components directory to the target location
        shutil.move(extracted_path, target_path)
        logger.info(f"[Python] Successfully replaced {Path(target_path).name} directory at: {target_path}")

        # Remove backup if everything succeeded
        if backup_path and os.path.exists(backup_path):
            shutil.rmtree(backup_path)
            logger.info("[Python] Removed backup directory.")

    except Exception as e:
        # Restore backup if something went wrong
        if backup_path and os.path.exists(backup_path):
            if os.path.exists(target_path):
                shutil.rmtree(target_path)
            shutil.move(backup_path, target_path)
            logger.info("[Python] Restored backup due to error.")
        raise e


def show_updated_contents(target_path: str):
    """
    Displays the contents of the updated remote_components directory.

    Args:
        target_path: Path to the remote_components directory
    """
    logger.info(f"\n[Python] Listing contents of the updated {Path(target_path).name} directory...")
    try:
        entries = sorted(Path(target_path).iterdir(), key=lambda entry: entry.name)
        for entry in entries:
            kind = "dir" if entry.is_dir() else "file"
            size = entry.stat().st_size
            logger.info(f"  [{kind}] {size:>10}  {entry.name}")
    except OSError as e:
        logger.error(f"[Python] Error: Could not list directory '{target_path}': {e}")


def cleanup_temp_files(temp_zip_path: Optional[str] = None, temp_extract_dir: Optional[str] = None):
    """
    Cleans up temporary files and directories.

    Args:
        temp_zip_path: Path to temporary zip file (optional)
        temp_extract_dir: Path to temporary extraction directory (optional)
    """
    logger.info("\n[Python] Cleaning up temporary files...")

    if temp_zip_path and os.path.exists(temp_zip_path):
        try:
            os.unlink(temp_zip_path)
            logger.info("[Python] Temporary zip file cleaned up.")
        except OSError as e:
            logger.error(f"[Python] Warning: Could not remove temporary file {temp_zip_path}: {e}")

    if temp_extract_dir and os.path.exists(temp_extract_dir):
        try:
            shutil.rmtree(temp_extract_dir)
            logger.info("[Python] Temporary extraction directory cleaned up.")
        except OSError as e:
            logger.warning(f"[Python] Warning: Could not remove temporary directory {temp_extract_dir}: {e}")


async def update_tools(args: argparse.Namespace):
    """
    Contains the logic for the 'update' command.
    Updates the remote_components directory with content from the Cortex API.

    Args:
        args: Parsed command line arguments

    Raises:
        SystemExit: With code 1 on any failure, mirroring the 'start' command
            so shells and CI can observe a failed update. The finally block
            still cleans up temporary files because SystemExit is not caught
            by the Exception handlers below.
    """
    setup_env(args)
    logger.info("--- Updating Content Folder ---")

    # Define the target remote_components path in the filesystem
    target_remote_tools_path: str = config.update_folder
    logger.info(f"[Python] Validating path: {target_remote_tools_path}...")
    if not os.path.isdir(target_remote_tools_path):
        logger.error(f"[Python] Error: The specified folder '{target_remote_tools_path}' does not exist.")
        sys.exit(1)

    logger.info("[Python] cortex tools directory detected. Commencing update...")

    temp_zip_path: Optional[str] = None
    temp_extract_dir: Optional[str] = None

    try:
        # Download the update package
        temp_zip_path = await download_update_package()

        # Verify archive SHA-256 before extraction
        verify_archive_sha256(
            temp_zip_path,
            expected_sha256=getattr(args, "expected_sha256", None),
            allow_unverified=bool(getattr(args, "allow_unverified_update", False)),
        )

        # Extract and locate remote_components directory
        temp_extract_dir, extracted_remote_tools_path = extract_remote_tools(temp_zip_path)

        # Backup existing remote_components directory
        backup_path: Optional[str] = backup_existing_remote_tools(target_remote_tools_path)

        # Replace with new remote_components directory
        replace_remote_tools(extracted_remote_tools_path, target_remote_tools_path, backup_path)

        # Show the updated contents
        show_updated_contents(target_remote_tools_path)

        logger.info(f"\n[Python] {Path(target_remote_tools_path).name} update process complete.")

    except PAPIClientError as e:
        # The message already carries the response body.
        logger.error(f"[Python] Error: Failed to download content from API: {e}")
        if e.status_code is not None:
            logger.error(f"[Python] HTTP Status Code: {e.status_code}")
        sys.exit(1)
    except zipfile.BadZipFile:
        logger.error("[Python] Error: Downloaded file is not a valid zip archive.")
        sys.exit(1)
    except FileNotFoundError as e:
        logger.error(f"[Python] Error: {e}")
        sys.exit(1)
    except Exception as e:
        logger.error(f"[Python] Unexpected error during update: {e}")
        sys.exit(1)
    finally:
        # Always clean up temporary files
        cleanup_temp_files(temp_zip_path, temp_extract_dir)


async def display_version(_: argparse.Namespace):
    # The version is the command's output, not a log record: print to stdout
    # so the configured LOG_LEVEL (root logger, set by setup_logging before
    # dispatch) can never suppress it (#60). Log records stay on stderr.
    print(f"[Python] Cortex MCP Server Version: {__version__}")


def main_cli():
    """
    Main entry point for the CLI script.
    """
    setup_logging(config)
    args: argparse.Namespace = parse_args()
    try:
        asyncio.run(args.func(args))
    except KeyboardInterrupt:
        logger.info("\n[Python] Application interrupted by user.")
    except Exception as e:
        logger.error(f"\n[Python] Application error: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main_cli()
