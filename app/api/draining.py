"""Let active metadata requests finish across a settings change."""


class DrainingClient:
    _active = 0
    _closing = False

    async def _get(self, *args, **kwargs):
        if self._closing:
            raise RuntimeError("Provider settings changed. Retry the lookup.")
        self._active += 1
        try:
            return await self._client.get(*args, **kwargs)
        finally:
            self._active -= 1
            if self._closing and not self._active:
                await self._client.aclose()

    async def close(self):
        self._closing = True
        if not self._active:
            await self._client.aclose()
