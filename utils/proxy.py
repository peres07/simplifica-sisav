import asyncio
import logging
import time
from typing import Optional

logger = logging.getLogger(__name__)


class ProxyManager:
    """Manages a list of proxies with automatic rotation and failure blacklisting.

    Supports HTTP, HTTPS, and SOCKS5 proxy URLs.
    Failed proxies are temporarily blacklisted (cooldown period) and
    automatically re-tried after the cooldown expires.
    """

    def __init__(self, proxy_list: list[str], cooldown: int = 300) -> None:
        self._proxies: list[tuple[int, str]] = list(enumerate(proxy_list))
        self._blacklist: dict[str, float] = {}
        self._cooldown = cooldown
        self._lock = asyncio.Lock()

    async def get_proxy(self) -> Optional[str]:
        """Return the next available proxy URL, or None if all are blacklisted."""
        if not self._proxies:
            return None

        async with self._lock:
            now = time.time()
            # Clean expired blacklist entries
            self._blacklist = {
                p: t for p, t in self._blacklist.items() if t > now
            }

            available = [
                (i, p) for i, p in self._proxies if p not in self._blacklist
            ]
            if not available:
                logger.warning("All proxies are blacklisted. Waiting for cooldown.")
                return None

            # Round-robin: take the first available, rotate it to the end
            idx, proxy = available[0]
            self._proxies = [(i, p) for i, p in self._proxies if i != idx] + [
                (idx, proxy)
            ]
            return proxy

    async def mark_failed(self, proxy: str) -> None:
        """Temporarily blacklist a proxy after a failure.

        The proxy will be unavailable for `self._cooldown` seconds.
        """
        async with self._lock:
            self._blacklist[proxy] = time.time() + self._cooldown
            logger.info("Proxy %s blacklisted for %ds", proxy, self._cooldown)

    @classmethod
    def from_settings(
        cls, proxy_list_str: str, use_proxy: bool = True
    ) -> Optional["ProxyManager"]:
        """Factory: create a ProxyManager from the .env configuration.

        Returns None if proxy support is disabled or no proxies are listed.
        """
        if not use_proxy or not proxy_list_str:
            return None
        proxies = [p.strip() for p in proxy_list_str.split(",") if p.strip()]
        if not proxies:
            return None
        logger.info("Proxy support enabled with %d proxies", len(proxies))
        return cls(proxies)
