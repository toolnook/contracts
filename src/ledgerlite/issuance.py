"""Check every mint and burn of a Stellar asset against the bank statement.

An issuer creates units when money arrives and destroys them when money is
paid out. This module reads the creations and destructions from the network
and pairs each one with a line of the bank statement, by reference. Whatever
does not pair up is a finding.

Movements come from two places:

* ``horizon_movements``: classic payments from and to the issuing account,
  paired by transaction memo. Always read.
* ``gate_movements``: events of the ``issuance-gate`` Soroban contract, paired
  by the hashed deposit reference. Read as well when a contract is given.
"""

from __future__ import annotations

import base64
import binascii
import csv
import hashlib
import io
import json
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Iterable, Optional

from .soroban_rpc import SorobanRpcClient
from .stellar import STROOPS_PER_XLM, HorizonClient, account_movement

REPORT_SCHEMA = "toolnook.issuance/1"
BANK_COLUMNS = ("reference", "direction", "amount", "booked_on")
ACCOUNT_ID = re.compile(r"G[A-Z2-7]{55}")
CONTRACT_ID = re.compile(r"C[A-Z2-7]{55}")
ASSET_CODE = re.compile(r"[A-Za-z0-9]{1,12}")


class IssuanceInputError(ValueError):
    """The bank statement, the asset or an event could not be used."""


@dataclass(frozen=True)
class BankLine:
    reference: str
    direction: str  # "in" or "out"
    amount: Decimal
    booked_on: date


@dataclass(frozen=True)
class Movement:
    """Units created (``mint``) or destroyed (``burn``) on the network."""

    kind: str
    amount: Decimal
    reference_hash: str  # hex SHA-256; empty when the movement names none
    transaction: str
    at: str


@dataclass(frozen=True)
class Finding:
    code: str
    detail: str
    amount: Decimal
    reference: str = ""
    transaction: str = ""


def hash_reference(reference: str, salt: str = "") -> str:
    """The value to pass to the contract as a deposit or payout reference.

    Bank references are easy to guess, so publish them only with a private
    salt. Use the same salt when checking.
    """
    prefix = f"{salt}\x1f" if salt else ""
    return hashlib.sha256(f"{prefix}{reference}".encode("utf-8")).hexdigest()


def load_bank_csv(content: str) -> list[BankLine]:
    """Parse a statement with reference, direction, amount and booked_on."""
    reader = csv.DictReader(io.StringIO(content.lstrip("\ufeff"), newline=""))
    missing = set(BANK_COLUMNS) - set(reader.fieldnames or ())
    if missing:
        raise IssuanceInputError(f"bank statement: missing columns: {', '.join(sorted(missing))}")
    lines: list[BankLine] = []
    seen: set[tuple[str, str]] = set()
    for number, row in enumerate(reader, start=2):
        reference = (row["reference"] or "").strip()
        direction = (row["direction"] or "").strip().lower()
        if not reference:
            raise IssuanceInputError(f"bank statement line {number}: reference is empty")
        if direction not in ("in", "out"):
            raise IssuanceInputError(f"bank statement line {number}: direction must be in or out")
        if (direction, reference) in seen:
            raise IssuanceInputError(
                f"bank statement line {number}: reference {reference!r} appears twice"
            )
        seen.add((direction, reference))
        try:
            amount = Decimal((row["amount"] or "").strip())
            booked_on = date.fromisoformat((row["booked_on"] or "").strip())
        except (InvalidOperation, ValueError) as error:
            raise IssuanceInputError(
                f"bank statement line {number}: amount must be a number "
                "and booked_on a date (YYYY-MM-DD)"
            ) from error
        if not amount.is_finite() or amount <= 0:
            raise IssuanceInputError(f"bank statement line {number}: amount must be positive")
        lines.append(BankLine(reference, direction, amount, booked_on))
    if not lines:
        raise IssuanceInputError("bank statement has no lines")
    return lines


def horizon_movements(
    client: HorizonClient, asset_code: str, asset_issuer: str, salt: str = ""
) -> list[Movement]:
    """Classic mints and burns: payments from and to the issuing account."""
    found: list[Movement] = []
    asset = (asset_code, asset_issuer)
    for record in client.iter_payment_records(asset_issuer):
        if not record.get("transaction_successful", True):
            continue
        payment = client._parse_payment(record)
        if payment is None:
            continue
        change = account_movement(payment, asset_issuer, asset)
        if change == 0:
            continue
        found.append(
            Movement(
                kind="mint" if change < 0 else "burn",
                amount=abs(change),
                reference_hash=_memo_hash(record.get("transaction", {}), salt),
                transaction=payment.transaction_hash,
                at=payment.created_at,
            )
        )
    return found


def gate_movements(
    client: SorobanRpcClient, contract_id: str, start_ledger: Optional[int] = None
) -> list[Movement]:
    """Mints and redemptions made through an ``issuance-gate`` contract."""
    found = []
    for event in client.iter_contract_events(contract_id, start_ledger):
        movement = parse_gate_event(event)
        if movement is not None:
            found.append(movement)
    return found


def parse_gate_event(event: dict) -> Optional[Movement]:
    """Read one RPC event in JSON form. Returns None for other gate events."""
    try:
        name = event["topicJson"][0]["symbol"]
        if name not in ("minted", "redeemed"):
            return None
        fields = {item["key"]["symbol"]: item["val"] for item in event["valueJson"]["map"]}
        if name == "minted":
            kind, reference = "mint", event["topicJson"][1]["bytes"]
        else:
            kind, reference = "burn", fields["payout_ref"]["bytes"]
        amount = Decimal(int(fields["amount"]["i128"])) / STROOPS_PER_XLM
    except (KeyError, IndexError, TypeError, ValueError) as error:
        raise IssuanceInputError("the contract sent an event this version cannot read") from error
    return Movement(
        kind=kind,
        amount=amount,
        reference_hash=reference,
        transaction=event.get("txHash", ""),
        at=event.get("ledgerClosedAt", ""),
    )


def check_issuance(
    bank: Iterable[BankLine], movements: Iterable[Movement], salt: str = ""
) -> tuple[list[dict], list[Finding]]:
    """Pair movements with bank lines. Returns the pairs and the findings."""
    matched: list[dict] = []
    findings: list[Finding] = []
    lines = list(bank)
    all_movements = list(movements)
    for kind, direction in (("mint", "in"), ("burn", "out")):
        by_hash = {
            hash_reference(line.reference, salt): line
            for line in lines
            if line.direction == direction
        }
        groups: dict[str, list[Movement]] = defaultdict(list)
        for movement in all_movements:
            if movement.kind != kind:
                continue
            if movement.reference_hash in by_hash:
                groups[movement.reference_hash].append(movement)
            else:
                findings.append(_unbacked(kind, movement))
        for key, line in by_hash.items():
            group = groups.get(key, [])
            if not group:
                findings.append(_unused(kind, line))
                continue
            transactions = sorted({m.transaction for m in group})
            total = sum((m.amount for m in group), Decimal("0"))
            if len(transactions) > 1:
                findings.append(
                    Finding(
                        f"duplicate_{kind}",
                        f"{line.reference} was used by {len(transactions)} transactions.",
                        total,
                        line.reference,
                        transactions[-1],
                    )
                )
            elif total != line.amount:
                findings.append(
                    Finding(
                        "amount_mismatch",
                        f"{line.reference}: the bank shows {_plain(line.amount)}, "
                        f"the network shows {_plain(total)}.",
                        abs(total - line.amount),
                        line.reference,
                        transactions[0],
                    )
                )
            else:
                matched.append(
                    {
                        "kind": kind,
                        "reference": line.reference,
                        "amount": _plain(total),
                        "booked_on": line.booked_on.isoformat(),
                        "transaction": transactions[0],
                    }
                )
    return matched, findings


def build_report(
    *,
    asset_code: str,
    asset_issuer: str,
    network: str,
    source: str,
    bank_csv: str,
    movements: list[Movement],
    supply: Optional[Decimal] = None,
    salt: str = "",
) -> dict:
    """The full result, with a hash that changes when anything in it does."""
    matched, findings = check_issuance(load_bank_csv(bank_csv), movements, salt)
    minted = sum((m.amount for m in movements if m.kind == "mint"), Decimal("0"))
    burned = sum((m.amount for m in movements if m.kind == "burn"), Decimal("0"))
    report = {
        "schema": REPORT_SCHEMA,
        "asset": {"code": asset_code, "issuer": asset_issuer, "network": network},
        "source": source,
        "bank_statement_sha256": hashlib.sha256(bank_csv.encode("utf-8")).hexdigest(),
        "totals": {
            "minted": _plain(minted),
            "burned": _plain(burned),
            "net_issued": _plain(minted - burned),
            "supply_on_network": None if supply is None else _plain(supply),
        },
        "status": "needs_review" if findings else "matched",
        "matched": matched,
        "findings": [
            {
                "code": f.code,
                "detail": f.detail,
                "amount": _plain(f.amount),
                "reference": f.reference,
                "transaction": f.transaction,
            }
            for f in findings
        ],
        "limitations": [
            "The bank statement is taken as given; it is not verified with the bank.",
            "This report is not an audit and does not prove reserves or solvency.",
        ],
    }
    if "issuance-gate" in source:
        report["limitations"].append(
            "RPC servers keep about a week of contract events; older gate mints are not seen."
        )
    report["report_sha256"] = hash_report(report)
    return report


def hash_report(report: dict) -> str:
    """SHA-256 of the report's canonical JSON, leaving out the hash itself."""
    body = {key: value for key, value in report.items() if key != "report_sha256"}
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def run_check(
    *,
    asset_code: str,
    asset_issuer: str,
    network: str,
    bank_csv: str,
    contract_id: str = "",
    salt: str = "",
    horizon: Optional[HorizonClient] = None,
    rpc: Optional[SorobanRpcClient] = None,
) -> dict:
    """Fetch the movements and the supply, then build the report."""
    if network not in ("public", "testnet"):
        raise IssuanceInputError("network must be public or testnet")
    if not ASSET_CODE.fullmatch(asset_code):
        raise IssuanceInputError("asset_code must be 1 to 12 letters or digits")
    if not ACCOUNT_ID.fullmatch(asset_issuer):
        raise IssuanceInputError("asset_issuer must be a Stellar public key (G...)")
    if contract_id and not CONTRACT_ID.fullmatch(contract_id):
        raise IssuanceInputError("contract_id must be a contract address (C...)")
    load_bank_csv(bank_csv)  # refuse bad input before calling the network

    horizon = horizon or HorizonClient(network=network)
    # The issuing account can mint around the gate until it is locked, so its
    # own payments are read either way. Horizon lists contract mints as another
    # operation type, which horizon_movements skips: nothing is counted twice.
    movements = horizon_movements(horizon, asset_code, asset_issuer, salt)
    source = "horizon"
    if contract_id:
        movements += gate_movements(rpc or SorobanRpcClient(network=network), contract_id)
        source = f"horizon+issuance-gate:{contract_id}"
    return build_report(
        asset_code=asset_code,
        asset_issuer=asset_issuer,
        network=network,
        source=source,
        bank_csv=bank_csv,
        movements=movements,
        supply=horizon.get_asset_supply(asset_code, asset_issuer),
        salt=salt,
    )


def _memo_hash(transaction: dict, salt: str) -> str:
    memo, memo_type = transaction.get("memo"), transaction.get("memo_type", "none")
    if not memo or memo_type == "none":
        return ""
    if memo_type in ("hash", "return"):
        # Horizon sends hash memos as base64. They already hold the hash.
        try:
            return base64.b64decode(memo, validate=True).hex()
        except binascii.Error:
            return ""
    return hash_reference(str(memo), salt)


def _unbacked(kind: str, movement: Movement) -> Finding:
    if kind == "mint":
        code, what = "mint_without_deposit", "minted with no matching deposit"
    else:
        code, what = "burn_without_payout", "burned with no matching payout"
    return Finding(
        code,
        f"{_plain(movement.amount)} {what} in the statement.",
        movement.amount,
        transaction=movement.transaction,
    )


def _unused(kind: str, line: BankLine) -> Finding:
    if kind == "mint":
        code, what = "deposit_not_minted", "arrived at the bank but was never minted"
    else:
        code, what = "payout_without_burn", "was paid out but never burned"
    return Finding(code, f"{line.reference}: {_plain(line.amount)} {what}.", line.amount, line.reference)


def _plain(value: Decimal) -> str:
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text
