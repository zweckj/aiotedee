"""Helper functions for aiotedee."""

import asyncio
from http import HTTPStatus
from typing import Any, Mapping

from aiohttp import (
    ClientConnectorError,
    ClientError,
    ClientResponse,
    ClientSession,
    ClientTimeout,
)

from .const import API_URL_DEVICE, TIMEOUT
from .exceptions import (
    TedeeAuthException,
    TedeeClientException,
    TedeeNoResponseException,
    TedeeNotFoundException,
    TedeeRateLimitException,
)


# The bridge only handles one request at a time
REQUEST_DELAY = 0.1


async def is_personal_key_valid(
    personal_key: str,
    session: ClientSession,
    timeout: int = TIMEOUT,
) -> bool:
    """Check if personal key is valid."""

    try:
        response = await session.get(
            API_URL_DEVICE,
            headers={
                "Content-Type": "application/json",
                "Authorization": "PersonalKey " + personal_key,
            },
            timeout=ClientTimeout(total=timeout),
        )
    except (ClientError, TimeoutError):
        return False

    await asyncio.sleep(REQUEST_DELAY)

    if response.status in (
        HTTPStatus.OK,
        HTTPStatus.CREATED,
        HTTPStatus.ACCEPTED,
    ):
        return True
    return False


async def http_request(
    url: str,
    http_method: str,
    headers: Mapping[str, str] | None,
    session: ClientSession,
    timeout: int = TIMEOUT,
    json_data: Any = None,
    read_json: bool = True,
) -> Any:
    """HTTP request wrapper."""

    try:
        response = await session.request(
            http_method,
            url,
            headers=headers,
            json=json_data,
            timeout=ClientTimeout(total=timeout),
        )
        await response.read()
    except ClientConnectorError as exc:
        raise TedeeClientException(f"Unable to connect: {exc}") from exc
    except (ClientError, TimeoutError) as exc:
        raise TedeeNoResponseException(f"Error during http call: {exc!r}") from exc

    await asyncio.sleep(REQUEST_DELAY)

    status_code = response.status

    if response.status in (
        HTTPStatus.OK,
        HTTPStatus.CREATED,
        HTTPStatus.ACCEPTED,
        HTTPStatus.NO_CONTENT,
    ):
        return await _read_json(response) if read_json else None
    if status_code == HTTPStatus.UNAUTHORIZED:
        raise TedeeAuthException("Authentication failed.")
    if status_code == HTTPStatus.TOO_MANY_REQUESTS:
        raise TedeeRateLimitException("Tedee API Rate Limit.")
    if status_code == HTTPStatus.NOT_FOUND:
        raise TedeeNotFoundException("Resource not found.")
    if status_code == HTTPStatus.NOT_ACCEPTABLE:
        raise TedeeClientException("Request not acceptable.")
    if status_code == HTTPStatus.CONFLICT:
        raise TedeeClientException("Conflict.")

    raise TedeeClientException(f"Error during HTTP request. Status code {status_code}")


async def _read_json(response: ClientResponse) -> Any:
    """Return the JSON of a response, or None if it has no body."""
    if not (await response.read()).strip():
        return None
    try:
        return await response.json()
    except (ClientError, ValueError) as exc:
        raise TedeeClientException(f"Invalid response: {exc}") from exc
