use crate::domain::{
    AssetClass, LiquidityAction, LiquidityActionPlan, Position, RebalanceAction, RebalancePlan,
    Sleeve,
};

pub struct ActionPlanner;

/// Target weight per sleeve. The values are the operator's policy, so they are passed in and
/// never compiled into the crate.
pub type SleeveTargets = [(Sleeve, f64)];

impl ActionPlanner {
    /// Sleeve-level rebalance against `targets`: a sleeve moves only when its weight is more than
    /// `band` away from its target; tradable capital in a sleeve without a target is trimmed.
    #[must_use]
    pub fn build_rebalance_plan(positions: &[Position], targets: &SleeveTargets, band: f64) -> RebalancePlan {
        let investable_market_value: f64 = positions
            .iter()
            .filter(|position| position.asset.tradable && !position.asset.track_only)
            .map(|position| position.market_value)
            .sum();
        if investable_market_value <= 0.0 {
            return RebalancePlan {
                status: "missing".to_string(),
                message: "No portfolio capital is available for sleeve rebalancing.".to_string(),
                actions: Vec::new(),
            };
        }

        let mut actions = Vec::new();
        for (sleeve, target_weight) in targets.iter().cloned() {
            let current_market_value: f64 = positions
                .iter()
                .filter(|position| position.asset.sleeve == sleeve)
                .filter(|position| position.asset.tradable && !position.asset.track_only)
                .map(|position| position.market_value)
                .sum();
            let current_weight = current_market_value / investable_market_value;
            let weight_delta = target_weight - current_weight;
            if weight_delta.abs() < band {
                continue;
            }
            let market_value_delta = investable_market_value * weight_delta;
            actions.push(RebalanceAction {
                sleeve,
                current_weight,
                target_weight,
                weight_delta,
                market_value_delta,
                action: if market_value_delta >= 0.0 {
                    "add".to_string()
                } else {
                    "trim".to_string()
                },
            });
        }
        let unmanaged_market_value: f64 = positions
            .iter()
            .filter(|position| position.asset.tradable && !position.asset.track_only)
            .filter(|position| {
                !targets
                    .iter()
                    .any(|(sleeve, _)| *sleeve == position.asset.sleeve)
            })
            .map(|position| position.market_value)
            .sum();
        if unmanaged_market_value > 0.0 {
            let unmanaged_weight = unmanaged_market_value / investable_market_value;
            actions.push(RebalanceAction {
                sleeve: Sleeve::Other,
                current_weight: unmanaged_weight,
                target_weight: 0.0,
                weight_delta: -unmanaged_weight,
                market_value_delta: -unmanaged_market_value,
                action: "trim".to_string(),
            });
        }

        RebalancePlan {
            status: if actions.is_empty() {
                "balanced".to_string()
            } else {
                "action_needed".to_string()
            },
            message: if actions.is_empty() {
                "No sleeve-level rebalance exceeded the configured band.".to_string()
            } else {
                "Sleeve allocations are outside the configured target bands.".to_string()
            },
            actions,
        }
    }

    /// Liquidity runway and single-name concentration actions. `concentration_band` is the largest
    /// weight one tradable non-cash position may have before a reduction is recommended.
    #[must_use]
    pub fn build_liquidity_action_plan(
        positions: &[Position],
        annual_spend_target: Option<f64>,
        reserve_target_months: u32,
        concentration_band: f64,
    ) -> LiquidityActionPlan {
        let total_market_value: f64 = positions.iter().map(|position| position.market_value).sum();
        let cash_balance: f64 = positions
            .iter()
            .filter(|position| position.asset.asset_class == AssetClass::Cash)
            .map(|position| position.market_value)
            .sum();
        let top_position = positions
            .iter()
            .filter(|position| position.asset.asset_class != AssetClass::Cash)
            .filter(|position| position.asset.tradable && !position.asset.track_only)
            .max_by(|left, right| {
                left.market_value
                    .partial_cmp(&right.market_value)
                    .unwrap_or(std::cmp::Ordering::Equal)
            });

        let mut actions = Vec::new();
        let reserve_gap = annual_spend_target.map(|spend_target| {
            let reserve_target_value = spend_target * (f64::from(reserve_target_months) / 12.0);
            (reserve_target_value - cash_balance).max(0.0)
        });

        if let Some(spend_target) = annual_spend_target {
            let reserve_target_value = spend_target * (f64::from(reserve_target_months) / 12.0);
            if cash_balance < reserve_target_value {
                actions.push(LiquidityAction {
                    action_key: "top_up_liquidity".to_string(),
                    status: "required".to_string(),
                    priority: 1,
                    title: "Top up liquidity reserve".to_string(),
                    message: format!(
                        "Cash reserve is below the configured {}-month runway target.",
                        reserve_target_months
                    ),
                    amount: Some(reserve_target_value - cash_balance),
                    subject_symbol: None,
                });
            }
        } else {
            actions.push(LiquidityAction {
                action_key: "configure_cashflow_policy".to_string(),
                status: "config".to_string(),
                priority: 1,
                title: "Configure the annual spend target".to_string(),
                message: "Set annual spend and reserve targets before enabling liquidity actions."
                    .to_string(),
                amount: None,
                subject_symbol: None,
            });
        }

        if total_market_value > 0.0 {
            if let Some(position) = top_position {
                let top_weight = position.market_value / total_market_value;
                if top_weight > concentration_band {
                    actions.push(LiquidityAction {
                        action_key: "reduce_concentration".to_string(),
                        status: "recommended".to_string(),
                        priority: 2,
                        title: "Reduce single-name concentration".to_string(),
                        message: format!(
                            "{} exceeds the {:.0}% concentration band.",
                            position.asset.symbol,
                            concentration_band * 100.0
                        ),
                        amount: Some(total_market_value * (top_weight - concentration_band)),
                        subject_symbol: Some(position.asset.symbol.clone()),
                    });
                }
            }
        }

        LiquidityActionPlan {
            status: if actions.is_empty() {
                "healthy".to_string()
            } else {
                "action_needed".to_string()
            },
            reserve_gap,
            actions,
        }
    }
}
