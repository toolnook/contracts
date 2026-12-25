"""
Stellar Horizon integration for the Toolnook Contracts ledger.

Fetches XLM and asset payments from the Stellar Horizon API and
converts them into double-entry transactions that can be added to
the ledger. This bridges on-chain Stellar payments with off-chain
bookkeeping so businesses accepting XLM can reconcile their books.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from decimal import Decimal
from typing import Callable, Iterator, Optional
from urllib.parse import parse_qs, urlencode, urlparse


# ── Constants ──────────────────────────────────────────────

HORIZON_URLS = {
    "public": "https://horizon.stellar.org",
    "testnet": "https://horizon-testnet.stellar.org",
}

NETWORK_PASSPHRASES = {
    "public": "Public Global Stellar Network ; September 2015",
    "testnet": "Test SDF Network ; September 2015",
}

# Set these to send Horizon traffic through another endpoint, such as the
# Toolnook gateway, which adds caching and rate limiting.
HORIZON_URL_ENV = {
    "public": "TOOLNOOK_HORIZON_PUBLIC_URL",
    "testnet": "TOOLNOOK_HORIZON_TESTNET_URL",
}

RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
PATH_PAYMENT_TYPES = frozenset(
    {"path_payment", "path_payment_strict_receive", "path_payment_strict_send"}
)

# 1 XLM = 10,000,000 stroops
STROOPS_PER_XLM = Decimal("10000000")


# ── Data classes ───────────────────────────────────────────

@dataclass
class StellarPayment:
    """A single payment operation on the Stellar network."""
    id: str
    source_account: str
    destination: str
    amount: Decimal
    asset_code: str  # "XLM" for native, or asset code like "USDC"
    asset_issuer: str  # empty for native XLM
    transaction_hash: str
    created_at: str  # ISO timestamp
    memo: str = ""
    payment_type: str = "payment"  # payment, create_account, path_payment
    # Path payments debit the sender in one asset and pay out in another.
    sent_amount: Optional[Decimal] = None
    sent_asset_code: str = ""
    sent_asset_issuer: str = ""

    def to_entry_amount(self) -> Decimal:
        """Return the amount as a Decimal in the asset's units."""
        return self.amount

    def is_native(self) -> bool:
        """Whether this payment is in native XLM."""
        return self.asset_code == "XLM" and self.asset_issuer == ""


@dataclass
class StellarAccount:
    """A Stellar account tracked in the ledger."""
    account_id: str  # G... public key
    label: str = ""
    network: str = "public"

    def is_valid(self) -> bool:
        """Check if the account ID looks like a valid Stellar public key."""
        return len(self.account_id) == 56 and self.account_id.startswith("G")


# ── Horizon client ─────────────────────────────────────────

class HorizonError(RuntimeError):
    """Horizon could not be reached or returned an unusable answer."""


class HorizonClient:
    """Minimal HTTP client for Stellar Horizon REST API.

    Only uses the standard library (urllib), so there is nothing to install.
    Follows Horizon's cursors and retries rate limits and server errors.
    """

    def __init__(
        self,
        network: str = "public",
        base_url: str = "",
        max_retries: int = 3,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.network = network
        fallback = HORIZON_URLS.get(network, HORIZON_URLS["public"])
        configured = os.environ.get(HORIZON_URL_ENV.get(network, ""), "")
        self.base_url = (base_url or configured or fallback).rstrip("/")
        self.max_retries = max_retries
        self._sleep = sleep

    def _get(self, path: str) -> dict:
        """GET a Horizon path as JSON. A 404 comes back as an empty dict."""
        url = f"{self.base_url}{path}"
        req = urllib.request.Request(url, headers={"Accept": "application/hal+json"})
        attempt = 0
        while True:
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    # parse_float keeps every decimal digit Horizon sent.
                    return json.loads(resp.read().decode("utf-8"), parse_float=Decimal)
            except urllib.error.HTTPError as error:
                if error.code == 404:
                    return {}
                if error.code not in RETRY_STATUSES or attempt >= self.max_retries:
                    raise HorizonError(f"Horizon answered {error.code} for {path}") from error
                delay = _retry_after(error.headers.get("Retry-After")) or 2.0**attempt
            except (urllib.error.URLError, TimeoutError) as error:
                if attempt >= self.max_retries:
                    raise HorizonError(f"cannot reach Horizon: {error}") from error
                delay = 2.0**attempt
            except ValueError as error:
                raise HorizonError(f"Horizon sent invalid JSON for {path}") from error
            attempt += 1
            self._sleep(min(delay, 30.0))

    def get_account(self, account_id: str) -> dict:
        """Fetch account details from Horizon."""
        return self._get(f"/accounts/{account_id}")

    def iter_payment_records(self, account_id: str, cursor: str = "") -> Iterator[dict]:
        """Yield raw payment operations, oldest first, across every page."""
        limit = 200
        while True:
            query = {"limit": limit, "order": "asc", "join": "transactions"}
            if cursor:
                query["cursor"] = cursor
            data = self._get(f"/accounts/{account_id}/payments?{urlencode(query)}")
            records = data.get("_embedded", {}).get("records", [])
            yield from records
            if len(records) < limit:
                return
            cursor = records[-1]["paging_token"]

    def get_asset_supply(self, asset_code: str, asset_issuer: str) -> Optional[Decimal]:
        """Total units of an issued asset held anywhere on the network.

        Adds up trustlines in every authorization state, claimable balances,
        liquidity pools and contract balances. Returns None when Horizon has
        no record of the asset.
        """
        query = urlencode({"asset_code": asset_code, "asset_issuer": asset_issuer})
        records = self._get(f"/assets?{query}").get("_embedded", {}).get("records", [])
        for record in records:
            if (record.get("asset_code"), record.get("asset_issuer")) != (
                asset_code,
                asset_issuer,
            ):
                continue
            held = sum((Decimal(str(v)) for v in record.get("balances", {}).values()), Decimal("0"))
            for key in ("claimable_balances_amount", "liquidity_pools_amount", "contracts_amount"):
                held += Decimal(str(record.get(key, "0")))
            return held
        return None

    def get_payments(
        self,
        account_id: str,
        cursor: str = "",
        limit: int = 100,
    ) -> tuple[list[StellarPayment], Optional[str]]:
        """Fetch payment operations for an account.

        Returns a list of StellarPayment objects and the next pagination
        cursor (or None if there are no more results).
        """
        query = {"limit": limit, "order": "asc", "join": "transactions"}
        if cursor:
            query["cursor"] = cursor
        data = self._get(f"/accounts/{account_id}/payments?{urlencode(query)}")
        records = data.get("_embedded", {}).get("records", [])
        parsed = (self._parse_payment(record) for record in records)
        payments = [payment for payment in parsed if payment]

        next_link = data.get("_links", {}).get("next", {}).get("href", "")
        next_cursor = None
        if next_link and records:
            next_cursor = parse_qs(urlparse(next_link).query).get("cursor", [None])[0]
        return payments, next_cursor

    def get_all_payments(
        self,
        account_id: str,
        max_records: int = 1000,
    ) -> list[StellarPayment]:
        """Fetch all payments for an account, handling pagination."""
        all_payments: list[StellarPayment] = []
        cursor: Optional[str] = ""
        # A page can hold only operations this parser skips, so an empty page
        # of payments is not the end; a missing cursor is.
        while cursor is not None and len(all_payments) < max_records:
            payments, cursor = self.get_payments(account_id, cursor)
            all_payments.extend(payments)
        return all_payments[:max_records]

    def _parse_payment(self, record: dict) -> Optional[StellarPayment]:
        """Parse a Horizon payment operation record into a StellarPayment."""
        ptype = record.get("type", "payment")
        common = dict(
            id=record.get("id", ""),
            transaction_hash=record.get("transaction_hash", ""),
            created_at=record.get("created_at", ""),
            memo=record.get("transaction", {}).get("memo", ""),
        )
        if ptype == "payment" or ptype in PATH_PAYMENT_TYPES:
            return StellarPayment(
                # "from" is who paid; "source_account" only signed the operation.
                source_account=record.get("from") or record.get("source_account", ""),
                destination=record.get("to", ""),
                amount=Decimal(str(record.get("amount", "0"))),
                asset_code=record.get("asset_code", "XLM"),
                asset_issuer=record.get("asset_issuer", ""),
                payment_type="payment" if ptype == "payment" else "path_payment",
                sent_amount=_optional_decimal(record.get("source_amount")),
                sent_asset_code=record.get("source_asset_code", "XLM"),
                sent_asset_issuer=record.get("source_asset_issuer", ""),
                **common,
            )
        if ptype == "create_account":
            return StellarPayment(
                source_account=record.get("funder", ""),
                destination=record.get("account", ""),
                amount=Decimal(str(record.get("starting_balance", "0"))),
                asset_code="XLM",
                asset_issuer="",
                payment_type="create_account",
                **common,
            )
        return None

    def get_latest_ledger(self) -> dict:
        """Fetch the latest ledger from Horizon."""
        data = self._get("/ledgers?limit=1&order=desc")
        records = data.get("_embedded", {}).get("records", [])
        return records[0] if records else {}


# ── Helpers ────────────────────────────────────────────────

def stroops_to_xlm(stroops: int | str) -> Decimal:
    """Convert stroops to XLM (1 XLM = 10,000,000 stroops)."""
    value = Decimal(str(stroops))
    return value / STROOPS_PER_XLM


def xlm_to_stroops(xlm: Decimal) -> int:
    """Convert XLM to stroops."""
    return int(xlm * STROOPS_PER_XLM)


def format_xlm(amount: Decimal) -> str:
    """Format an XLM amount for display."""
    return f"{amount:.7f} XLM"


def is_valid_account_id(account_id: str) -> bool:
    """Check if a string looks like a valid Stellar account ID (G..., 56 chars)."""
    return len(account_id) == 56 and account_id.startswith("G")


def payment_to_description(payment: StellarPayment) -> str:
    """Generate a human-readable description for a Stellar payment."""
    asset = payment.asset_code if payment.is_native() else f"{payment.asset_code}:{payment.asset_issuer[:8]}"
    direction = "from" if payment.source_account else ""
    source = payment.source_account[:12] + "..." if payment.source_account else "network"
    return f"Stellar {payment.payment_type}: {format_xlm(payment.amount) if payment.is_native() else payment.amount} {asset} {direction} {source}"


def account_movement(
    payment: StellarPayment,
    account_id: str,
    asset: tuple[str, str] = ("XLM", ""),
) -> Decimal:
    """What a payment did to one account's balance of one asset.

    Positive when units arrived, negative when they left, zero when the
    payment did not touch that asset or the account paid itself.
    """
    change = Decimal("0")
    if payment.destination == account_id and asset == (payment.asset_code, payment.asset_issuer):
        change += payment.amount
    if payment.source_account == account_id:
        if payment.sent_amount is None:
            sent, sent_asset = payment.amount, (payment.asset_code, payment.asset_issuer)
        else:
            sent = payment.sent_amount
            sent_asset = (payment.sent_asset_code, payment.sent_asset_issuer)
        if asset == sent_asset:
            change -= sent
    return change


def reconcile_payments(
    payments: list[StellarPayment],
    ledger_account: str = "Stellar Wallet",
    revenue_account: str = "Revenue",
    *,
    expense_account: str = "Expenses",
    account_id: str = "",
    asset: tuple[str, str] = ("XLM", ""),
) -> list:
    """Convert Stellar payments into balanced double-entry transactions.

    With ``account_id``, money that arrived debits the wallet and credits
    revenue, money that left debits expenses and credits the wallet, and
    payments that did not move ``asset`` for that account are skipped.
    Without it, every payment is treated as incoming.
    """
    from .models import Entry, Transaction

    transactions: list[Transaction] = []
    for payment in payments:
        change = account_movement(payment, account_id, asset) if account_id else payment.amount
        if change == 0:
            continue
        amount = abs(change)
        if change > 0:
            payee = payment.source_account
            entries = [
                Entry(account=ledger_account, debit=amount),
                Entry(account=revenue_account, credit=amount),
            ]
        else:
            payee = payment.destination
            entries = [
                Entry(account=expense_account, debit=amount),
                Entry(account=ledger_account, credit=amount),
            ]
        transactions.append(
            Transaction(
                # The operation id is unique on the network, so a second sync
                # can recognise what it already imported.
                id=f"stellar-{payment.id}" if payment.id else "",
                date=payment.created_at[:10] if payment.created_at else "",
                description=payment_to_description(payment),
                payee=payee[:16],
                tags=["stellar", payment.asset_code.lower()],
                entries=entries,
            )
        )
    return transactions


def _optional_decimal(value: object) -> Optional[Decimal]:
    return None if value is None else Decimal(str(value))


def _retry_after(value: Optional[str]) -> float:
    return float(value) if value and value.isdigit() else 0.0
