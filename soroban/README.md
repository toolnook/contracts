# issuance-gate

A Soroban contract that stands between an issuer and its asset. It becomes the admin of the Stellar Asset Contract (SAC) and mints only against a recorded deposit.

```
bank deposit -> recorder: record_deposit(reference, to, amount)
                minter:   mint(reference)                         -> SAC mint -> holder
holder       -> redeem(amount, payout_ref) -> SAC burn
bank payout  -> recorder: settle_redemption(id, evidence)
```

## Rules it enforces

- **One reference, one mint.** A reference that was minted or cancelled can never be recorded again.
- **Two people.** The recorder and the minter must be different addresses. The minter cannot choose the amount or the receiver.
- **A limit per window.** At most `window_limit` units are minted in each `window_secs`.
- **Deposits expire.** An old, forgotten approval cannot be minted later.
- **Holders can always redeem.** Pausing stops recording and minting, never redeeming.
- **No lock-in.** The admin can hand the asset back with `release_token`.

## What it cannot do

- **It does not see the bank.** A dishonest recorder can record a deposit that never came. `issuance-check` finds that by comparing with the statement.
- **It does not stop the issuing account.** That account can still create units with an ordinary payment. Lock it by setting its master key weight to 0 after `set_admin`. `issuance-check` reads the issuer's own payments too, so a mint around the gate shows up.
- **Windows have fixed edges.** Up to twice the limit can be minted across the moment one window ends and the next begins.
- **References can be guessed.** Bank references are short. Hash them with a private salt: `issuance-check hash DEP-1 --salt ...`.
- **The admin is trusted.** It can change the roles and the limit. Use a multisig account.

It has not been audited.

## Functions

| Function | Who signs | |
| --- | --- | --- |
| `record_deposit(reference, to, amount, evidence, expires_at)` | recorder | `reference` and `evidence` are 32-byte hashes |
| `cancel_deposit(reference)` | recorder | Works while paused |
| `mint(reference)` | minter | Returns the amount |
| `redeem(from, amount, payout_ref)` | holder | Burns the units and returns the redemption id |
| `settle_redemption(id, evidence)` | recorder | Marks it as paid |
| `set_roles`, `set_window`, `set_paused`, `propose_admin`, `release_token` | admin | |
| `accept_admin` | proposed admin | |
| `config`, `deposit`, `redemption`, `totals`, `window_remaining` | nobody | Read only |

Amounts are in stroops: 1 unit is 10,000,000. Error numbers are listed in [`types.rs`](issuance-gate/src/types.rs).

## Events

`deposit_recorded`, `deposit_cancelled`, `minted`, `redeemed` and `redemption_settled`. The first topic is the name and the second is the deposit reference or the redemption id.

[`testdata/events.json`](issuance-gate/testdata/events.json) holds each one in the JSON form Soroban RPC returns. A Rust test writes it and the Python matcher's tests read it, so a change to an event breaks the build on both sides. After an intended change, run `UPDATE_GOLDEN=1 cargo test`.

## Build, test, deploy

```bash
rustup target add wasm32v1-none
cargo test
stellar contract build
./scripts/testnet.sh     # one full cycle on testnet, with throwaway keys
```

The **Testnet run** workflow does the same from the Actions tab.
