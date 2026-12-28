# Cortex MCP CLI

A command-line interface for managing the Cortex MCP (Model Context Protocol) application.

## Table of Contents
- [Overview](#overview)
- [Installation](#installation)
- [Commands](#commands)
- [Environment Variables](#environment-variables)
- [Usage Examples](#usage-examples)
- [Configuration Priority](#configuration-priority)
- [Troubleshooting](#troubleshooting)
- [Help](#help)

## Overview

This CLI provides three main commands:
- `start`: Start the MCP server
- `update`: Update cortex content tools from the Cortex API  
- `version`: Display the current version of the Cortex MCP Server

## Installation

See the root [README Quickstart](../README.md#quickstart) for prerequisites and full setup. Two install paths are supported:

- **Local / Poetry:** install dependencies with `poetry install`, copy `.env.example` to `.env`, and run the CLI with `poetry run python src/cli.py start`.
- **Docker (recommended):** run the published image `ghcr.io/reversethrottle/cortex-mcp:latest` with `docker run --env-file /path/to/.env -i --rm ghcr.io/reversethrottle/cortex-mcp:latest`, or build it from this repo with `docker build -t cortex-mcp .`.

## Commands

### start
Start the MCP server with specified configuration.

```bash
python src/cli.py start [OPTIONS]
```

**Options:**
- `--api_key_id <ID>`: The ID of the API key 
- `--api-key-secret-stdin`: Read the API key secret from standard input (one line; cannot be used with `MCP_TRANSPORT=stdio`)
- `--api_key_secret <SECRET>`: (Deprecated) The API key secret; prefer `CORTEX_MCP_PAPI_AUTH_HEADER` or `--api-key-secret-stdin`
- `--server-url <URL>`: The Cortex PAPI server URL
- `--key-type <TYPE>`: API key type (choices: standard, advanced, default: standard; falls back to `CORTEX_MCP_PAPI_KEY_TYPE`)
- `--log-level <LEVEL>`: Log level (choices: DEBUG, INFO, WARNING, ERROR, CRITICAL, default: INFO)

### update
Update a folder containing cortex content (default is remote_components folder).

> **Note:** The remote_components folder contains MCP components that are managed by Cortex remote repositories.

```bash
python src/cli.py update [OPTIONS]
```

**Options:**
- `--api_key_id <ID>`: The ID of the API key 
- `--api-key-secret-stdin`: Read the API key secret from standard input (one line)
- `--api_key_secret <SECRET>`: (Deprecated) The API key secret; prefer `CORTEX_MCP_PAPI_AUTH_HEADER` or `--api-key-secret-stdin`
- `--server-url <URL>`: The Cortex PAPI server URL 
- `--key-type <TYPE>`: API key type (choices: standard, advanced, default: standard; falls back to `CORTEX_MCP_PAPI_KEY_TYPE`)
- `--folder <PATH>`: The path to the content folder to be updated (default: remote_components)
- `--expected-sha256 <HEX>`: Expected SHA-256 hex digest of the update archive (or set `CORTEX_MCP_UPDATE_SHA256`)
- `--allow-unverified-update`: Explicitly bypass SHA-256 verification when no digest is available

### version
Display the current version of the Cortex MCP Server

```bash
python src/cli.py version
```

## Environment Variables

The following environment variables can be set instead of using command-line flags:

### Required Environment Variables
- `CORTEX_MCP_PAPI_AUTH_ID`: API key ID 
- `CORTEX_MCP_PAPI_AUTH_HEADER`: API key secret 
- `CORTEX_MCP_PAPI_URL`: Cortex PAPI server URL

### Optional Environment Variables
- `LOG_LEVEL`: Log level (DEBUG, INFO, WARNING, ERROR, CRITICAL)
- `CORTEX_MCP_PAPI_KEY_TYPE`: API key type (standard, advanced, default: standard). `advanced` sends `SHA256(key + nonce + timestamp)` instead of the raw key
- `CORTEX_MCP_UPDATE_FOLDER`: Path to the content folder for updates
- `CORTEX_MCP_UPDATE_SHA256`: 64-character hex SHA-256 the update archive must match (`--expected-sha256` overrides it)

## Usage Examples

### Starting the server with environment variables:

```bash
export CORTEX_MCP_PAPI_AUTH_ID=12345
export CORTEX_MCP_PAPI_AUTH_HEADER="your-api-key-secret"
export CORTEX_MCP_PAPI_URL="https://api-your-cortex-server.com"
export LOG_LEVEL="INFO"

python src/cli.py start
```


```bash
CORTEX_MCP_PAPI_AUTH_HEADER="your-api-key-secret" python src/cli.py start \
    --api_key_id 12345 \
    --server-url "https://your-cortex-server.com" \
    --log-level INFO
```

### Updating remote components:

```bash
# Using default folder (with expected SHA-256 digest)
python src/cli.py update --expected-sha256 "<64-char-hex-sha256>"

# Using custom folder (reading secret from stdin)
printf '%s\n' "$CORTEX_MCP_PAPI_AUTH_HEADER" | python src/cli.py update \
    --api-key-secret-stdin \
    --folder /path/to/custom/folder \
    --expected-sha256 "<64-char-hex-sha256>"
```

## Configuration Priority

Command-line arguments take precedence over environment variables. If neither is provided for required parameters, the application will exit with an error.

## Troubleshooting

### Common Issues

**API Authentication Errors:**
- Ensure your API key ID and secret are correct
- Verify the server URL is accessible
- Check that your API key has the necessary permissions

**Update Command Fails:**
- Verify the target folder exists and is writable
- Check network connectivity to the Cortex API

**Server Won't Start:**
- Check that no other process is using the same port
- Verify all required environment variables are set
- Check the log output for specific error messages

## Help

For general help:
```bash
python src/cli.py --help
```

For help with a specific command:
```bash
python src/cli.py start --help
python src/cli.py update --help
```
