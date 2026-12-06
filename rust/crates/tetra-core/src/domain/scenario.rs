#[derive(Clone, Debug, PartialEq)]
pub struct ScenarioResult {
    pub scenario_key: String,
    pub scenario_name: String,
    pub shocked_total_market_value: f64,
    pub pnl: f64,
    pub return_pct: f64,
    pub cash_reserve_ratio: f64,
    pub worst_position_symbol: Option<String>,
}

#[derive(Clone, Debug, PartialEq)]
pub struct PortfolioRiskSummary {
    pub total_market_value: f64,
    pub cash_reserve_ratio: f64,
    pub equity_weight: f64,
    pub top_single_name_weight: f64,
    pub concentration_score: f64,
    pub stressed_drawdown_pct: f64,
    pub worst_scenario_key: Option<String>,
    pub scenarios: Vec<ScenarioResult>,
}
