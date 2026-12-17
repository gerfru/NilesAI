# SPDX-License-Identifier: AGPL-3.0-only
"""Signal message sending and status via signal-cli-rest-api."""

import logging
from typing import Annotated

import httpx
from pydantic import BaseModel, Field, TypeAdapter

from ..config import Settings
from ..errors import sanitize_error

logger = logging.getLogger(__name__)

Phone = Annotated[str, Field(pattern=r"^\+[1-9][0-9]{1,14}$")]


class _Account(BaseModel):
    number: Phone


_accounts = TypeAdapter(list[_Account | Phone])


class SignalAction:
    """Sends messages and checks status via signal-cli-rest-api."""

    def __init__(self, config: Settings):
        self.api_url = config.signal_api_url.rstrip("/")
        self.phone = config.signal_phone_number
        self._client = httpx.AsyncClient()

    async def close(self) -> None:
        """Close the shared HTTP client."""
        await self._client.aclose()

    async def send_message(self, to: str, text: str) -> dict:
        """Send a Signal message.

        Args:
            to: Phone number with + prefix (e.g. "+435000000000")
            text: Message text
        """
        if not self.phone:
            return {"error": "Signal ist nicht verbunden"}
        url = f"{self.api_url}/v2/send"
        payload = {
            "message": text,
            "number": self.phone,
            "recipients": [to],
        }
        try:
            response = await self._client.post(url, json=payload, timeout=30)
            response.raise_for_status()
            return response.json()
        except (httpx.HTTPError, ValueError) as e:
            logger.error("Failed to send Signal message: %s", type(e).__name__)
            return {"error": sanitize_error(e)}

    async def get_status(self) -> dict:
        """Read API version and mode, not account registration."""
        url = f"{self.api_url}/v1/about"
        try:
            response = await self._client.get(url, timeout=10)
            response.raise_for_status()
            return response.json()
        except (httpx.HTTPError, ValueError) as e:
            logger.error("Failed to get Signal status: %s", e)
            return {"error": sanitize_error(e)}

    async def get_accounts(self) -> list[str] | None:
        """Normalize 0.102 account objects and legacy strings; None means lookup failed."""
        url = f"{self.api_url}/v1/accounts"
        try:
            response = await self._client.get(url, timeout=10)
            response.raise_for_status()
            accounts = _accounts.validate_json(response.content)
            return [item if isinstance(item, str) else item.number for item in accounts]
        except (httpx.HTTPError, ValueError) as e:
            logger.error("Failed to get Signal accounts: %s", type(e).__name__)
            return None

    async def get_qr_link(self, device_name: str = "niles") -> bytes | None:
        """Get QR code PNG for linking as a new device.

        Returns raw PNG bytes, or None on error.
        """
        url = f"{self.api_url}/v1/qrcodelink"
        params = {"device_name": device_name}
        try:
            response = await self._client.get(url, params=params, timeout=30)
            response.raise_for_status()
            if "image/png" in response.headers.get("content-type", ""):
                return response.content
            return None
        except (httpx.HTTPError, ValueError) as e:
            logger.error("Failed to get Signal QR code: %s", e)
            return None
