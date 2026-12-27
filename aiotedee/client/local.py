"""Local bridge API client."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from http import HTTPMethod
from typing import Any

from yarl import URL

from ..const import API_LOCAL_PORT, API_LOCAL_VERSION, NUM_RETRIES
from ..exceptions import (
    TedeeAuthException,
    TedeeClientException,
    TedeeDataUpdateException,
    TedeeException,
    TedeeLocalAuthException,
    TedeeNoResponseException,
    TedeeNotFoundException,
    TedeeRateLimitException,
    TedeeWebhookException,
)
from ..helpers import http_request
from ..models import TedeeBridge
from .base import TedeeClientBase

_LOGGER = logging.getLogger(__name__)


def _is_same_host(url: str, host: str) -> bool:
    """Return if a URL belongs to a host, which can also be a URL."""
    try:
        actual = URL(url)
        expected = URL(host if "://" in host else f"//{host}")
    except ValueError:
        return False
    if expected.scheme:
        return (actual.scheme, actual.host, actual.port) == (
            expected.scheme,
            expected.host,
            expected.port,
        )
    return actual.host == expected.host and expected.explicit_port in (
        None,
        actual.port,
    )


@contextmanager
def _webhook_errors(action: str) -> Iterator[None]:
    """Raise errors of the local API as webhook errors."""
    try:
        yield
    except (TedeeClientException, TedeeDataUpdateException) as ex:
        raise TedeeWebhookException(f"Unable to {action}: {ex}") from ex


class TedeeLocalClient(TedeeClientBase):
    """Client for the local Tedee bridge API.

    Use this when communicating directly with a Tedee bridge on the local
    network.  Provides webhook management and local bridge queries in addition
    to the standard lock operations.
    """

    def __init__(
        self,
        *,
        local_token: str,
        local_ip: str,
        api_token_mode_plain: bool = False,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._local_token = local_token
        self._local_ip = local_ip
        self._api_token_mode_plain = api_token_mode_plain
        # The bridge handles one request at a time
        self._request_lock = asyncio.Lock()
        self._last_token_time = 0
        self._local_api_base: str = (
            f"http://{local_ip}:{API_LOCAL_PORT}/{API_LOCAL_VERSION}"
        )

    # -- Transport implementations ---------------------------------------------

    async def _fetch_locks(self) -> list[dict[str, Any]]:
        locks: list[dict[str, Any]] = await self._local_api_call(
            "/lock", HTTPMethod.GET
        )
        return locks

    async def _execute_lock_operation(self, lock_id: int, action: str) -> None:
        await self._local_api_call(
            f"/lock/{lock_id}/{action}", HTTPMethod.POST, is_lock_command=True
        )

    # -- Local-only: bridge ----------------------------------------------------

    async def get_local_bridge(self) -> TedeeBridge:
        """Get bridge information from the local API."""
        result = await self._local_api_call("/bridge", HTTPMethod.GET)
        if not result:
            raise TedeeClientException("Unable to get local bridge")
        return TedeeBridge.from_api_response(result)

    # -- Local-only: webhook management ----------------------------------------

    async def update_webhooks(
        self, webhook_url: str, headers_bridge_sends: list[dict[str, str]] | None = None
    ) -> None:
        """Overwrite all webhooks with a single one."""
        data = [{"url": webhook_url, "headers": headers_bridge_sends or []}]
        with _webhook_errors("update webhooks"):
            await self._local_api_call("/callback", HTTPMethod.PUT, data)

    async def register_webhook(
        self, webhook_url: str, headers_bridge_sends: list[dict[str, str]] | None = None
    ) -> int:
        """Register a webhook and return the webhook ID."""
        data = {"url": webhook_url, "headers": headers_bridge_sends or []}
        with _webhook_errors("register webhook"):
            result = await self._local_api_call("/callback", HTTPMethod.POST, data)

        if isinstance(result, dict) and "id" in result:
            return int(result["id"])

        for webhook in await self.get_webhooks():
            if webhook["url"] == webhook_url:
                return int(webhook["id"])
        raise TedeeWebhookException("Webhook id not found")

    async def get_webhooks(self) -> list[dict[str, Any]]:
        """Get all registered webhooks."""
        with _webhook_errors("get webhooks"):
            result = await self._local_api_call("/callback", HTTPMethod.GET)
        return result or []

    async def delete_webhooks(self) -> None:
        """Delete all webhooks."""
        with _webhook_errors("delete webhooks"):
            await self._local_api_call("/callback", HTTPMethod.PUT, [])

    async def delete_webhook(self, webhook_id: int) -> None:
        """Delete a specific webhook, which may already be gone."""
        with _webhook_errors("delete webhook"), suppress(TedeeNotFoundException):
            await self._local_api_call(f"/callback/{webhook_id}", HTTPMethod.DELETE)

    async def cleanup_webhooks_by_host(self, host: str) -> None:
        """Delete all webhooks to a host.

        Args:
            host: A host name or address, optionally with a port, or a URL. The
                path of a URL is ignored, its scheme and port have to match.
        """
        _LOGGER.debug("Deleting webhooks for host %s", host)
        try:
            webhooks = await self.get_webhooks()
        except TedeeWebhookException as ex:
            _LOGGER.debug("Not deleting any webhooks: %s", ex)
            return
        errors: list[TedeeWebhookException] = []
        for webhook in webhooks:
            if _is_same_host(webhook["url"], host):
                try:
                    await self.delete_webhook(webhook["id"])
                except TedeeWebhookException as ex:
                    errors.append(ex)
        if errors:
            raise errors[0]

    # -- Local API infrastructure ----------------------------------------------

    async def _local_api_call(
        self,
        path: str,
        http_method: str,
        json_data: Any = None,
        is_lock_command: bool = False,
    ) -> Any:
        """Call the local bridge API with retries, and return the JSON it sends.

        The bridge refuses requests while it or the lock is busy, and sometimes a
        valid token. A lock command without an answer is not sent again, as it may
        have been executed: the door could open a second time. The caller has to
        check the state instead.
        """
        if not self._local_token or not self._local_ip:
            raise TedeeClientException("Local API not configured.")

        no_retry: tuple[type[TedeeException], ...] = (TedeeNotFoundException,)
        if is_lock_command:
            no_retry += (TedeeNoResponseException,)

        attempt = 1
        while True:
            _LOGGER.debug("Local API call: %s %s", http_method, path)
            try:
                async with self._request_lock:
                    return await http_request(
                        self._local_api_base + path,
                        http_method,
                        self._create_headers(),
                        self._session,
                        self._timeout,
                        json_data,
                        read_json=not is_lock_command,
                    )
            except no_retry:
                raise
            except TedeeAuthException as ex:
                if attempt == NUM_RETRIES:
                    raise TedeeLocalAuthException(
                        "Local API authentication failed."
                    ) from ex
                _LOGGER.debug("Local API authentication failed, retrying")
            except (TedeeClientException, TedeeRateLimitException) as ex:
                if attempt == NUM_RETRIES:
                    raise TedeeDataUpdateException(
                        f"Error while calling local API endpoint {path}: {ex}"
                    ) from ex
                _LOGGER.debug("Error calling local API %s, retrying: %r", path, ex)
            attempt += 1
            await asyncio.sleep(0.5)

    def _create_headers(self) -> dict[str, str]:
        """Create the headers of a request, with a new token."""
        if self._api_token_mode_plain:
            token = self._local_token
        else:
            # The bridge accepts every token only once
            ms = max(time.time_ns() // 1_000_000, self._last_token_time + 1)
            self._last_token_time = ms
            raw = f"{self._local_token}{ms}"
            token = hashlib.sha256(raw.encode()).hexdigest() + str(ms)
        return {"Content-Type": "application/json", "api_token": token}
