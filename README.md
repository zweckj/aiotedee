# Python asyncio Tedee Client Package

[![Tests](https://github.com/zweckj/aiotedee/actions/workflows/tests.yaml/badge.svg)](https://github.com/zweckj/aiotedee/actions/workflows/tests.yaml)
[![codecov](https://codecov.io/gh/zweckj/aiotedee/graph/badge.svg)](https://codecov.io/gh/zweckj/aiotedee)

This is a Tedee Lock Client package. It is an async implementation of [joerg65's original package](https://github.com/joerg65/pytedee.git).

## Install:

### From pip

```
pip install aiotedee
```

### Locally

```
pip install -e ".[dev]"
```

## Local API

`TedeeLocalClient` talks to a Tedee bridge in your network. Enable the local API of the bridge in the Tedee app to get its token.

```python
import asyncio

from aiotedee import TedeeLocalClient


async def main() -> None:
    async with TedeeLocalClient(
        local_token="<your local token>", local_ip="<IP address of the bridge>"
    ) as client:
        await client.get_locks()
        for lock in client.locks:
            print(lock.id, lock.name, lock.state.name)
            await client.lock(lock.id)

        await client.sync()  # update the state of all locks


asyncio.run(main())
```

The locks are available as `client.locks`, or as `client.locks_dict` with the ID of the lock as key.

Locking and unlocking takes a few seconds. `lock()`, `unlock()`, `open()` and `pull()` return once a webhook reported that the lock is done, or without webhooks after the time a lock usually needs.

### Webhooks

The bridge can report changes to a URL. Pass the JSON it sends to `client.parse_webhook_message()` to update the locks.

```python
webhook_id = await client.register_webhook("http://192.168.1.2:8123/tedee")
...
await client.delete_webhook(webhook_id)
```

### Errors

All errors are a `TedeeException`. A command is sent again if the bridge refused it, for example because a lock is busy. It is not sent again if the bridge did not answer, as the lock may already have executed it. The client then checks the state of the lock, and only raises an error if that doesn't show that the lock executed it. For a pull that can be uncertain, as the lock may be done already.

## Cloud API

`TedeeCloudClient` uses the Tedee cloud. It needs a [personal access key](https://tedee-tedee-api-doc.readthedocs-hosted.com/en/latest/howtos/authenticate.html#personal-access-key) with at least the scopes `Devices.Read` and `Lock.Operate`.

```python
from aiotedee import TedeeCloudClient

async with TedeeCloudClient(personal_token="<your personal key>") as client:
    bridges = await client.get_bridges()
    await client.get_locks()
```

Both clients also accept an existing aiohttp `session`, which they do not close.
