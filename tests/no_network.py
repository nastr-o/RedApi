"""Imported first by every test module: no test may reach Reddit (or anything else) from the machine running the tests.
Live checks go through the deployed service's /probe route instead. Any HTTP attempt raises at once."""

import curl_cffi.requests as _cffi


class NetworkBlocked(RuntimeError):
    pass


async def _blocked(self, *args, **kwargs):
    raise NetworkBlocked("tests must not make network requests")


for _name in ("request", "get", "post"):
    setattr(_cffi.AsyncSession, _name, _blocked)
