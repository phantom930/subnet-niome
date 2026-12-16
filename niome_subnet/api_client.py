"""HTTP client for the owner API, used by the miner, the validator and `niome round`."""

from __future__ import annotations

from typing import Any, Optional

import httpx

from .errors import ChainFailure, NiomeError, NotReady

_transport: Optional[httpx.AsyncBaseTransport] = None


def set_transport(transport: Optional[httpx.AsyncBaseTransport]) -> None:
    """Tests route requests to an in-process app (httpx.ASGITransport)."""
    global _transport
    _transport = transport


class OwnerApi:
    def __init__(self, base_url: str, *, timeout: float = 10.0):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url=self.base_url, timeout=self.timeout, transport=_transport)

    async def _get(self, path: str, params: Optional[dict] = None) -> httpx.Response:
        try:
            async with self._client() as c:
                return await c.get(path, params={k: v for k, v in (params or {}).items() if v is not None})
        except httpx.HTTPError as e:
            raise ChainFailure("API_UNREACHABLE", f"owner API {self.base_url} unreachable: {e}") from e

    async def _post(self, path: str, body: dict) -> httpx.Response:
        try:
            async with self._client() as c:
                return await c.post(path, json=body)
        except httpx.HTTPError as e:
            raise ChainFailure("API_UNREACHABLE", f"owner API {self.base_url} unreachable: {e}") from e

    async def get_json(self, path: str, params: Optional[dict] = None) -> dict:
        return self._parse(path, await self._get(path, params))

    async def post_json(self, path: str, body: dict) -> dict:
        return self._parse(path, await self._post(path, body))

    @staticmethod
    def _parse(path: str, r: httpx.Response) -> dict:
        try:
            body: Any = r.json()
        except ValueError:
            raise ChainFailure("API_BAD_RESPONSE", f"{path}: HTTP {r.status_code}, not JSON") from None
        if r.status_code >= 400:
            err = (body or {}).get("error") or {}
            code = str(err.get("code") or f"HTTP_{r.status_code}")
            msg = str(err.get("message") or f"HTTP {r.status_code}")
            if r.status_code == 429 or r.status_code >= 500:
                raise ChainFailure(code, f"owner API: {msg}")
            if r.status_code == 409 or code == "ROUND_NOT_FOUND":
                raise NotReady(code, f"owner API: {msg}")
            raise NiomeError(code, f"owner API: {msg}", exit_code=4 if r.status_code == 400 else 1)
        return body

    async def current_round(self) -> dict:
        return await self.get_json("/v1/rounds/current")

    async def round(self, round_id: str) -> dict:
        return await self.get_json(f"/v1/rounds/{round_id}")

    async def rounds(self, limit: int = 50) -> dict:
        return await self.get_json("/v1/rounds", {"limit": limit})

    async def submission(self, round_id: str, hotkey: str) -> dict:
        return await self.get_json(f"/v1/submissions/{round_id}/{hotkey}")

    async def precheck(self, round_id: str, hotkey: str, payload: str) -> dict:
        """Ask the owner whether this commit would pass verification now (nothing is written)."""
        return await self.post_json("/v1/submissions/precheck",
                                    {"round_id": round_id, "hotkey": hotkey, "payload": payload})

    async def payments(self, *, coldkey: str, unused: bool = True, round_id: Optional[str] = None) -> dict:
        return await self.get_json("/v1/payments", {"coldkey": coldkey, "unused": int(unused), "round": round_id})

    async def weights_latest(self) -> tuple[bytes, Optional[str], Optional[str]]:
        """Raw vector bytes and the signature/signer headers, unparsed."""
        r = await self._get("/v1/weights/latest")
        if r.status_code != 200:
            raise ChainFailure("API_NO_VECTOR", f"owner API returned HTTP {r.status_code} for /v1/weights/latest")
        return r.content, r.headers.get("X-Niome-Signature"), r.headers.get("X-Niome-Signer")

    async def results(self, round_id: str) -> dict:
        """Scores and decisions of a published round (NotReady NOT_PUBLISHED before)."""
        return await self.get_json(f"/v1/rounds/{round_id}/results")

    async def leaderboard(self, limit: int = 50) -> dict:
        """The current king and the shares of the latest published rounds."""
        return await self.get_json("/v1/leaderboard", {"limit": limit})
