use crate::domain::{
    AssetClass, PolicyBreach, PolicyKind, PolicyRule, Position, Recommendation,
    RecommendationMode,
};

pub struct PolicyEngine;

impl PolicyEngine {
    #[must_use]
    pub fn evaluate(
        positions: &[Position],
        recommendations: &[Recommendation],
        rules: &[PolicyRule],
    ) -> Vec<PolicyBreach> {
        let total_market_value: f64 = positions.iter().map(|position| position.market_value).sum();
        let cash_market_value: f64 = positions
            .iter()
            .filter(|position| position.asset.asset_class == AssetClass::Cash)
            .map(|position| position.market_value)
            .sum();
        let equity_market_value: f64 = positions
            .iter()
            .filter(|position| position.asset.asset_class == AssetClass::Equity)
            .map(|position| position.market_value)
            .sum();

        let mut breaches = Vec::new();

        for rule in rules {
            match rule.kind {
                PolicyKind::CashReserveFloor => {
                    let observed = if total_market_value > 0.0 {
                        cash_market_value / total_market_value
                    } else {
                        0.0
                    };
                    if observed < rule.threshold {
                        breaches.push(PolicyBreach {
                            kind: PolicyKind::CashReserveFloor,
                            severity: rule.severity.clone(),
                            subject: "portfolio".to_string(),
                            observed,
                            threshold: rule.threshold,
                            message: "cash reserve is below the configured floor".to_string(),
                        });
                    }
                }
                PolicyKind::SingleNameLimit => {
                    for position in positions {
                        if position.is_cash_like() {
                            continue;
                        }
                        let observed = position.concentration_ratio(total_market_value);
                        if observed > rule.threshold {
                            breaches.push(PolicyBreach {
                                kind: PolicyKind::SingleNameLimit,
                                severity: rule.severity.clone(),
                                subject: position.asset.symbol.clone(),
                                observed,
                                threshold: rule.threshold,
                                message: "single-name concentration exceeds policy".to_string(),
                            });
                        }
                    }
                }
                PolicyKind::EquityCap => {
                    let observed = if total_market_value > 0.0 {
                        equity_market_value / total_market_value
                    } else {
                        0.0
                    };
                    if observed > rule.threshold {
                        breaches.push(PolicyBreach {
                            kind: PolicyKind::EquityCap,
                            severity: rule.severity.clone(),
                            subject: "portfolio".to_string(),
                            observed,
                            threshold: rule.threshold,
                            message: "equity exposure exceeds policy".to_string(),
                        });
                    }
                }
                PolicyKind::TrackOnlyTradeAttempt => {
                    for recommendation in recommendations {
                        let position_is_track_only = positions.iter().any(|position| {
                            position.asset.symbol == recommendation.symbol && position.asset.track_only
                        });
                        if recommendation.mode == RecommendationMode::ManualExecution
                            && (recommendation.track_only || position_is_track_only)
                        {
                            breaches.push(PolicyBreach {
                                kind: PolicyKind::TrackOnlyTradeAttempt,
                                severity: rule.severity.clone(),
                                subject: recommendation.symbol.clone(),
                                observed: 1.0,
                                threshold: rule.threshold,
                                message: "track-only assets cannot be traded".to_string(),
                            });
                        }
                    }
                }
            }
        }

        breaches
    }
}
