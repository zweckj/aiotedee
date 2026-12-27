"""Base client class with shared state management and business logic."""

from __future__ import annotations

import logging
from abc import abstractmethod
from asyncio import Queue, timeout
from contextlib import suppress
from dataclasses import dataclass
from types import TracebackType
from typing import Any, Self, ValuesView

from aiohttp import ClientSession

from ..const import LOCK_DELAY, TIMEOUT, UNLOCK_DELAY
from ..exceptions import (
    TedeeClientException,
    TedeeException,
    TedeeNoResponseException,
    TedeeWebhookException,
)
from ..models import TedeeLock, TedeeLockState
from ..webhook import WEBHOOK_HANDLERS

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class _Command:
    """A command for a lock, and how the lock shows what it does with it."""

    action: str
    # A state that the lock only has after it got the command
    executed: set[TedeeLockState]
    # It is done once the lock had a state of each of these, in this order
    steps: tuple[set[TedeeLockState], ...]


_LOCK = _Command(
    "lock",
    {TedeeLockState.LOCKING, TedeeLockState.LOCKED},
    ({TedeeLockState.LOCKED},),
)
_PULL_STATES = {
    TedeeLockState.PULLING,
    TedeeLockState.PULLED,
    TedeeLockState.UNPULLING,
}
_PULL_STEPS = (
    {TedeeLockState.PULLED, TedeeLockState.UNPULLING},
    {TedeeLockState.UNLOCKED},
)
_UNLOCK = _Command(
    "unlock?mode=3",
    {TedeeLockState.UNLOCKING, TedeeLockState.UNLOCKED, *_PULL_STATES},
    ({TedeeLockState.UNLOCKED},),
)
# Being unlocked doesn't tell if the latch was pulled
_OPEN = _Command(
    "unlock?mode=4",
    {TedeeLockState.UNLOCKING, *_PULL_STATES},
    _PULL_STEPS,
)
_PULL = _Command(
    "pull",
    _PULL_STATES,
    _PULL_STEPS,
)


class TedeeClientBase:
    """Base class with shared state management and business logic.

    Subclasses must implement the transport methods :meth:`_fetch_locks` and
    :meth:`_execute_lock_operation`.
    """

    _sync_includes_settings = True

    def __init__(
        self,
        *,
        timeout: int = TIMEOUT,
        bridge_id: int | None = None,
        session: ClientSession | None = None,
    ) -> None:
        self._timeout = timeout
        self._bridge_id = bridge_id
        self._locks: dict[int, TedeeLock] = {}
        self._owns_session = session is None
        self._session = session or ClientSession()
        self._state_queues: dict[int, set[Queue[TedeeLockState]]] = {}

    async def close(self) -> None:
        """Close the session, unless it was passed to the client."""
        if self._owns_session:
            await self._session.close()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.close()

    # -- Public properties -----------------------------------------------------

    @property
    def locks(self) -> ValuesView[TedeeLock]:
        """Return all locks."""
        return self._locks.values()

    @property
    def locks_dict(self) -> dict[int, TedeeLock]:
        """Return locks keyed by ID."""
        return self._locks

    # -- Lock retrieval & sync -------------------------------------------------

    async def get_locks(self) -> None:
        """Fetch and store all registered locks."""
        result = await self._fetch_locks()
        if result is None:
            raise TedeeClientException("No data returned from get_locks")

        for lock_json in self._filter_by_bridge(result):
            lock = TedeeLock.from_api_response(lock_json)
            self._locks[lock.id] = lock

        if not self._locks:
            raise TedeeClientException("No lock found")

        _LOGGER.debug("Locks retrieved successfully")

    async def sync(self) -> None:
        """Synchronize lock states with the API."""
        await self._sync_locks()

    async def _sync_locks(self) -> set[int]:
        """Synchronize lock states, and return the IDs of the updated locks."""
        _LOGGER.debug("Syncing locks")
        result = await self._fetch_sync()
        if result is None:
            raise TedeeClientException("No data returned from sync")

        updated: set[int] = set()
        for lock_json in self._filter_by_bridge(result):
            lock_id: int = lock_json["id"]
            lock = self._locks.get(lock_id)
            if lock is None:
                continue
            lock.update_from_api_response(
                lock_json, include_settings=self._sync_includes_settings
            )
            updated.add(lock_id)

        _LOGGER.debug("Locks synced successfully")
        return updated

    # -- Lock operations -------------------------------------------------------

    async def unlock(self, lock_id: int) -> None:
        """Unlock a lock."""
        await self._operate(lock_id, _UNLOCK, UNLOCK_DELAY)

    async def lock(self, lock_id: int) -> None:
        """Lock a lock."""
        await self._operate(lock_id, _LOCK, LOCK_DELAY)

    async def open(self, lock_id: int) -> None:
        """Unlock and pull the door latch."""
        await self._operate(
            lock_id, _OPEN, self._locks[lock_id].duration_pullspring + 1
        )

    async def pull(self, lock_id: int) -> None:
        """Pull the door latch only."""
        await self._operate(
            lock_id, _PULL, self._locks[lock_id].duration_pullspring + 1
        )

    async def _operate(self, lock_id: int, command: _Command, max_delay: float) -> None:
        """Send a command, and wait until webhooks reported that the lock is done.

        Without webhooks, this always waits for max_delay seconds. A webhook can
        arrive before the response of the command, or instead of it.
        """
        _LOGGER.debug("Sending %s to lock %s", command.action, lock_id)
        states: Queue[TedeeLockState] = Queue()
        queues = self._state_queues.setdefault(lock_id, set())
        queues.add(states)
        try:
            try:
                await self._execute_lock_operation(lock_id, command.action)
            except TedeeNoResponseException:
                if not await self._was_executed(lock_id, command, states):
                    raise
            _LOGGER.debug("Lock %s executes %s", lock_id, command.action)
            with suppress(TimeoutError):
                async with timeout(max_delay):
                    for step in command.steps:
                        while await states.get() not in step:
                            pass
        finally:
            queues.discard(states)

    async def _was_executed(
        self, lock_id: int, command: _Command, states: Queue[TedeeLockState]
    ) -> bool:
        """Return if webhooks or the current state show that a command was executed."""

        def was_reported() -> bool:
            reported = [states.get_nowait() for _ in range(states.qsize())]
            for state in reported:
                states.put_nowait(state)
            return not command.executed.isdisjoint(reported)

        if was_reported():
            return True
        updated: set[int] = set()
        with suppress(TedeeException):
            updated = await self._sync_locks()
        # Otherwise the state can be older than the command, or set by the caller
        if lock_id in updated:
            lock = self._locks[lock_id]
            if lock.is_connected and lock.state in command.executed:
                states.put_nowait(lock.state)
                return True
        # Webhooks can also arrive during the sync
        return was_reported()

    def is_unlocked(self, lock_id: int) -> bool:
        """Return whether a lock is unlocked."""
        return self._locks[lock_id].state == TedeeLockState.UNLOCKED

    def is_locked(self, lock_id: int) -> bool:
        """Return whether a lock is locked."""
        return self._locks[lock_id].state == TedeeLockState.LOCKED

    # -- Webhooks (parsing only; management methods live in TedeeLocalClient) --

    def parse_webhook_message(self, message: dict[str, Any]) -> None:
        """Parse a webhook message sent from the bridge."""
        event = message.get("event", "")
        data = message.get("data")

        if data is None:
            raise TedeeWebhookException("No data in webhook message.")
        if event == "backend-connection-changed":
            return

        lock_id: int = data.get("deviceId", 0)
        lock = self._locks.get(lock_id)
        if lock is None:
            return

        handler = WEBHOOK_HANDLERS.get(event)
        if handler is None:
            _LOGGER.debug("Unknown webhook event: %s", event)
            return
        handler(lock, data)
        if event == "lock-status-changed":
            for states in self._state_queues.get(lock_id, ()):
                states.put_nowait(lock.state)

    # -- Internal helpers ------------------------------------------------------

    def _filter_by_bridge(self, locks: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Filter lock dicts to those belonging to the configured bridge."""
        if not self._bridge_id:
            return locks
        return [
            lock
            for lock in locks
            if lock.get("connectedToId") is None
            or lock.get("connectedToId") == self._bridge_id
        ]

    # -- Abstract transport methods (subclasses must implement) ----------------

    @abstractmethod
    async def _fetch_locks(self) -> list[dict[str, Any]]:
        """Fetch raw lock data from the API."""

    async def _fetch_sync(self) -> list[dict[str, Any]]:
        """Fetch the data to update the locks with."""
        return await self._fetch_locks()

    @abstractmethod
    async def _execute_lock_operation(
        self,
        lock_id: int,
        action: str,
    ) -> None:
        """Execute a single lock command (unlock/lock/open/pull)."""
