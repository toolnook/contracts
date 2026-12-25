"""Command line for the issuance check."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .issuance import IssuanceInputError, hash_reference, run_check
from .soroban_rpc import SorobanRpcError
from .stellar import HorizonError


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="issuance-check",
        description="Pair every mint and burn of a Stellar asset with the bank statement.",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    check = commands.add_parser("check", help="Run the check and print the report")
    check.add_argument("--asset-code", required=True)
    check.add_argument("--asset-issuer", required=True, help="Issuer public key (G...)")
    check.add_argument("--network", choices=("public", "testnet"), default="testnet")
    check.add_argument("--bank", required=True, type=Path, help="Bank statement CSV")
    check.add_argument("--contract", default="", help="issuance-gate contract (C...); omit for classic payments")
    check.add_argument("--salt", default="", help="Salt used when hashing references")
    check.add_argument("--output", type=Path, help="Write the report here instead of printing it")

    hashed = commands.add_parser("hash", help="Hash a bank reference for the contract")
    hashed.add_argument("reference")
    hashed.add_argument("--salt", default="")

    args = parser.parse_args(argv)
    if args.command == "hash":
        print(hash_reference(args.reference, args.salt))
        return 0
    try:
        report = run_check(
            asset_code=args.asset_code,
            asset_issuer=args.asset_issuer,
            network=args.network,
            bank_csv=args.bank.read_text(encoding="utf-8"),
            contract_id=args.contract,
            salt=args.salt,
        )
    except (IssuanceInputError, HorizonError, SorobanRpcError, OSError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 2
    text = json.dumps(report, indent=2, ensure_ascii=False)
    if args.output:
        args.output.write_text(text + "\n", encoding="utf-8")
        print(f"{report['status']}: {len(report['matched'])} matched, {len(report['findings'])} to review")
    else:
        print(text)
    return 0 if report["status"] == "matched" else 1


if __name__ == "__main__":
    sys.exit(main())
