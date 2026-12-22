# Third-Party Notices

This project is MIT-licensed. It uses or runs the following upstream projects.

## Elmo

- Project: https://github.com/elmohq/elmo
- Copyright: Copyright (c) 2026 Blue Whale Software, LLC
- License: MIT
- Use here: self-hosted Docker images (`elmohq/elmo-web:0.8.2`, `elmohq/elmo-worker:0.8.2`, `elmohq/elmo-db-migrate:0.8.2`) accessed through Elmo's public REST API. Elmo's core is not patched or vendored.

## Crawl4AI

- Project: https://github.com/unclecode/crawl4ai
- License: Apache License 2.0 (see the upstream repository for the full text)
- Use here: the official `unclecode/crawl4ai:0.9.6` Docker image, called over its HTTP API. Crawl4AI is not vendored or modified.

## Model Context Protocol Python SDK

- Project: https://github.com/modelcontextprotocol/python-sdk
- License: MIT
- Use here: the `mcp` Python package for the read-only MCP server.

## Python dependencies

- FastAPI, Starlette, Uvicorn, Pydantic, HTTPX, PyYAML, pytest, and their transitive dependencies retain their respective licenses. See the installed package metadata for the exact license text.

## Model providers

- Jarvislabs Token Factory (DeepSeek V4.1 Flash): usage is governed by Jarvislabs' terms and pricing.
- Elmo can call other providers if configured; their terms apply to those calls.

Nothing in this repository grants a license to any third-party trademark, model weight, or hosted service.
