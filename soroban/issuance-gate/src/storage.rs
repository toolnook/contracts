use soroban_sdk::{contracttype, BytesN, Env};

use crate::types::{Config, Deposit, Redemption, Totals};

const DAY_IN_LEDGERS: u32 = 17_280;
const TTL_TARGET: u32 = 120 * DAY_IN_LEDGERS;
const TTL_THRESHOLD: u32 = 90 * DAY_IN_LEDGERS;

#[contracttype]
enum DataKey {
    Config,
    Totals,
    Deposit(BytesN<32>),
    Redemption(u64),
    Window(u64),
}

pub fn config(env: &Env) -> Config {
    let instance = env.storage().instance();
    instance.extend_ttl(TTL_THRESHOLD, TTL_TARGET);
    // The constructor always writes it.
    instance.get(&DataKey::Config).unwrap()
}

pub fn set_config(env: &Env, config: &Config) {
    env.storage().instance().set(&DataKey::Config, config);
}

pub fn totals(env: &Env) -> Totals {
    env.storage()
        .instance()
        .get(&DataKey::Totals)
        .unwrap_or_default()
}

pub fn set_totals(env: &Env, totals: &Totals) {
    env.storage().instance().set(&DataKey::Totals, totals);
}

// Deposits live in persistent storage. When their TTL runs out they are
// archived, not deleted, so an old reference can never be recorded again.

pub fn has_deposit(env: &Env, reference: &BytesN<32>) -> bool {
    env.storage()
        .persistent()
        .has(&DataKey::Deposit(reference.clone()))
}

pub fn deposit(env: &Env, reference: &BytesN<32>) -> Option<Deposit> {
    env.storage()
        .persistent()
        .get(&DataKey::Deposit(reference.clone()))
}

pub fn set_deposit(env: &Env, reference: &BytesN<32>, deposit: &Deposit) {
    let key = DataKey::Deposit(reference.clone());
    env.storage().persistent().set(&key, deposit);
    env.storage()
        .persistent()
        .extend_ttl(&key, TTL_THRESHOLD, TTL_TARGET);
}

pub fn redemption(env: &Env, id: u64) -> Option<Redemption> {
    env.storage().persistent().get(&DataKey::Redemption(id))
}

pub fn set_redemption(env: &Env, id: u64, redemption: &Redemption) {
    let key = DataKey::Redemption(id);
    env.storage().persistent().set(&key, redemption);
    env.storage()
        .persistent()
        .extend_ttl(&key, TTL_THRESHOLD, TTL_TARGET);
}

pub fn window_used(env: &Env, window: u64) -> i128 {
    env.storage()
        .persistent()
        .get(&DataKey::Window(window))
        .unwrap_or(0)
}

pub fn set_window_used(env: &Env, window: u64, used: i128) {
    let key = DataKey::Window(window);
    env.storage().persistent().set(&key, &used);
    env.storage()
        .persistent()
        .extend_ttl(&key, TTL_THRESHOLD, TTL_TARGET);
}
