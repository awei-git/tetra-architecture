#[derive(Clone, Debug, PartialEq, Eq)]
pub enum AssetClass {
    Cash,
    Equity,
    FixedIncome,
    RealAssets,
    Alternatives,
    PrivateMarkets,
    DigitalAssets,
    Other,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Sleeve {
    Liquidity,
    Ballast,
    CoreEquity,
    InflationHedge,
    Opportunistic,
    Concentrated,
    ExternalTrackOnly,
    Other,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Asset {
    pub symbol: String,
    pub name: String,
    pub asset_class: AssetClass,
    pub sleeve: Sleeve,
    pub track_only: bool,
    pub tradable: bool,
}

impl Asset {
    #[must_use]
    pub fn cash(symbol: &str, name: &str) -> Self {
        Self {
            symbol: symbol.to_string(),
            name: name.to_string(),
            asset_class: AssetClass::Cash,
            sleeve: Sleeve::Liquidity,
            track_only: false,
            tradable: true,
        }
    }
}
