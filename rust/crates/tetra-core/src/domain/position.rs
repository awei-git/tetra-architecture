use super::asset::{Asset, AssetClass};

#[derive(Clone, Debug, PartialEq)]
pub struct Position {
    pub asset: Asset,
    pub quantity: f64,
    pub market_value: f64,
    pub cost_basis: Option<f64>,
}

impl Position {
    #[must_use]
    pub fn concentration_ratio(&self, total_market_value: f64) -> f64 {
        if total_market_value <= 0.0 {
            return 0.0;
        }
        self.market_value / total_market_value
    }

    #[must_use]
    pub fn is_cash_like(&self) -> bool {
        self.asset.asset_class == AssetClass::Cash
    }
}
