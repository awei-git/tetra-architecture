#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Severity {
    Warning,
    HardLimit,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum PolicyKind {
    CashReserveFloor,
    SingleNameLimit,
    EquityCap,
    TrackOnlyTradeAttempt,
}

#[derive(Clone, Debug, PartialEq)]
pub struct PolicyRule {
    pub kind: PolicyKind,
    pub threshold: f64,
    pub severity: Severity,
    pub description: String,
}

#[derive(Clone, Debug, PartialEq)]
pub struct PolicyBreach {
    pub kind: PolicyKind,
    pub severity: Severity,
    pub subject: String,
    pub observed: f64,
    pub threshold: f64,
    pub message: String,
}
