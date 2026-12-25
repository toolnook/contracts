"""Minimal Soroban RPC client for reading contract events."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Iterator, Optional

RPC_URLS = {
    "testnet": "https://soroban-testnet.stellar.org",
    # There is no public RPC run by SDF for the public network: set
    # TOOLNOOK_RPC_PUBLIC_URL to your provider's address.
    "public": "",
}
RPC_URL_ENV = {
    "public": "TOOLNOOK_RPC_PUBLIC_URL",
    "testnet": "TOOLNOOK_RPC_TESTNET_URL",
}
PAGE_SIZE = 1000


class SorobanRpcError(RuntimeError):
    """The RPC server could not be reached or refused the request."""


class SorobanRpcClient:
    def __init__(self, network: str = "testnet", url: str = ""):
        self.url = url or os.environ.get(RPC_URL_ENV[network], "") or RPC_URLS[network]
        if not self.url:
            raise SorobanRpcError(f"set {RPC_URL_ENV[network]} to a Soroban RPC address")

    def call(self, method: str, params: Optional[dict] = None) -> dict:
        body: dict = {"jsonrpc": "2.0", "id": 1, "method": method}
        if params is not None:
            body["params"] = params
        request = urllib.request.Request(
            self.url,
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                answer = json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, ValueError) as error:
            raise SorobanRpcError(f"{method} failed: {error}") from error
        if "error" in answer:
            raise SorobanRpcError(f"{method} failed: {answer['error'].get('message')}")
        return answer["result"]

    def iter_contract_events(
        self, contract_id: str, start_ledger: Optional[int] = None
    ) -> Iterator[dict]:
        """Yield a contract's events, oldest first.

        RPC servers keep about a week of events. Without ``start_ledger`` this
        starts at the oldest ledger the server still has.
        """
        if start_ledger is None:
            start_ledger = self.call("getHealth")["oldestLedger"]
        pagination: dict = {"limit": PAGE_SIZE}
        params: dict = {
            "startLedger": start_ledger,
            "filters": [{"type": "contract", "contractIds": [contract_id]}],
            "pagination": pagination,
            "xdrFormat": "json",
        }
        while True:
            page = self.call("getEvents", params)
            for event in page["events"]:
                if event.get("inSuccessfulContractCall", True):
                    yield event
            cursor = page.get("cursor", "")
            # One request scans a limited range of ledgers, so an empty page
            # is only the end once the cursor has caught up with the network.
            if (
                not cursor
                or cursor == pagination.get("cursor")
                or (not page["events"] and cursor_ledger(cursor) >= page["latestLedger"])
            ):
                return
            params.pop("startLedger", None)
            pagination["cursor"] = cursor


def cursor_ledger(cursor: str) -> int:
    """The ledger in an event cursor such as ``0005130234287181824-0000000001``."""
    return int(cursor.split("-", 1)[0]) >> 32
