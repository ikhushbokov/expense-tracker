"""The bot's connection to Telegram, with retries for short network drops.

The owner's link to api.telegram.org drops for a few seconds at a time. The
library tries each request once, so a single drop lost the reply to a message
that had already been recorded. RetryingRequest repeats a request, but only
when it provably never left this machine: the connection couldn't be opened
(httpx.ConnectError, which covers DNS and TLS failures, or ConnectTimeout) or
no pooled connection was free (PoolTimeout). A read timeout or a connection
that broke mid-request is ambiguous -- Telegram may already have sent the
message -- and repeating it could show "Expense recorded" twice, so those are
raised as before.

Not used for getUpdates: polling has its own retry loop.
"""

from __future__ import annotations

import asyncio
import logging

import httpx
from telegram.error import NetworkError
from telegram.request import HTTPXRequest

logger = logging.getLogger(__name__)

# Waits between attempts. Updates are handled one at a time, so the total
# (4 attempts x CONNECT_TIMEOUT + these) is how long a dead link can hold up
# the next message: about 24 seconds.
RETRY_DELAYS = (0.5, 1.0, 2.0)
CONNECT_TIMEOUT = 5.0
READ_TIMEOUT = 15.0

_NEVER_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


def never_sent(exc: BaseException) -> bool:
    """True if this library error wraps a failure from before anything was sent."""
    return isinstance(exc.__cause__, _NEVER_SENT)


class RetryingRequest(HTTPXRequest):
    def __init__(self) -> None:
        # 256 is what the library's builder uses for its own bot request;
        # HTTPXRequest's own default of 1 would make jobs and replies queue.
        super().__init__(connection_pool_size=256, connect_timeout=CONNECT_TIMEOUT, read_timeout=READ_TIMEOUT)

    async def do_request(self, *args, **kwargs) -> tuple[int, bytes]:
        for attempt, delay in enumerate(RETRY_DELAYS, start=1):
            try:
                return await super().do_request(*args, **kwargs)
            except NetworkError as exc:  # TimedOut is a NetworkError too
                if not never_sent(exc):
                    raise
                logger.warning("Couldn't reach Telegram (attempt %d), retrying: %r", attempt, exc.__cause__)
            await asyncio.sleep(delay)
        return await super().do_request(*args, **kwargs)
