#!/usr/bin/env bash
# Deploys issuance-gate to testnet with new throwaway keys and runs one cycle:
# record, mint, refused second mint, redeem, settle.
#
#   ./scripts/testnet.sh
#
# Needs stellar-cli. Uses testnet only; the keys hold nothing of value.
set -euo pipefail
cd "$(dirname "$0")/.."

export STELLAR_NETWORK=testnet
run="gate-$(date +%s)"
hash() { printf '%s' "$1" | sha256sum | cut -d' ' -f1; }
address() { stellar keys address "$run-$1"; }

for role in issuer admin recorder minter holder; do
  stellar keys generate "$run-$role" --fund
done

asset="NGNT:$(address issuer)"
token=$(stellar contract asset deploy --asset "$asset" --source "$run-issuer")
stellar tx new change-trust --source "$run-holder" --line "$asset"

stellar contract build
gate=$(stellar contract deploy --source "$run-admin" \
  --wasm target/wasm32v1-none/release/issuance_gate.wasm -- \
  --admin "$(address admin)" --token "$token" \
  --recorder "$(address recorder)" --minter "$(address minter)" \
  --window_secs 86400 --window_limit 10000000000)

# Hand the asset to the gate, then lock the issuing account. Without the second
# step the issuer could still mint with an ordinary payment.
stellar contract invoke --id "$token" --source "$run-issuer" -- set_admin --new_admin "$gate"
stellar tx new set-options --source "$run-issuer" --master-weight 0

as() { local who=$1; shift; stellar contract invoke --id "$gate" --source "$run-$who" -- "$@"; }

deposit=$(hash "DEP-$run")
as recorder record_deposit --reference "$deposit" --to "$(address holder)" \
  --amount 1000000000 --evidence "$(hash "statement line")" \
  --expires_at "$(($(date +%s) + 86400))"
as minter mint --reference "$deposit"
if as minter mint --reference "$deposit"; then
  echo "The same deposit was minted twice" >&2
  exit 1
fi
id=$(as holder redeem --from "$(address holder)" --amount 400000000 --payout_ref "$(hash "PAY-$run")")
as recorder settle_redemption --id "${id//\"/}" --evidence "$(hash "payout line")"
as admin totals

echo
echo "Gate:   $gate"
echo "Asset:  $asset"
echo "Bank reference used: DEP-$run"
