extern crate std;

use soroban_sdk::{
    testutils::{Address as _, Events as _, Ledger as _, MockAuth, MockAuthInvoke},
    token::{StellarAssetClient, TokenClient},
    Address, BytesN, Env, IntoVal,
};

use crate::{DepositStatus, Error, IssuanceGate, IssuanceGateClient};

const DAY: u64 = 86_400;
const START: u64 = 1_800_000_000 / DAY * DAY;
const LIMIT: i128 = 10_000_000_000;

struct Setup {
    env: Env,
    gate: IssuanceGateClient<'static>,
    token: TokenClient<'static>,
    sac: StellarAssetClient<'static>,
    admin: Address,
    recorder: Address,
    minter: Address,
    holder: Address,
}

fn setup() -> Setup {
    let env = Env::default();
    env.mock_all_auths();
    env.ledger().set_timestamp(START);
    let issuer = Address::generate(&env);
    let admin = Address::generate(&env);
    let recorder = Address::generate(&env);
    let minter = Address::generate(&env);
    let holder = Address::generate(&env);
    let asset = env.register_stellar_asset_contract_v2(issuer).address();
    let id = env.register(
        IssuanceGate,
        (
            admin.clone(),
            asset.clone(),
            recorder.clone(),
            minter.clone(),
            DAY,
            LIMIT,
        ),
    );
    let sac = StellarAssetClient::new(&env, &asset);
    sac.set_admin(&id);
    Setup {
        gate: IssuanceGateClient::new(&env, &id),
        token: TokenClient::new(&env, &asset),
        sac,
        env,
        admin,
        recorder,
        minter,
        holder,
    }
}

impl Setup {
    fn hash(&self, n: u8) -> BytesN<32> {
        BytesN::from_array(&self.env, &[n; 32])
    }
    fn record(&self, n: u8, amount: i128) -> BytesN<32> {
        let reference = self.hash(n);
        let expires = self.env.ledger().timestamp() + 7 * DAY;
        self.gate
            .record_deposit(&reference, &self.holder, &amount, &self.hash(200), &expires);
        reference
    }
}

macro_rules! assert_err {
    ($call:expr, $err:expr) => {
        assert_eq!($call.err().unwrap().unwrap(), $err.into())
    };
}

#[test]
fn mints_a_recorded_deposit_once() {
    let s = setup();
    let reference = s.record(1, 500);
    assert_eq!(s.token.balance(&s.holder), 0);
    assert_eq!(s.gate.mint(&reference), 500);
    assert!(!s.env.events().all().events().is_empty());
    assert_eq!(s.token.balance(&s.holder), 500);
    assert_eq!(s.gate.totals().minted, 500);
    let deposit = s.gate.deposit(&reference).unwrap();
    assert_eq!(deposit.status, DepositStatus::Minted);
    assert_eq!(deposit.closed_at, START);

    assert_err!(s.gate.try_mint(&reference), Error::DepositClosed);
    assert_eq!(s.token.balance(&s.holder), 500);
}

#[test]
fn a_reference_can_never_be_recorded_twice() {
    let s = setup();
    let minted = s.record(1, 500);
    s.gate.mint(&minted);
    let cancelled = s.record(2, 500);
    s.gate.cancel_deposit(&cancelled);
    for reference in [&minted, &cancelled] {
        assert_err!(
            s.gate
                .try_record_deposit(reference, &s.holder, &1, &s.hash(9), &(START + DAY)),
            Error::ReferenceUsed
        );
    }
}

#[test]
fn unknown_cancelled_and_expired_deposits_do_not_mint() {
    let s = setup();
    assert_err!(s.gate.try_mint(&s.hash(1)), Error::DepositNotFound);
    let cancelled = s.record(2, 500);
    s.gate.cancel_deposit(&cancelled);
    assert_err!(s.gate.try_mint(&cancelled), Error::DepositClosed);
    let late = s.record(3, 500);
    s.env.ledger().set_timestamp(START + 7 * DAY);
    assert_err!(s.gate.try_mint(&late), Error::DepositExpired);
    assert_eq!(s.gate.totals().minted, 0);
}

#[test]
fn the_window_limit_holds_and_resets() {
    let s = setup();
    let first = s.record(1, LIMIT - 10);
    let second = s.record(2, 11);
    s.gate.mint(&first);
    assert_eq!(s.gate.window_remaining(), 10);
    assert_err!(s.gate.try_mint(&second), Error::WindowLimitReached);
    // The refused deposit is still pending and mints in the next window.
    s.env.ledger().set_timestamp(START + DAY);
    assert_eq!(s.gate.window_remaining(), LIMIT);
    s.gate.mint(&second);
    assert_eq!(s.token.balance(&s.holder), LIMIT + 1);
}

#[test]
fn recorder_and_minter_cannot_be_the_same() {
    let s = setup();
    assert_err!(
        s.gate.try_set_roles(&s.recorder, &s.recorder),
        Error::SameSigner
    );
}

/// Real authorization, with only the named signer's signature present.
#[test]
fn each_role_can_only_do_its_own_step() {
    let s = setup();
    let reference = s.record(1, 500);
    let mint_as = |who: &Address| {
        s.gate
            .mock_auths(&[MockAuth {
                address: who,
                invoke: &MockAuthInvoke {
                    contract: &s.gate.address,
                    fn_name: "mint",
                    args: (reference.clone(),).into_val(&s.env),
                    sub_invokes: &[],
                },
            }])
            .try_mint(&reference)
    };
    assert!(mint_as(&s.recorder).is_err());
    assert!(mint_as(&s.admin).is_err());
    assert!(mint_as(&s.minter).is_ok());

    let other = s.hash(2);
    let args = (
        other.clone(),
        s.holder.clone(),
        5_i128,
        s.hash(9),
        START + DAY,
    );
    let record_as = |who: &Address| {
        s.gate
            .mock_auths(&[MockAuth {
                address: who,
                invoke: &MockAuthInvoke {
                    contract: &s.gate.address,
                    fn_name: "record_deposit",
                    args: args.clone().into_val(&s.env),
                    sub_invokes: &[],
                },
            }])
            .try_record_deposit(&args.0, &args.1, &args.2, &args.3, &args.4)
    };
    assert!(record_as(&s.minter).is_err());
    assert!(record_as(&s.recorder).is_ok());
}

/// Once the gate is the asset's admin, nobody can mint around it.
#[test]
fn the_asset_cannot_be_minted_directly() {
    let s = setup();
    s.env.set_auths(&[]);
    assert!(s.sac.try_mint(&s.holder, &1).is_err());
}

#[test]
fn redeeming_burns_and_waits_for_payout() {
    let s = setup();
    s.gate.mint(&s.record(1, 500));
    let id = s.gate.redeem(&s.holder, &200, &s.hash(50));
    assert_eq!(s.token.balance(&s.holder), 300);
    let totals = s.gate.totals();
    assert_eq!((totals.redeemed, totals.unsettled), (200, 200));

    s.gate.settle_redemption(&id, &s.hash(51));
    assert_eq!(s.gate.totals().unsettled, 0);
    assert_eq!(s.gate.redemption(&id).unwrap().evidence, Some(s.hash(51)));
    assert_err!(
        s.gate.try_settle_redemption(&id, &s.hash(51)),
        Error::AlreadySettled
    );
    assert_err!(
        s.gate.try_settle_redemption(&99, &s.hash(51)),
        Error::RedemptionNotFound
    );
}

#[test]
fn redeeming_more_than_the_balance_changes_nothing() {
    let s = setup();
    s.gate.mint(&s.record(1, 500));
    assert!(s.gate.try_redeem(&s.holder, &501, &s.hash(50)).is_err());
    assert_eq!(s.gate.totals().redeemed, 0);
    assert_eq!(s.token.balance(&s.holder), 500);
}

#[test]
fn a_pause_stops_minting_but_not_redeeming() {
    let s = setup();
    s.gate.mint(&s.record(1, 500));
    let waiting = s.record(2, 500);
    s.gate.set_paused(&true);
    assert_err!(s.gate.try_mint(&waiting), Error::Paused);
    assert_err!(
        s.gate
            .try_record_deposit(&s.hash(3), &s.holder, &1, &s.hash(9), &(START + DAY)),
        Error::Paused
    );
    s.gate.redeem(&s.holder, &100, &s.hash(50));
    s.gate.set_paused(&false);
    s.gate.mint(&waiting);
}

#[test]
fn bad_input_is_refused() {
    let s = setup();
    for amount in [0, -1] {
        assert_err!(
            s.gate
                .try_record_deposit(&s.hash(1), &s.holder, &amount, &s.hash(9), &(START + 1)),
            Error::InvalidAmount
        );
        assert_err!(
            s.gate.try_redeem(&s.holder, &amount, &s.hash(9)),
            Error::InvalidAmount
        );
    }
    assert_err!(
        s.gate
            .try_record_deposit(&s.hash(1), &s.holder, &1, &s.hash(9), &START),
        Error::InvalidExpiry
    );
    assert_err!(s.gate.try_set_window(&0, &1), Error::InvalidWindow);
    assert_err!(s.gate.try_set_window(&DAY, &0), Error::InvalidWindow);
}

#[test]
fn admin_moves_in_two_steps() {
    let s = setup();
    let next = Address::generate(&s.env);
    assert_err!(s.gate.try_accept_admin(), Error::NoPendingAdmin);
    s.gate.propose_admin(&next);
    assert_eq!(s.gate.config().admin, s.admin);
    s.gate.accept_admin();
    assert_eq!(s.gate.config().admin, next);
    assert_eq!(s.gate.config().pending_admin, None);
}

#[test]
fn the_issuer_can_take_the_asset_back() {
    let s = setup();
    let reference = s.record(1, 500);
    let owner = Address::generate(&s.env);
    s.gate.release_token(&owner);
    assert_eq!(s.sac.admin(), owner);
    s.env.set_auths(&[]);
    assert!(s.gate.try_mint(&reference).is_err());
}

/// Writes the events of one full cycle in the JSON form Soroban RPC returns
/// (`xdrFormat: "json"`) and compares them with the committed file, which the
/// Python matcher's tests read. Run with UPDATE_GOLDEN=1 after changing events.
#[test]
fn events_match_the_golden_file() {
    let s = setup();
    let mut seen = std::vec::Vec::new();
    let mut keep = |s: &Setup| {
        for event in s
            .env
            .events()
            .all()
            .filter_by_contract(&s.gate.address)
            .events()
        {
            let soroban_sdk::xdr::ContractEventBody::V0(body) = &event.body;
            seen.push(serde_json::json!({
                "topicJson": body.topics,
                "valueJson": body.data,
            }));
        }
    };
    let reference = s.record(1, 500);
    keep(&s);
    s.gate.mint(&reference);
    keep(&s);
    let dropped = s.record(2, 70);
    keep(&s);
    s.gate.cancel_deposit(&dropped);
    keep(&s);
    let id = s.gate.redeem(&s.holder, &200, &s.hash(50));
    keep(&s);
    s.gate.settle_redemption(&id, &s.hash(51));
    keep(&s);

    let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("testdata/events.json");
    let now = serde_json::to_string_pretty(&seen).unwrap() + "\n";
    if std::env::var_os("UPDATE_GOLDEN").is_some() {
        std::fs::create_dir_all(path.parent().unwrap()).unwrap();
        std::fs::write(&path, &now).unwrap();
    }
    assert_eq!(std::fs::read_to_string(&path).unwrap(), now);
}
