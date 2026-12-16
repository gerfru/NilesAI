# SPDX-License-Identifier: AGPL-3.0-only
"""Entry point for ``python -m niles.mcp.search``."""

import logging

from .server import mcp

logging.getLogger("httpx").setLevel(logging.WARNING)  # URLs contain the user's query.
mcp.run(transport="stdio")
