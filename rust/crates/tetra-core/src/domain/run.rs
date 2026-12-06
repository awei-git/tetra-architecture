use super::policy::PolicyBreach;

#[derive(Clone, Debug, PartialEq)]
pub struct ShadowRunSummary {
    pub as_of: String,
    pub total_market_value: f64,
    pub cash_reserve_ratio: f64,
    pub pending_reviews: usize,
    pub hard_breaches: Vec<PolicyBreach>,
    pub warnings: Vec<PolicyBreach>,
}
