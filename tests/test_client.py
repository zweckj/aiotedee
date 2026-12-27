"""Tests for the client hierarchy: local and cloud clients."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from contextlib import nullcontext
from unittest.mock import AsyncMock, Mock, patch

import pytest
from aiohttp import ClientConnectorError, ClientSession, ServerDisconnectedError
from aiointercept import CallbackResult

from aiotedee import (
    TedeeClientException,
    TedeeLock,
    TedeeLockState,
    TedeeWebhookException,
)
from aiotedee.client import TedeeCloudClient, TedeeLocalClient
from aiotedee.const import API_URL_BRIDGE, API_URL_LOCK, API_URL_SYNC
from aiotedee.exceptions import TedeeDataUpdateException, TedeeNoResponseException

from .conftest import (
    BRIDGE_JSON,
    LOCAL_API_BASE,
    LOCAL_HOST,
    LOCK_CLOUD_JSON,
    LOCK_LOCAL_JSON,
)


# The pauses of the client are patched out
real_sleep = asyncio.sleep


@pytest.fixture(autouse=True)
def operation_timeout():
    """Don't wait for locks without webhooks, returns how long it would take."""
    with patch(
        "aiotedee.client.base.timeout", side_effect=lambda _: asyncio.timeout(0)
    ) as mock:
        yield mock


@pytest.fixture(autouse=True)
def sleep():
    """Skip the pauses between requests."""
    with patch("aiotedee.client.local.asyncio.sleep", AsyncMock()) as mock:
        yield mock


# =============================================================================
# Base / shared behaviour (tested via TedeeLocalClient)
# =============================================================================


@pytest.mark.parametrize(
    ("bridge_id", "locks", "expected_ids"),
    [
        (None, [{"connectedToId": 1}, {"connectedToId": 2}], [1, 2]),
        (1, [{"connectedToId": 1}, {"connectedToId": 2}], [1]),
        (1, [{"connectedToId": None}, {"connectedToId": 2}], [None]),
    ],
    ids=["no-filter", "filter-matching", "null-passes-through"],
)
def test_filter_by_bridge(local_client, bridge_id, locks, expected_ids):
    local_client._bridge_id = bridge_id
    result = local_client._filter_by_bridge(locks)
    assert [lock["connectedToId"] for lock in result] == expected_ids


def test_webhook_dispatches_lock_status_changed(local_client):
    local_client._locks[1] = TedeeLock(
        name="L", id=1, type=2, state=TedeeLockState.LOCKED
    )
    local_client.parse_webhook_message(
        {
            "event": "lock-status-changed",
            "data": {"deviceId": 1, "state": 2, "jammed": 0, "doorState": 3},
        }
    )
    assert local_client._locks[1].state == TedeeLockState.UNLOCKED


def test_webhook_missing_data_raises(local_client):
    with pytest.raises(TedeeWebhookException):
        local_client.parse_webhook_message({"event": "lock-status-changed"})


@pytest.mark.parametrize(
    ("event", "data"),
    [
        ("backend-connection-changed", {}),
        ("lock-status-changed", {"deviceId": 999, "state": 2}),
        ("some-future-event", {"deviceId": 1}),
    ],
    ids=["backend-connection", "unknown-device", "unknown-event"],
)
def test_webhook_silently_ignored_messages(local_client, event, data):
    local_client._locks[1] = TedeeLock(
        name="L", id=1, type=2, state=TedeeLockState.LOCKED
    )
    local_client.parse_webhook_message({"event": event, "data": data})
    assert local_client._locks[1].state == TedeeLockState.LOCKED


async def test_own_session_is_closed():
    """A client only closes a session that it created."""
    with patch.object(
        ClientSession, "close", autospec=True, side_effect=ClientSession.close
    ) as close:
        async with TedeeCloudClient(personal_token="key"):
            close.assert_not_called()
        close.assert_awaited_once()

        async with ClientSession() as session:
            close.reset_mock()
            async with TedeeCloudClient(personal_token="key", session=session):
                pass
            close.assert_not_called()


# =============================================================================
# TedeeLocalClient
# =============================================================================


async def test_local_get_locks(mock_api, local_client):
    mock_api.get(f"{LOCAL_API_BASE}/lock", payload=[LOCK_LOCAL_JSON])
    await local_client.get_locks()
    assert 12345 in local_client.locks_dict
    assert local_client.locks_dict[12345].name == "Front Door"


async def test_local_get_locks_empty_raises(mock_api, local_client):
    mock_api.get(f"{LOCAL_API_BASE}/lock", payload=[])
    with pytest.raises(TedeeClientException, match="No lock found"):
        await local_client.get_locks()


async def test_local_sync_updates_existing_lock(mock_api, local_client):
    local_client._locks[12345] = TedeeLock(
        name="Front Door", id=12345, type=2, state=TedeeLockState.LOCKED
    )
    mock_api.get(
        f"{LOCAL_API_BASE}/lock",
        payload=[{**LOCK_LOCAL_JSON, "state": 2}],
    )
    await local_client.sync()
    assert local_client._locks[12345].state == TedeeLockState.UNLOCKED


async def test_local_sync_includes_settings(mock_api, local_client):
    """Local sync passes include_settings=True, updating deviceSettings."""
    local_client._locks[12345] = TedeeLock(
        name="Front Door", id=12345, type=2, is_enabled_pullspring=True
    )
    updated = {
        **LOCK_LOCAL_JSON,
        "deviceSettings": {
            "pullSpringEnabled": False,
            "autoPullSpringEnabled": True,
            "pullSpringDuration": 3,
        },
    }
    mock_api.get(f"{LOCAL_API_BASE}/lock", payload=[updated])
    await local_client.sync()
    assert local_client._locks[12345].is_enabled_pullspring is False


async def test_local_sync_skips_unknown_lock_ids(mock_api, local_client):
    local_client._locks[1] = TedeeLock(name="L", id=1, type=2)
    mock_api.get(
        f"{LOCAL_API_BASE}/lock",
        payload=[{"id": 9999, "state": 2}],
    )
    await local_client.sync()
    assert 9999 not in local_client._locks


@pytest.mark.parametrize(
    ("method", "expected_path"),
    [
        ("lock", "/lock/1/lock"),
        ("unlock", "/lock/1/unlock?mode=3"),
        ("open", "/lock/1/unlock?mode=4"),
        ("pull", "/lock/1/pull"),
    ],
    ids=["lock", "unlock", "open", "pull"],
)
async def test_local_lock_operations(mock_api, local_client, method, expected_path):
    local_client._locks[1] = TedeeLock(name="L", id=1, type=2, duration_pullspring=4)
    mock_api.post(f"{LOCAL_API_BASE}{expected_path}", payload=None)
    await getattr(local_client, method)(1)


@pytest.mark.parametrize(
    ("method", "delay"), [("lock", 5), ("unlock", 5), ("open", 8), ("pull", 8)]
)
async def test_operations_wait_for_the_lock(
    mock_api, local_client, operation_timeout, method, delay
):
    """Home Assistant refreshes right after a command, so the lock has to be done."""
    local_client._locks[1] = TedeeLock(name="L", id=1, type=2, duration_pullspring=7)
    mock_api.post(re.compile(".*"), status=204, body=b"")
    await getattr(local_client, method)(1)
    operation_timeout.assert_called_once_with(delay)


def report_state(client, state, lock_id=1):
    """Send the webhook of a new lock state."""
    client.parse_webhook_message(
        {
            "event": "lock-status-changed",
            "data": {"deviceId": lock_id, "state": state.value},
        }
    )


@pytest.mark.parametrize(
    ("method", "states"),
    [
        ("lock", [TedeeLockState.LOCKING, TedeeLockState.LOCKED]),
        ("unlock", [TedeeLockState.UNLOCKING, TedeeLockState.UNLOCKED]),
        (
            "open",
            [
                TedeeLockState.UNLOCKING,
                TedeeLockState.UNLOCKED,
                TedeeLockState.PULLED,
                TedeeLockState.UNLOCKED,
            ],
        ),
        (
            "pull",
            [TedeeLockState.PULLING, TedeeLockState.PULLED, TedeeLockState.UNLOCKED],
        ),
    ],
)
async def test_operations_finish_with_webhook(
    mock_api, local_client, operation_timeout, method, states
):
    """A webhook with the final state ends the wait, but none before that."""
    operation_timeout.side_effect = asyncio.timeout
    for lock_id in (1, 2):
        local_client._locks[lock_id] = TedeeLock(name="L", id=lock_id, type=2)
    mock_api.post(re.compile(".*"), status=204, body=b"")
    operation = asyncio.create_task(getattr(local_client, method)(1))
    while not operation_timeout.called:
        await real_sleep(0.001)

    for state in states:
        report_state(local_client, state, lock_id=2)
    for state in states:
        await real_sleep(0)
        assert not operation.done()
        report_state(local_client, state)

    async with asyncio.timeout(1):
        await operation


async def test_webhook_before_response(mock_api, local_client, operation_timeout):
    """The bridge can report the state before it answers the command."""
    operation_timeout.side_effect = asyncio.timeout
    local_client._locks[1] = TedeeLock(name="L", id=1, type=2)

    async def answer(*_, **__):
        report_state(local_client, TedeeLockState.LOCKED)
        return CallbackResult(status=204)

    mock_api.post(f"{LOCAL_API_BASE}/lock/1/lock", callback=answer)
    async with asyncio.timeout(1):
        await local_client.lock(1)


@pytest.mark.parametrize(
    ("method", "synced", "reported"),
    [
        ("lock", "LOCKED", []),
        ("lock", "LOCKING", ["LOCKED"]),
        ("unlock", "UNLOCKED", []),
        ("open", "PULLED", ["UNLOCKED"]),
        ("open", "UNPULLING", ["UNLOCKED"]),
        ("pull", "PULLING", ["UNPULLING", "UNLOCKED"]),
    ],
)
async def test_unanswered_command_finishes_from_synced_state(
    mock_api, local_client, operation_timeout, method, synced, reported
):
    """The synced state counts as progress, so only the rest is waited for."""
    operation_timeout.side_effect = asyncio.timeout
    local_client._locks[1] = TedeeLock(name="L", id=1, type=2)
    lock = {**LOCK_LOCAL_JSON, "id": 1, "state": TedeeLockState[synced].value}
    mock_api.get(f"{LOCAL_API_BASE}/lock", payload=[lock])
    mock_api.post(
        re.compile(rf"{LOCAL_API_BASE}/lock/1/.*"), exception=True, repeat=True
    )
    operation = asyncio.create_task(getattr(local_client, method)(1))
    while not operation_timeout.called:
        await real_sleep(0.001)
    for state in reported:
        await real_sleep(0)
        assert not operation.done()
        report_state(local_client, TedeeLockState[state])

    async with asyncio.timeout(1):
        await operation


async def test_bridge_gets_one_request_at_a_time(mock_api, local_client, sleep):
    """The bridge can't handle more, and accepts every token only once."""
    running = 0
    tokens = set()

    async def answer(_, *, headers, **__):
        nonlocal running
        running += 1
        assert running == 1
        tokens.add(headers["api_token"])
        await real_sleep(0.01)
        running -= 1
        return CallbackResult(payload=[])

    mock_api.get(f"{LOCAL_API_BASE}/callback", callback=answer, repeat=True)

    with patch("aiotedee.client.local.time.time_ns", return_value=10**18):
        await asyncio.gather(*(local_client.get_webhooks() for _ in range(3)))

    assert len(tokens) == 3
    sleep.assert_not_awaited()


@pytest.mark.parametrize("error", [TimeoutError(), ServerDisconnectedError()])
@pytest.mark.parametrize(
    ("method", "state", "executed"),
    [
        ("lock", TedeeLockState.LOCKING, True),
        ("lock", TedeeLockState.LOCKED, True),
        ("lock", TedeeLockState.UNLOCKED, False),
        ("unlock", TedeeLockState.UNLOCKING, True),
        ("unlock", TedeeLockState.UNLOCKED, True),
        ("unlock", TedeeLockState.LOCKED, False),
        ("open", TedeeLockState.UNLOCKING, True),
        ("open", TedeeLockState.PULLED, True),
        ("open", TedeeLockState.LOCKED, False),
        ("pull", TedeeLockState.PULLING, True),
        # the pull may be done already, or never have started
        ("open", TedeeLockState.UNLOCKED, False),
        ("pull", TedeeLockState.UNLOCKED, False),
    ],
)
async def test_unanswered_lock_command(
    mock_api, local_client, method, state, executed, error
):
    """It isn't sent again, which could open the door twice, but the state is checked."""
    local_client._locks[12345] = TedeeLock(name="L", id=12345, type=2)
    mock_api.get(
        f"{LOCAL_API_BASE}/lock", payload=[{**LOCK_LOCAL_JSON, "state": state.value}]
    )
    request = ClientSession.request
    commands = []

    def fail_command(session, http_method, *args, **kwargs):
        if http_method != "POST":
            return request(session, http_method, *args, **kwargs)
        commands.append(args)
        raise error

    with (
        patch.object(ClientSession, "request", fail_command),
        nullcontext() if executed else pytest.raises(TedeeDataUpdateException),
    ):
        await getattr(local_client, method)(12345)

    assert len(commands) == 1
    assert local_client.locks_dict[12345].state is state


@pytest.mark.parametrize("method", ["open", "pull"])
async def test_unanswered_command_reported_by_webhook(local_client, method):
    """Webhooks can show that the latch was pulled, although it is over already."""
    local_client._locks[1] = TedeeLock(name="L", id=1, type=2)

    async def lose_answer(*_, **__):
        for state in ("PULLING", "PULLED", "UNLOCKED"):
            report_state(local_client, TedeeLockState[state])
        raise TimeoutError

    with patch.object(
        ClientSession, "request", AsyncMock(side_effect=lose_answer)
    ) as r:
        await getattr(local_client, method)(1)
    r.assert_awaited_once()


@pytest.mark.parametrize(
    ("method", "expected_state"),
    [
        ("lock", TedeeLockState.LOCKING),
        ("unlock", TedeeLockState.UNLOCKING),
        ("open", TedeeLockState.UNLOCKING),
    ],
)
@pytest.mark.parametrize("reported", [[], [{**LOCK_LOCAL_JSON, "id": 2}]])
async def test_unanswered_command_without_state_of_lock(
    mock_api, local_client, method, expected_state, reported
):
    """A state that the caller set in advance doesn't confirm a command."""
    local_client._locks[1] = TedeeLock(name="L", id=1, type=2, state=expected_state)
    local_client._locks[2] = TedeeLock(name="M", id=2, type=2)
    mock_api.get(f"{LOCAL_API_BASE}/lock", payload=reported)
    mock_api.post(
        re.compile(rf"{LOCAL_API_BASE}/lock/1/.*"), exception=True, repeat=True
    )
    with pytest.raises(TedeeNoResponseException):
        await getattr(local_client, method)(1)


PULL_STATES = {
    TedeeLockState.PULLING,
    TedeeLockState.PULLED,
    TedeeLockState.UNPULLING,
}
CONFIRMING_STATES = {
    "lock": {TedeeLockState.LOCKING, TedeeLockState.LOCKED},
    "unlock": {TedeeLockState.UNLOCKING, TedeeLockState.UNLOCKED, *PULL_STATES},
    "open": {TedeeLockState.UNLOCKING, *PULL_STATES},
    "pull": PULL_STATES,
}


@pytest.mark.parametrize("source", ["sync", "webhook", "webhook_during_sync"])
@pytest.mark.parametrize("state", TedeeLockState)
@pytest.mark.parametrize("method", CONFIRMING_STATES)
async def test_states_confirming_unanswered_command(
    mock_api, local_client, method, state, source
):
    """Every state has the same meaning, no matter how the bridge reports it."""
    confirming = CONFIRMING_STATES[method]
    local_client._locks[1] = TedeeLock(
        name="L", id=1, type=2, state=next(iter(confirming)), is_connected=True
    )

    request = ClientSession.request

    def lose_answer(session, http_method, *args, **kwargs):
        if http_method != "POST":
            return request(session, http_method, *args, **kwargs)
        if source == "webhook":
            report_state(local_client, state)
        raise ServerDisconnectedError

    def answer_sync(*_, **__):
        if source == "webhook_during_sync":
            report_state(local_client, state)
        lock = {**LOCK_LOCAL_JSON, "id": 1, "state": state.value}
        return CallbackResult(payload=[lock] if source == "sync" else [])

    mock_api.get(f"{LOCAL_API_BASE}/lock", callback=answer_sync, repeat=True)
    with (
        patch.object(ClientSession, "request", lose_answer),
        nullcontext()
        if state in confirming
        else pytest.raises(TedeeNoResponseException),
    ):
        await getattr(local_client, method)(1)


@pytest.mark.parametrize("method", ["lock", "unlock"])
async def test_disconnected_lock_does_not_confirm_command(
    mock_api, local_client, method
):
    """The bridge reports the last known state of a lock that it can't reach."""
    state = {"lock": TedeeLockState.LOCKED, "unlock": TedeeLockState.UNLOCKED}[method]
    local_client._locks[1] = TedeeLock(name="L", id=1, type=2, state=state)
    lock = {**LOCK_LOCAL_JSON, "id": 1, "state": state.value, "isConnected": False}
    mock_api.get(f"{LOCAL_API_BASE}/lock", payload=[lock])
    mock_api.post(
        re.compile(rf"{LOCAL_API_BASE}/lock/1/.*"), exception=True, repeat=True
    )
    with pytest.raises(TedeeNoResponseException):
        await getattr(local_client, method)(1)


@pytest.mark.parametrize(
    "sync",
    [
        {"payload": []},
        {"payload": [{**LOCK_LOCAL_JSON, "id": 1, "state": 2}]},
        {"status": 500},
    ],
    ids=["lock_missing", "already_done", "failed"],
)
async def test_unanswered_command_reported_during_sync(mock_api, local_client, sync):
    """A webhook that arrives while the locks are synced confirms the command."""
    local_client._locks[1] = TedeeLock(name="L", id=1, type=2)

    def report_pull(*_, **__):
        for state in ("PULLING", "PULLED", "UNLOCKED"):
            report_state(local_client, TedeeLockState[state])
        return CallbackResult(**sync)

    mock_api.post(f"{LOCAL_API_BASE}/lock/1/pull", exception=True, repeat=True)
    mock_api.get(f"{LOCAL_API_BASE}/lock", callback=report_pull, repeat=True)
    await local_client.pull(1)


async def test_unanswered_lock_command_without_state(local_client):
    """The error of the command is raised if the bridge doesn't answer at all."""
    local_client._locks[1] = TedeeLock(name="L", id=1, type=2)
    with (
        patch.object(ClientSession, "request", AsyncMock(side_effect=TimeoutError)),
        pytest.raises(TedeeNoResponseException),
    ):
        await local_client.lock(1)


@pytest.mark.parametrize("status", [401, 406, 409, 429, 500])
async def test_refused_lock_command_is_repeated(mock_api, local_client, status):
    """The bridge refuses commands while it or the lock is busy."""
    url = f"{LOCAL_API_BASE}/lock/1/lock"
    mock_api.post(url, status=status, repeat=2)
    mock_api.post(url, status=204, body=b"")
    await local_client.lock(1)
    assert len(mock_api.ordered_requests) == 3


async def test_lock_command_is_repeated_if_connecting_fails(local_client):
    """The bridge isn't always reachable at the first attempt (core#113681)."""
    error = ClientConnectorError(Mock(), OSError("unreachable"))
    response = Mock(status=204, read=AsyncMock(return_value=b""))
    with patch.object(
        ClientSession, "request", AsyncMock(side_effect=[error, error, response])
    ) as request:
        await local_client.lock(1)
    assert request.await_count == 3


async def test_accepted_lock_command_ignores_body(mock_api, local_client):
    """An accepted command is not a failure because of its response."""
    mock_api.post(f"{LOCAL_API_BASE}/lock/1/lock", body="OK", content_type="text/plain")
    await local_client.lock(1)
    assert len(mock_api.ordered_requests) == 1


async def test_unanswered_read_is_repeated(local_client):
    response = Mock(
        status=200,
        read=AsyncMock(return_value=b"[]"),
        json=AsyncMock(return_value=[]),
    )
    with patch.object(
        ClientSession, "request", AsyncMock(side_effect=[TimeoutError(), response])
    ) as request:
        assert await local_client.get_webhooks() == []
    assert request.await_count == 2


async def test_unknown_lock_is_not_repeated(mock_api, local_client):
    mock_api.post(f"{LOCAL_API_BASE}/lock/1/lock", status=404, repeat=True)
    with pytest.raises(TedeeDataUpdateException):
        await local_client.lock(1)
    assert len(mock_api.ordered_requests) == 1


async def test_local_lock_operation_failure_raises(mock_api, local_client):
    local_client._locks[1] = TedeeLock(name="L", id=1, type=2)
    # _local_api_call retries NUM_RETRIES(3) times, then wraps in TedeeDataUpdateException
    for _ in range(3):
        mock_api.post(f"{LOCAL_API_BASE}/lock/1/lock", status=500)
    with pytest.raises(TedeeDataUpdateException):
        await local_client.lock(1)


async def test_local_get_bridge(mock_api, local_client):
    mock_api.get(f"{LOCAL_API_BASE}/bridge", payload=BRIDGE_JSON)
    bridge = await local_client.get_local_bridge()
    assert bridge.id == 99
    assert bridge.serial == "12345678-0001"


async def test_local_get_bridge_not_configured_raises():
    session = ClientSession()
    client = TedeeLocalClient(local_token="", local_ip="", session=session)
    with pytest.raises(TedeeClientException, match="Local API not configured"):
        await client.get_local_bridge()
    await session.close()


@pytest.mark.parametrize(
    ("host", "deleted"),
    [
        ("192.168.1.1", [1, 2, 3]),
        ("192.168.1.1:8123", [1, 3]),
        # Home Assistant passes its own URL
        ("http://192.168.1.1:8123", [1]),
        ("http://192.168.1.1", [2]),
        ("192.168.1", []),
        ("ha.local", [6]),
        ("HA.local", [6]),
        ("http://ha.local:80", [6]),
        ("[fe80::1]", [8]),
        ("http://[fe80::1]:8123", [8]),
        ("http://ha.local:port", []),
    ],
)
async def test_cleanup_webhooks_by_host(mock_api, local_client, host, deleted):
    """Only webhooks to exactly that host are deleted."""
    urls = [
        "http://192.168.1.1:8123/api/webhook/1",
        "http://192.168.1.1/api/webhook/2",
        "https://192.168.1.1:8123/api/webhook/3",
        "http://192.168.1.10:8123/api/webhook/4",
        "http://192.168.1.100:8123/api/webhook/5",
        "http://ha.local/api/webhook/6",
        "http://ha.local.lan/api/webhook/7?host=192.168.1.1",
        "http://[fe80::1]:8123/api/webhook/8",
    ]
    mock_api.get(
        f"{LOCAL_API_BASE}/callback",
        payload=[{"id": i, "url": url} for i, url in enumerate(urls, 1)],
    )
    mock_api.delete(re.compile(".*"), status=204, body=b"", repeat=True)

    await local_client.cleanup_webhooks_by_host(host)

    assert [
        int(request.url.name)
        for _, request in mock_api.ordered_requests
        if request.method == "DELETE"
    ] == deleted


async def test_cleanup_webhooks_continues_after_error(mock_api, local_client):
    """One webhook that can't be deleted doesn't keep the others."""
    mock_api.get(
        f"{LOCAL_API_BASE}/callback",
        payload=[{"id": i, "url": f"http://ha.local/{i}"} for i in (1, 2)],
    )
    mock_api.delete(f"{LOCAL_API_BASE}/callback/1", status=500, repeat=True)
    mock_api.delete(f"{LOCAL_API_BASE}/callback/2", status=204, body=b"")

    with pytest.raises(TedeeWebhookException):
        await local_client.cleanup_webhooks_by_host("ha.local")

    assert mock_api.ordered_requests[-1][1].url.name == "2"


@pytest.mark.parametrize(
    ("method", "args", "expected"),
    [
        (
            "update_webhooks",
            ("http://ha.local/1",),
            [{"url": "http://ha.local/1", "headers": []}],
        ),
        ("delete_webhooks", (), []),
    ],
)
async def test_replace_webhooks(mock_api, local_client, method, args, expected):
    mock_api.put(f"{LOCAL_API_BASE}/callback", payload=[])
    await getattr(local_client, method)(*args)
    ((_, request),) = mock_api.ordered_requests
    assert json.loads(request.captured_body) == expected


async def test_update_webhooks_failure_raises(mock_api, local_client):
    mock_api.put(f"{LOCAL_API_BASE}/callback", status=500, repeat=True)
    with pytest.raises(TedeeWebhookException, match="Unable to update webhooks"):
        await local_client.update_webhooks("http://ha.local/1")


async def test_cleanup_webhooks_without_list(mock_api, local_client):
    """Not knowing the webhooks is no reason to fail, there may be none to delete."""
    mock_api.get(f"{LOCAL_API_BASE}/callback", status=500, repeat=True)
    await local_client.cleanup_webhooks_by_host("ha.local")


async def test_register_webhook(mock_api, local_client):
    mock_api.post(f"{LOCAL_API_BASE}/callback", payload={"id": 7})
    assert await local_client.register_webhook("http://ha.local/1") == 7
    ((_, request),) = mock_api.ordered_requests
    assert json.loads(request.captured_body) == {
        "url": "http://ha.local/1",
        "headers": [],
    }


@pytest.mark.parametrize("url", ["http://ha.local/1", "http://ha.local/2"])
async def test_register_webhook_without_id(mock_api, local_client, url):
    """The ID is looked up if the bridge doesn't return it."""
    mock_api.post(f"{LOCAL_API_BASE}/callback", status=204, body=b"")
    mock_api.get(f"{LOCAL_API_BASE}/callback", payload=[{"id": 7, "url": url}])
    expected = (
        nullcontext()
        if url == "http://ha.local/1"
        else pytest.raises(TedeeWebhookException, match="id not found")
    )
    with expected:
        assert await local_client.register_webhook("http://ha.local/1") == 7


async def test_register_webhook_failure_raises(mock_api, local_client):
    mock_api.post(f"{LOCAL_API_BASE}/callback", status=500, repeat=True)
    with pytest.raises(TedeeWebhookException, match="Unable to register"):
        await local_client.register_webhook("http://ha.local/1")


async def test_delete_webhook(mock_api, local_client):
    mock_api.delete(f"{LOCAL_API_BASE}/callback/1", status=204, body=b"")
    await local_client.delete_webhook(1)


async def test_delete_missing_webhook(mock_api, local_client):
    """A webhook that is already gone is as good as deleted."""
    mock_api.delete(f"{LOCAL_API_BASE}/callback/1", status=404)
    await local_client.delete_webhook(1)


async def test_delete_webhook_failure_raises(mock_api, local_client):
    mock_api.delete(f"{LOCAL_API_BASE}/callback/1", status=500, repeat=True)
    with pytest.raises(TedeeWebhookException, match="Unable to delete webhook"):
        await local_client.delete_webhook(1)


async def test_delete_all_webhooks_failure_raises(mock_api, local_client):
    mock_api.put(f"{LOCAL_API_BASE}/callback", status=500, repeat=True)
    with pytest.raises(TedeeWebhookException, match="Unable to delete webhooks"):
        await local_client.delete_webhooks()


async def test_token(mock_api, local_client):
    """The token is sent as a hash with the current time in milliseconds."""
    mock_api.get(f"{LOCAL_API_BASE}/callback", payload=[])
    with patch(
        "aiotedee.client.local.time.time_ns", return_value=1_700_000_000_000_000_000
    ):
        await local_client.get_webhooks()
    ((_, request),) = mock_api.ordered_requests
    timestamp = "1700000000000"
    expected = hashlib.sha256(f"tok{timestamp}".encode()).hexdigest() + timestamp
    assert request.headers["api_token"] == expected


async def test_plain_token(mock_api):
    """The token can be sent as it is, if the bridge is set up like that."""
    mock_api.get(f"{LOCAL_API_BASE}/callback", payload=[])
    async with TedeeLocalClient(
        local_token="tok", local_ip=LOCAL_HOST, api_token_mode_plain=True
    ) as client:
        await client.get_webhooks()
    ((_, request),) = mock_api.ordered_requests
    assert request.headers["api_token"] == "tok"


@pytest.mark.parametrize("config", [{"local_token": ""}, {"local_ip": ""}])
@pytest.mark.parametrize(
    ("method", "args", "error"),
    [
        ("get_locks", (), TedeeClientException),
        ("lock", (1,), TedeeClientException),
        ("get_local_bridge", (), TedeeClientException),
        ("get_webhooks", (), TedeeWebhookException),
        ("update_webhooks", ("http://ha.local",), TedeeWebhookException),
        ("delete_webhook", (1,), TedeeWebhookException),
    ],
)
async def test_not_configured_raises(mock_api, config, method, args, error):
    options = {"local_token": "tok", "local_ip": LOCAL_HOST, **config}
    async with TedeeLocalClient(**options) as client:
        with pytest.raises(error, match="Local API not configured"):
            await getattr(client, method)(*args)
    assert not mock_api.ordered_requests


def test_unknown_option_raises():
    with pytest.raises(TypeError, match="timout"):
        TedeeLocalClient(local_token="tok", local_ip=LOCAL_HOST, timout=1)


async def test_rejected_token_is_tried_again(mock_api, local_client):
    """A bridge sometimes rejects a valid token for a moment (core#190260)."""
    mock_api.get(f"{LOCAL_API_BASE}/callback", status=401, repeat=2)
    mock_api.get(f"{LOCAL_API_BASE}/callback", payload=[])
    assert await local_client.get_webhooks() == []


@pytest.mark.parametrize(
    ("response", "cause"),
    [
        ({"status": 500}, "Status code 500"),
        ({"body": "<html>", "content_type": "text/html"}, "Invalid response"),
    ],
)
async def test_error_has_its_cause(mock_api, local_client, response, cause):
    mock_api.get(f"{LOCAL_API_BASE}/lock", repeat=True, **response)
    with pytest.raises(TedeeDataUpdateException, match=f"/lock: .*{cause}"):
        await local_client.get_locks()


# =============================================================================
# TedeeCloudClient
# =============================================================================


async def test_cloud_get_locks(mock_api, cloud_client):
    mock_api.get(API_URL_LOCK, payload={"result": [LOCK_CLOUD_JSON]})
    await cloud_client.get_locks()
    assert 12345 in cloud_client.locks_dict


async def test_cloud_get_locks_bridge_filter(mock_api):
    session = ClientSession()
    client = TedeeCloudClient(personal_token="cloud-key", bridge_id=99, session=session)
    other_lock = {**LOCK_CLOUD_JSON, "id": 99999, "connectedToId": 50}
    mock_api.get(API_URL_LOCK, payload={"result": [LOCK_CLOUD_JSON, other_lock]})
    await client.get_locks()
    assert 12345 in client.locks_dict
    assert 99999 not in client.locks_dict
    await session.close()


async def test_cloud_sync_does_not_include_settings(mock_api, cloud_client):
    """Cloud sync passes include_settings=False."""
    cloud_client._locks[12345] = TedeeLock(
        name="Front Door",
        id=12345,
        type=2,
        is_enabled_pullspring=True,
        duration_pullspring=7,
    )
    sync_response = {
        "id": 12345,
        "isConnected": True,
        "lockProperties": {
            "state": 2,
            "batteryLevel": 60,
            "isCharging": False,
            "stateChangeResult": 0,
            "doorState": 3,
        },
        "deviceSettings": {
            "pullSpringEnabled": False,
            "autoPullSpringEnabled": True,
            "pullSpringDuration": 1,
        },
    }
    mock_api.get(API_URL_SYNC, payload={"result": [sync_response]})
    await cloud_client.sync()
    assert cloud_client._locks[12345].state == TedeeLockState.UNLOCKED
    # Settings NOT updated (cloud sync)
    assert cloud_client._locks[12345].is_enabled_pullspring is True
    assert cloud_client._locks[12345].duration_pullspring == 7


async def test_cloud_get_bridges(mock_api, cloud_client):
    mock_api.get(API_URL_BRIDGE, payload={"result": [BRIDGE_JSON]})
    bridges = await cloud_client.get_bridges()
    assert len(bridges) == 1
    assert bridges[0].id == 99


async def test_cloud_lock_sends_correct_url(mock_api, cloud_client):
    cloud_client._locks[1] = TedeeLock(name="L", id=1, type=2)
    mock_api.post(f"{API_URL_LOCK}1/operation/lock", payload=None)
    await cloud_client.lock(1)


async def test_cloud_unanswered_command(mock_api, cloud_client):
    """The state is checked if the cloud doesn't answer."""
    cloud_client._locks[12345] = TedeeLock(name="L", id=12345, type=2)
    mock_api.get(API_URL_SYNC, payload={"result": [LOCK_CLOUD_JSON]})
    mock_api.post(f"{API_URL_LOCK}12345/operation/lock", exception=True, repeat=True)
    await cloud_client.lock(12345)
    assert cloud_client.locks_dict[12345].is_locked
