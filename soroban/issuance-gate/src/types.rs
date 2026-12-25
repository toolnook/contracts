use soroban_sdk::{contracterror, contractevent, contracttype, Address, BytesN};

#[contracterror]
#[derive(Copy, Clone, Debug, Eq, PartialEq, PartialOrd, Ord)]
#[repr(u32)]
pub enum Error {
    /// The recorder and the minter must be different addresses.
    SameSigner = 1,
    InvalidWindow = 2,
    InvalidAmount = 3,
    InvalidExpiry = 4,
    /// The reference was recorded before, even if later cancelled or minted.
    ReferenceUsed = 5,
    DepositNotFound = 6,
    /// The deposit was already minted or cancelled.
    DepositClosed = 7,
    DepositExpired = 8,
    WindowLimitReached = 9,
    Paused = 10,
    RedemptionNotFound = 11,
    AlreadySettled = 12,
    NoPendingAdmin = 13,
    Overflow = 14,
}

#[contracttype]
#[derive(Clone, Debug, Eq, PartialEq)]
pub struct Config {
    pub admin: Address,
    pub pending_admin: Option<Address>,
    /// The Stellar Asset Contract this gate administers.
    pub token: Address,
    pub recorder: Address,
    pub minter: Address,
    pub window_secs: u64,
    pub window_limit: i128,
    pub paused: bool,
}

#[contracttype]
#[derive(Copy, Clone, Debug, Eq, PartialEq)]
#[repr(u32)]
pub enum DepositStatus {
    Pending = 0,
    Minted = 1,
    Cancelled = 2,
}

#[contracttype]
#[derive(Clone, Debug, Eq, PartialEq)]
pub struct Deposit {
    pub to: Address,
    pub amount: i128,
    pub evidence: BytesN<32>,
    pub expires_at: u64,
    pub recorded_at: u64,
    /// When it was minted or cancelled; 0 while pending.
    pub closed_at: u64,
    pub status: DepositStatus,
}

#[contracttype]
#[derive(Clone, Debug, Eq, PartialEq)]
pub struct Redemption {
    pub from: Address,
    pub amount: i128,
    pub payout_ref: BytesN<32>,
    pub requested_at: u64,
    pub settled_at: u64,
    /// Hash of the outgoing bank line, once paid.
    pub evidence: Option<BytesN<32>>,
}

/// Units created and destroyed through this gate. Supply that existed before
/// the gate took over is not included.
#[contracttype]
#[derive(Clone, Debug, Default, Eq, PartialEq)]
pub struct Totals {
    pub minted: i128,
    pub redeemed: i128,
    /// Redeemed but not yet marked as paid.
    pub unsettled: i128,
    pub redemptions: u64,
}

#[contractevent(topics = ["deposit_recorded"])]
#[derive(Clone, Debug, Eq, PartialEq)]
pub struct DepositRecorded {
    #[topic]
    pub reference: BytesN<32>,
    pub to: Address,
    pub amount: i128,
    pub evidence: BytesN<32>,
    pub expires_at: u64,
}

#[contractevent(topics = ["deposit_cancelled"])]
#[derive(Clone, Debug, Eq, PartialEq)]
pub struct DepositCancelled {
    #[topic]
    pub reference: BytesN<32>,
}

#[contractevent(topics = ["minted"])]
#[derive(Clone, Debug, Eq, PartialEq)]
pub struct Minted {
    #[topic]
    pub reference: BytesN<32>,
    pub to: Address,
    pub amount: i128,
}

#[contractevent(topics = ["redeemed"])]
#[derive(Clone, Debug, Eq, PartialEq)]
pub struct Redeemed {
    #[topic]
    pub id: u64,
    pub from: Address,
    pub amount: i128,
    pub payout_ref: BytesN<32>,
}

#[contractevent(topics = ["redemption_settled"])]
#[derive(Clone, Debug, Eq, PartialEq)]
pub struct RedemptionSettled {
    #[topic]
    pub id: u64,
    pub evidence: BytesN<32>,
}
