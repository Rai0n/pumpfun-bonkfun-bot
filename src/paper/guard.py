"""The paper-mode guard: a client that cannot sign or send, by construction.

`PaperSolanaClient` replaces `SolanaClient` for a paper bot. Three layers keep a
transaction from leaving the process:

1. `build_and_send_transaction` raises `PaperModeViolation`.
2. The `AsyncClient` it hands out sends every request through a provider that
   refuses any JSON-RPC method not on `READ_ONLY_RPC_METHODS` (so
   `sendTransaction`, `simulateTransaction` and `requestAirdrop` are refused
   before a byte reaches the network, as is any method added later).
3. `post_rpc` applies the same allow-list to the raw requests the bot builds.

`PaperKeypair` is a freshly generated throwaway; it is never written to disk.
"""

import json
from typing import Any

from solana.rpc.async_api import AsyncClient
from solana.rpc.async_http_provider import AsyncHTTPProvider
from solders.keypair import Keypair

from core.client import SolanaClient

#: JSON-RPC methods a paper bot may call. Everything else is refused.
READ_ONLY_RPC_METHODS: frozenset[str] = frozenset(
    {
        "getAccountInfo",
        "getMultipleAccounts",
        "getTokenAccountBalance",
        "getTokenAccountsByOwner",
        "getTokenLargestAccounts",
        "getTokenSupply",
        "getBalance",
        "getSlot",
        "getBlockHeight",
        "getHealth",
        "getVersion",
        "getLatestBlockhash",
        "getTransaction",
        "getSignatureStatuses",
        "getRecentPrioritizationFees",
        "getEpochInfo",
        "getBlockTime",
    }
)


class PaperModeViolation(RuntimeError):  # noqa: N818 - names the rule broken
    """Something tried to sign or send a transaction in paper mode."""


def check_rpc_method(method: object) -> None:
    """Raise `PaperModeViolation` unless `method` is a read-only RPC method."""
    if method not in READ_ONLY_RPC_METHODS:
        raise PaperModeViolation(f"paper mode refuses RPC method {method!r}")  # noqa: TRY003


def _check_request_body(content: str | bytes) -> None:
    """Check every method in a JSON-RPC body (single or batch); unreadable is refused."""
    try:
        body: Any = json.loads(content)
    except (TypeError, ValueError) as e:
        raise PaperModeViolation("paper mode refuses an unreadable RPC body") from e  # noqa: TRY003
    for request in body if isinstance(body, list) else [body]:
        check_rpc_method(request.get("method") if isinstance(request, dict) else None)


class _ReadOnlyProvider(AsyncHTTPProvider):
    """An HTTP provider that refuses any request that is not a read."""

    async def _post_request(self, content, headers):  # noqa: ANN001
        _check_request_body(content)
        return await super()._post_request(content, headers)

    async def _post_request_once(self, content, headers):  # noqa: ANN001
        _check_request_body(content)
        return await super()._post_request_once(content, headers)


class _ReadOnlyAsyncClient(AsyncClient):
    """An `AsyncClient` whose provider is read-only and whose senders raise."""

    def __init__(self, endpoint: str) -> None:
        super().__init__(endpoint)
        old = self._provider
        self._provider = _ReadOnlyProvider(endpoint)
        del old

    async def send_transaction(self, *args, **kwargs):  # noqa: ANN002, ANN003
        raise PaperModeViolation("send_transaction called in paper mode")  # noqa: TRY003

    async def send_raw_transaction(self, *args, **kwargs):  # noqa: ANN002, ANN003
        raise PaperModeViolation("send_raw_transaction called in paper mode")  # noqa: TRY003

    async def simulate_transaction(self, *args, **kwargs):  # noqa: ANN002, ANN003
        raise PaperModeViolation("simulate_transaction called in paper mode")  # noqa: TRY003

    async def request_airdrop(self, *args, **kwargs):  # noqa: ANN002, ANN003
        raise PaperModeViolation("request_airdrop called in paper mode")  # noqa: TRY003


class PaperSolanaClient(SolanaClient):
    """A `SolanaClient` that reads the chain and can never send to it."""

    paper_mode = True

    async def start_blockhash_updater(self, interval: float = 5.0) -> None:
        """No-op: nothing is sent, so no blockhash is needed (and no RPC spent)."""

    async def get_client(self) -> AsyncClient:
        """The shared read-only `AsyncClient`."""
        if self._client is None:
            self._client = _ReadOnlyAsyncClient(self.rpc_endpoint)
        return self._client

    async def build_and_send_transaction(self, *args, **kwargs):  # noqa: ANN002, ANN003, ANN201
        """Always raises: a paper bot has no send path."""
        raise PaperModeViolation("build_and_send_transaction called in paper mode")  # noqa: TRY003

    async def post_rpc(self, body: dict[str, Any], *args, **kwargs):  # noqa: ANN002, ANN003, ANN201
        """`SolanaClient.post_rpc`, for read-only methods only."""
        check_rpc_method(body.get("method") if isinstance(body, dict) else None)
        return await super().post_rpc(body, *args, **kwargs)


def throwaway_keypair() -> Keypair:
    """A fresh keypair that holds nothing; kept in memory, never persisted."""
    return Keypair()
