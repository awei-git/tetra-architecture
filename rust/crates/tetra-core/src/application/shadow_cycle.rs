use crate::application::policy_engine::PolicyEngine;
use crate::domain::{PolicyRule, Position, Recommendation, Severity, ShadowRunSummary};

pub struct ShadowCycleInput {
    pub as_of: String,
    pub positions: Vec<Position>,
    pub recommendations: Vec<Recommendation>,
    pub policy_rules: Vec<PolicyRule>,
}

pub struct ShadowCycleService;

impl ShadowCycleService {
    #[must_use]
    pub fn run(input: ShadowCycleInput) -> ShadowRunSummary {
        let total_market_value: f64 = input
            .positions
            .iter()
            .map(|position| position.market_value)
            .sum();
        let cash_market_value: f64 = input
            .positions
            .iter()
            .filter(|position| position.is_cash_like())
            .map(|position| position.market_value)
            .sum();
        let pending_reviews = input
            .recommendations
            .iter()
            .filter(|recommendation| recommendation.needs_review())
            .count();
        let all_breaches =
            PolicyEngine::evaluate(&input.positions, &input.recommendations, &input.policy_rules);

        let (hard_breaches, warnings): (Vec<_>, Vec<_>) = all_breaches
            .into_iter()
            .partition(|breach| breach.severity == Severity::HardLimit);

        ShadowRunSummary {
            as_of: input.as_of,
            total_market_value,
            cash_reserve_ratio: if total_market_value > 0.0 {
                cash_market_value / total_market_value
            } else {
                0.0
            },
            pending_reviews,
            hard_breaches,
            warnings,
        }
    }
}
