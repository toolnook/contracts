//! Issuance gate: one bank deposit, one mint.
//!
//! An issuer makes this contract the admin of its Stellar Asset Contract (SAC).
//! After that, minting through the SAC takes two different signers acting on the
//! same deposit reference: a *recorder* registers the deposit, and a *minter*
//! mints it. A reference can be used once, ever.
//!
//! The issuing account itself can still create units with an ordinary payment.
//! To close that door, set its master key weight to 0 once the gate is in place.
//!
//! The contract does not know whether money really reached the bank. It makes
//! every mint name the deposit it claims to be backed by, so the claim can be
//! checked against the bank statement.
#![no_std]

mod storage;
#[cfg(test)]
mod test;
mod types;

use soroban_sdk::{contract, contractimpl, panic_with_error, token, Address, BytesN, Env};

pub use types::{
    Config, Deposit, DepositCancelled, DepositRecorded, DepositStatus, Error, Minted, Redeemed,
    Redemption, RedemptionSettled, Totals,
};

#[contract]
pub struct IssuanceGate;

#[contractimpl]
impl IssuanceGate {
    /// `window_limit` caps how many units can be minted in each `window_secs`.
    pub fn __constructor(
        env: Env,
        admin: Address,
        token: Address,
        recorder: Address,
        minter: Address,
        window_secs: u64,
        window_limit: i128,
    ) {
        check_roles(&env, &recorder, &minter);
        check_window(&env, window_secs, window_limit);
        storage::set_config(
            &env,
            &Config {
                admin,
                pending_admin: None,
                token,
                recorder,
                minter,
                window_secs,
                window_limit,
                paused: false,
            },
        );
    }

    // ---- issuing -------------------------------------------------------

    /// Registers a deposit. `reference` is a hash of the bank's own reference
    /// and `evidence` a hash of the statement line, so neither is published.
    pub fn record_deposit(
        env: Env,
        reference: BytesN<32>,
        to: Address,
        amount: i128,
        evidence: BytesN<32>,
        expires_at: u64,
    ) {
        let config = active_config(&env);
        config.recorder.require_auth();
        check_amount(&env, amount);
        let now = env.ledger().timestamp();
        if expires_at <= now {
            panic_with_error!(&env, Error::InvalidExpiry);
        }
        // Minted and cancelled references stay taken.
        if storage::has_deposit(&env, &reference) {
            panic_with_error!(&env, Error::ReferenceUsed);
        }
        storage::set_deposit(
            &env,
            &reference,
            &Deposit {
                to: to.clone(),
                amount,
                evidence: evidence.clone(),
                expires_at,
                recorded_at: now,
                closed_at: 0,
                status: DepositStatus::Pending,
            },
        );
        DepositRecorded {
            reference,
            to,
            amount,
            evidence,
            expires_at,
        }
        .publish(&env);
    }

    /// Withdraws a deposit that has not been minted. Works while paused.
    pub fn cancel_deposit(env: Env, reference: BytesN<32>) {
        storage::config(&env).recorder.require_auth();
        let mut deposit = pending_deposit(&env, &reference);
        deposit.status = DepositStatus::Cancelled;
        deposit.closed_at = env.ledger().timestamp();
        storage::set_deposit(&env, &reference, &deposit);
        DepositCancelled { reference }.publish(&env);
    }

    /// Mints exactly what was recorded, to exactly the recorded account.
    pub fn mint(env: Env, reference: BytesN<32>) -> i128 {
        let config = active_config(&env);
        config.minter.require_auth();
        let mut deposit = pending_deposit(&env, &reference);
        let now = env.ledger().timestamp();
        if now >= deposit.expires_at {
            panic_with_error!(&env, Error::DepositExpired);
        }

        let window = now / config.window_secs;
        let used = storage::window_used(&env, window)
            .checked_add(deposit.amount)
            .unwrap_or_else(|| panic_with_error!(&env, Error::Overflow));
        if used > config.window_limit {
            panic_with_error!(&env, Error::WindowLimitReached);
        }

        // Every state change happens before the token call.
        storage::set_window_used(&env, window, used);
        deposit.status = DepositStatus::Minted;
        deposit.closed_at = now;
        storage::set_deposit(&env, &reference, &deposit);
        let mut totals = storage::totals(&env);
        totals.minted = totals
            .minted
            .checked_add(deposit.amount)
            .unwrap_or_else(|| panic_with_error!(&env, Error::Overflow));
        storage::set_totals(&env, &totals);

        token::StellarAssetClient::new(&env, &config.token).mint(&deposit.to, &deposit.amount);
        Minted {
            reference,
            to: deposit.to,
            amount: deposit.amount,
        }
        .publish(&env);
        deposit.amount
    }

    // ---- redeeming -----------------------------------------------------

    /// Burns the holder's units and opens a redemption the issuer must pay.
    /// Never blocked by a pause: a holder can always ask for their money.
    pub fn redeem(env: Env, from: Address, amount: i128, payout_ref: BytesN<32>) -> u64 {
        from.require_auth();
        check_amount(&env, amount);
        let config = storage::config(&env);

        let mut totals = storage::totals(&env);
        let id = totals.redemptions;
        totals.redemptions += 1;
        totals.redeemed = totals
            .redeemed
            .checked_add(amount)
            .unwrap_or_else(|| panic_with_error!(&env, Error::Overflow));
        totals.unsettled = totals
            .unsettled
            .checked_add(amount)
            .unwrap_or_else(|| panic_with_error!(&env, Error::Overflow));
        storage::set_totals(&env, &totals);
        storage::set_redemption(
            &env,
            id,
            &Redemption {
                from: from.clone(),
                amount,
                payout_ref: payout_ref.clone(),
                requested_at: env.ledger().timestamp(),
                settled_at: 0,
                evidence: None,
            },
        );

        token::TokenClient::new(&env, &config.token).burn(&from, &amount);
        Redeemed {
            id,
            from,
            amount,
            payout_ref,
        }
        .publish(&env);
        id
    }

    /// Marks a redemption as paid, with a hash of the outgoing bank line.
    pub fn settle_redemption(env: Env, id: u64, evidence: BytesN<32>) {
        storage::config(&env).recorder.require_auth();
        let mut redemption = storage::redemption(&env, id)
            .unwrap_or_else(|| panic_with_error!(&env, Error::RedemptionNotFound));
        if redemption.evidence.is_some() {
            panic_with_error!(&env, Error::AlreadySettled);
        }
        redemption.evidence = Some(evidence.clone());
        redemption.settled_at = env.ledger().timestamp();
        storage::set_redemption(&env, id, &redemption);
        let mut totals = storage::totals(&env);
        totals.unsettled -= redemption.amount;
        storage::set_totals(&env, &totals);
        RedemptionSettled { id, evidence }.publish(&env);
    }

    // ---- administration ------------------------------------------------

    pub fn set_roles(env: Env, recorder: Address, minter: Address) {
        let mut config = admin_config(&env);
        check_roles(&env, &recorder, &minter);
        config.recorder = recorder;
        config.minter = minter;
        storage::set_config(&env, &config);
    }

    /// Changing `window_secs` starts a new window numbering, and so a new
    /// allowance. Only the admin can do it.
    pub fn set_window(env: Env, window_secs: u64, window_limit: i128) {
        let mut config = admin_config(&env);
        check_window(&env, window_secs, window_limit);
        config.window_secs = window_secs;
        config.window_limit = window_limit;
        storage::set_config(&env, &config);
    }

    /// Stops recording and minting. Redeeming keeps working.
    pub fn set_paused(env: Env, paused: bool) {
        let mut config = admin_config(&env);
        config.paused = paused;
        storage::set_config(&env, &config);
    }

    pub fn propose_admin(env: Env, new_admin: Address) {
        let mut config = admin_config(&env);
        config.pending_admin = Some(new_admin);
        storage::set_config(&env, &config);
    }

    pub fn accept_admin(env: Env) {
        let mut config = storage::config(&env);
        let pending = config
            .pending_admin
            .clone()
            .unwrap_or_else(|| panic_with_error!(&env, Error::NoPendingAdmin));
        pending.require_auth();
        config.admin = pending;
        config.pending_admin = None;
        storage::set_config(&env, &config);
    }

    /// Hands the asset's admin role to another address, so an issuer is never
    /// locked in to this contract. Minting through the gate stops working.
    pub fn release_token(env: Env, new_token_admin: Address) {
        let config = admin_config(&env);
        token::StellarAssetClient::new(&env, &config.token).set_admin(&new_token_admin);
    }

    // ---- reading -------------------------------------------------------

    pub fn config(env: Env) -> Config {
        storage::config(&env)
    }

    pub fn deposit(env: Env, reference: BytesN<32>) -> Option<Deposit> {
        storage::deposit(&env, &reference)
    }

    pub fn redemption(env: Env, id: u64) -> Option<Redemption> {
        storage::redemption(&env, id)
    }

    pub fn totals(env: Env) -> Totals {
        storage::totals(&env)
    }

    /// Units that can still be minted in the current window.
    pub fn window_remaining(env: Env) -> i128 {
        let config = storage::config(&env);
        let window = env.ledger().timestamp() / config.window_secs;
        (config.window_limit - storage::window_used(&env, window)).max(0)
    }
}

fn admin_config(env: &Env) -> Config {
    let config = storage::config(env);
    config.admin.require_auth();
    config
}

fn active_config(env: &Env) -> Config {
    let config = storage::config(env);
    if config.paused {
        panic_with_error!(env, Error::Paused);
    }
    config
}

fn pending_deposit(env: &Env, reference: &BytesN<32>) -> Deposit {
    let deposit = storage::deposit(env, reference)
        .unwrap_or_else(|| panic_with_error!(env, Error::DepositNotFound));
    if deposit.status != DepositStatus::Pending {
        panic_with_error!(env, Error::DepositClosed);
    }
    deposit
}

fn check_amount(env: &Env, amount: i128) {
    if amount <= 0 {
        panic_with_error!(env, Error::InvalidAmount);
    }
}

fn check_roles(env: &Env, recorder: &Address, minter: &Address) {
    if recorder == minter {
        panic_with_error!(env, Error::SameSigner);
    }
}

fn check_window(env: &Env, window_secs: u64, window_limit: i128) {
    if window_secs == 0 || window_limit <= 0 {
        panic_with_error!(env, Error::InvalidWindow);
    }
}
