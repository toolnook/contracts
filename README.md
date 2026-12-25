![Toolnook](docs/assets/toolnook-logo.svg)

# Toolnook Contracts

**Issuance control for assets on Stellar: every mint has a deposit behind it, and you can prove which one.**

If you issue a stablecoin or any other backed asset, two things can go wrong between your bank and the network: units are created for money that never came, or money comes and the units are created twice. This repository covers both sides:

| Part | What it does |
| --- | --- |
| [`issuance-gate`](soroban/issuance-gate) | A Soroban contract that becomes the asset's admin. One person records a deposit, a different person mints it, and each deposit reference works once. |
| `issuance-check` | Reads the mints and burns from the network, pairs them with your bank statement and lists what does not match. |
| `asset-scope` | Compares three balance snapshots: on-chain, booked liabilities and reserves. |
| `ledgerlite` | A local double-entry ledger that imports a Stellar account's payments. |

It works with [toolnook/backend](https://github.com/toolnook/backend), a gateway that caches Horizon, and [toolnook/frontend](https://github.com/toolnook/frontend), the dashboard.

> **Status:** early. The contract is tested but has not been audited or used with real money. Try it on testnet.

## Check your mints

You need Python 3.9 or newer. There are no other dependencies.

```bash
git clone https://github.com/toolnook/contracts.git
cd contracts
python -m pip install -e .

issuance-check check \
  --asset-code NGNT --asset-issuer G... --network testnet \
  --bank examples/bank.csv
```

The bank statement is a CSV, one line per transfer:

```csv
reference,direction,amount,booked_on
DEP-1,in,1000,2026-12-01
PAY-1,out,400,2026-12-02
```

A mint is paired with an incoming line, and a burn with an outgoing one. For ordinary payments the reference is the transaction memo. For mints made through the contract it is the hashed deposit reference (add `--contract C...`).

| Finding | Meaning |
| --- | --- |
| `mint_without_deposit` | Units were created and no incoming line explains them. |
| `duplicate_mint` | One deposit was minted by more than one transaction. |
| `deposit_not_minted` | Money arrived and the customer never got their units. |
| `burn_without_payout` | Units were returned and no payout is on the statement. |
| `duplicate_burn` | One payout is claimed by more than one burn. |
| `payout_without_burn` | Money was paid out and the units still circulate. |
| `amount_mismatch` | Both sides exist and the amounts differ. |

The exit code is 0 when everything matches, 1 when something needs review and 2 when the check could not run, so it fits in a scheduled job. Each report carries a SHA-256 of its own content.

A clean report means the statement you supplied and the network agree. It is not an audit, and it does not prove reserves.

## Mint through the contract

[`soroban/README.md`](soroban/README.md) has the function list, the roles, what the contract can and cannot stop, and how to deploy it. To see a full cycle on testnet with throwaway keys:

```bash
cd soroban
./scripts/testnet.sh   # needs stellar-cli
```

## Keep books for a Stellar account

```bash
ledgerlite init
ledgerlite account add "Stellar Wallet" asset
ledgerlite account add "Revenue" revenue
ledgerlite account add "Expenses" expense
ledgerlite stellar sync --account G... --network testnet
ledgerlite balance
```

Money that arrived is booked as revenue and money that left as an expense; change the account names with `--revenue-account` and `--expense-account`, and review the entries before you rely on them. Running the sync again only adds what is new. Keep one wallet account per asset: pass `--asset USDC:G...` with its own `--wallet-account`.

## Compare balance snapshots

`asset-scope` compares three CSV snapshots of one asset. Every amount must already be in the asset's units:

```csv
asset_code,asset_issuer,amount_in_issued_asset_units,as_of,source_ref
USD,G...,125.50,2026-11-01,statement-row-001
```

```bash
asset-scope --asset-code USD --asset-issuer G... \
  --onchain onchain.csv --ledger liabilities.csv --reserves reserves.csv \
  --output reconciliation.json
```

## Run the API

```bash
asset-scope-api   # http://127.0.0.1:8091
```

| Route | Body |
| --- | --- |
| `POST /api/assetscope/issuance` | `asset_code`, `asset_issuer`, `network`, `bank_csv`, optional `contract_id` and `salt` |
| `POST /api/assetscope/compare` | `asset_code`, `asset_issuer`, `onchain_csv`, `ledger_csv`, `reserves_csv`, optional `tolerance` |
| `GET /api/assetscope/health` | |

There is no sign-in, so keep it on localhost. [Backend](https://github.com/toolnook/backend#run-assetscope) explains how to run all three repositories together.

| Variable | Use |
| --- | --- |
| `TOOLNOOK_HORIZON_PUBLIC_URL`, `TOOLNOOK_HORIZON_TESTNET_URL` | Read Horizon through another address, such as the gateway |
| `TOOLNOOK_RPC_TESTNET_URL` | Another testnet RPC server |
| `TOOLNOOK_RPC_PUBLIC_URL` | Needed to read contract events on the public network |

## Related projects

- [Plimsoll](https://github.com/plimsoll-protocol/plimsoll-contracts) publishes how much of an asset is backed, for others to check. Toolnook works earlier, inside the issuer, on each single mint.
- [Nostro](https://github.com/nostro-labs/nostro) reconciles expected payments for products that receive money on Stellar.

## Contribute

See [CONTRIBUTING.md](CONTRIBUTING.md). Run `pytest` for the Python code and `cargo test` in `soroban/` for the contract.

[MIT License](LICENSE)
