from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

import httpx
from telegram.error import TimedOut

from bot.telegram_request import TelegramRequest


class TelegramRequestTests(IsolatedAsyncioTestCase):
    async def test_retries_connection_timeout_once(self):
        request = TelegramRequest()
        self.addAsyncCleanup(request.shutdown)
        with patch.object(httpx.AsyncClient, "request", new_callable=AsyncMock) as send:
            send.side_effect = [httpx.ConnectTimeout("connection"), httpx.Response(200, content=b"ok")]
            result = await request.do_request("https://telegram.invalid/sendMessage", "POST")
        self.assertEqual(result, (200, b"ok"))
        self.assertEqual(send.await_count, 2)

    async def test_does_not_resend_on_read_timeout(self):
        request = TelegramRequest()
        self.addAsyncCleanup(request.shutdown)
        with patch.object(httpx.AsyncClient, "request", new_callable=AsyncMock) as send:
            send.side_effect = httpx.ReadTimeout("response")
            with self.assertRaises(TimedOut):
                await request.do_request("https://telegram.invalid/sendMessage", "POST")
        send.assert_awaited_once()
