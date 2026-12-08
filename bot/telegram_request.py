import logging

import httpx
from telegram.error import TimedOut
from telegram.request import HTTPXRequest

logger = logging.getLogger(__name__)


class TelegramRequest(HTTPXRequest):
    async def do_request(self, *args, **kwargs) -> tuple[int, bytes]:
        try:
            return await super().do_request(*args, **kwargs)
        except TimedOut as error:
            # A connect timeout happens before sending. After a read timeout,
            # the Telegram API might already have accepted the message.
            if not isinstance(error.__cause__, httpx.ConnectTimeout):
                raise
            logger.warning("Telegram connection timed out; retrying once")
            return await super().do_request(*args, **kwargs)
