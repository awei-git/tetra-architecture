use crate::domain::Sleeve;

#[derive(Clone, Debug, PartialEq)]
pub struct RebalanceAction {
    pub sleeve: Sleeve,
    pub current_weight: f64,
    pub target_weight: f64,
    pub weight_delta: f64,
    pub market_value_delta: f64,
    pub action: String,
}

#[derive(Clone, Debug, PartialEq)]
pub struct RebalancePlan {
    pub status: String,
    pub message: String,
    pub actions: Vec<RebalanceAction>,
}

#[derive(Clone, Debug, PartialEq)]
pub struct LiquidityAction {
    pub action_key: String,
    pub status: String,
    pub priority: u8,
    pub title: String,
    pub message: String,
    pub amount: Option<f64>,
    pub subject_symbol: Option<String>,
}

#[derive(Clone, Debug, PartialEq)]
pub struct LiquidityActionPlan {
    pub status: String,
    pub reserve_gap: Option<f64>,
    pub actions: Vec<LiquidityAction>,
}
