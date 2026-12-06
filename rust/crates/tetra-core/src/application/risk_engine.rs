use crate::domain::{AssetClass, PortfolioRiskSummary, Position, ScenarioResult};

pub struct RiskEngine;

struct ScenarioDefinition {
    key: &'static str,
    name: &'static str,
    equity_shock: f64,
    fixed_income_shock: f64,
    real_assets_shock: f64,
    alternatives_shock: f64,
    private_markets_shock: f64,
    digital_assets_shock: f64,
    other_shock: f64,
}

impl RiskEngine {
    #[must_use]
    pub fn evaluate(positions: &[Position]) -> PortfolioRiskSummary {
        let total_market_value: f64 = positions.iter().map(|position| position.market_value).sum();
        let cash_market_value: f64 = positions
            .iter()
            .filter(|position| position.is_cash_like())
            .map(|position| position.market_value)
            .sum();
        let equity_market_value: f64 = positions
            .iter()
            .filter(|position| position.asset.asset_class == AssetClass::Equity)
            .map(|position| position.market_value)
            .sum();
        let top_single_name_weight = positions
            .iter()
            .filter(|position| !position.is_cash_like())
            .map(|position| position.concentration_ratio(total_market_value))
            .fold(0.0, f64::max);
        let concentration_score = if total_market_value > 0.0 {
            positions
                .iter()
                .filter(|position| !position.is_cash_like())
                .map(|position| {
                    let weight = position.concentration_ratio(total_market_value);
                    weight * weight
                })
                .sum()
        } else {
            0.0
        };
        let scenarios: Vec<ScenarioResult> = Self::scenario_definitions()
            .iter()
            .map(|scenario| Self::apply_scenario(positions, total_market_value, scenario))
            .collect();
        let worst_scenario = scenarios.iter().min_by(|left, right| {
            left.return_pct
                .partial_cmp(&right.return_pct)
                .unwrap_or(std::cmp::Ordering::Equal)
        });
        PortfolioRiskSummary {
            total_market_value,
            cash_reserve_ratio: if total_market_value > 0.0 {
                cash_market_value / total_market_value
            } else {
                0.0
            },
            equity_weight: if total_market_value > 0.0 {
                equity_market_value / total_market_value
            } else {
                0.0
            },
            top_single_name_weight,
            concentration_score,
            stressed_drawdown_pct: worst_scenario.map_or(0.0, |item| item.return_pct),
            worst_scenario_key: worst_scenario.map(|item| item.scenario_key.clone()),
            scenarios,
        }
    }

    fn apply_scenario(
        positions: &[Position],
        total_market_value: f64,
        scenario: &ScenarioDefinition,
    ) -> ScenarioResult {
        let mut shocked_total_market_value = 0.0;
        let mut worst_position_symbol: Option<String> = None;
        let mut worst_position_pnl = 0.0;

        for position in positions {
            let shocked_value = position.market_value * (1.0 + Self::shock_for(position, scenario));
            let pnl = shocked_value - position.market_value;
            if pnl < worst_position_pnl {
                worst_position_pnl = pnl;
                worst_position_symbol = Some(position.asset.symbol.clone());
            }
            shocked_total_market_value += shocked_value;
        }

        let pnl = shocked_total_market_value - total_market_value;
        let cash_market_value: f64 = positions
            .iter()
            .filter(|position| position.is_cash_like())
            .map(|position| position.market_value)
            .sum();
        ScenarioResult {
            scenario_key: scenario.key.to_string(),
            scenario_name: scenario.name.to_string(),
            shocked_total_market_value,
            pnl,
            return_pct: if total_market_value > 0.0 {
                pnl / total_market_value
            } else {
                0.0
            },
            cash_reserve_ratio: if shocked_total_market_value > 0.0 {
                cash_market_value / shocked_total_market_value
            } else {
                0.0
            },
            worst_position_symbol,
        }
    }

    fn shock_for(position: &Position, scenario: &ScenarioDefinition) -> f64 {
        match position.asset.asset_class {
            AssetClass::Cash => 0.0,
            AssetClass::Equity => scenario.equity_shock,
            AssetClass::FixedIncome => scenario.fixed_income_shock,
            AssetClass::RealAssets => scenario.real_assets_shock,
            AssetClass::Alternatives => scenario.alternatives_shock,
            AssetClass::PrivateMarkets => scenario.private_markets_shock,
            AssetClass::DigitalAssets => scenario.digital_assets_shock,
            AssetClass::Other => scenario.other_shock,
        }
    }

    fn scenario_definitions() -> [ScenarioDefinition; 3] {
        [
            ScenarioDefinition {
                key: "growth_drawdown",
                name: "Growth Drawdown",
                equity_shock: -0.22,
                fixed_income_shock: -0.04,
                real_assets_shock: -0.10,
                alternatives_shock: -0.12,
                private_markets_shock: -0.16,
                digital_assets_shock: -0.35,
                other_shock: -0.08,
            },
            ScenarioDefinition {
                key: "inflation_repricing",
                name: "Inflation Repricing",
                equity_shock: -0.12,
                fixed_income_shock: -0.10,
                real_assets_shock: -0.03,
                alternatives_shock: -0.08,
                private_markets_shock: -0.09,
                digital_assets_shock: -0.18,
                other_shock: -0.06,
            },
            ScenarioDefinition {
                key: "liquidity_stress",
                name: "Liquidity Stress",
                equity_shock: -0.16,
                fixed_income_shock: -0.05,
                real_assets_shock: -0.11,
                alternatives_shock: -0.15,
                private_markets_shock: -0.20,
                digital_assets_shock: -0.28,
                other_shock: -0.08,
            },
        ]
    }
}
