use tetra_core::application::shadow_cycle::{ShadowCycleInput, ShadowCycleService};
use tetra_core::domain::{
    Asset, AssetClass, PolicyKind, PolicyRule, Position, Recommendation, RecommendationMode,
    RecommendationStatus, Severity, Sleeve,
};

fn sample_asset(symbol: &str, asset_class: AssetClass, track_only: bool) -> Asset {
    Asset {
        symbol: symbol.to_string(),
        name: symbol.to_string(),
        asset_class,
        sleeve: Sleeve::CoreEquity,
        track_only,
        tradable: !track_only,
    }
}

#[test]
fn shadow_cycle_surfaces_concentration_and_track_only_breaches() {
    let positions = vec![
        Position {
            asset: Asset::cash("USD", "US Dollars"),
            quantity: 1.0,
            market_value: 10.0,
            cost_basis: None,
        },
        Position {
            asset: sample_asset("XYZ", AssetClass::Equity, false),
            quantity: 10.0,
            market_value: 60.0,
            cost_basis: Some(30.0),
        },
        Position {
            asset: sample_asset("EXT1", AssetClass::Equity, true),
            quantity: 10.0,
            market_value: 30.0,
            cost_basis: Some(25.0),
        },
    ];

    let recommendations = vec![Recommendation {
        id: "rec-1".to_string(),
        symbol: "EXT1".to_string(),
        thesis: "test".to_string(),
        mode: RecommendationMode::ManualExecution,
        status: RecommendationStatus::PendingReview,
        conviction: 70,
        track_only: true,
    }];

    let rules = vec![
        PolicyRule {
            kind: PolicyKind::CashReserveFloor,
            threshold: 0.15,
            severity: Severity::Warning,
            description: "cash floor".to_string(),
        },
        PolicyRule {
            kind: PolicyKind::SingleNameLimit,
            threshold: 0.35,
            severity: Severity::HardLimit,
            description: "single-name limit".to_string(),
        },
        PolicyRule {
            kind: PolicyKind::TrackOnlyTradeAttempt,
            threshold: 0.0,
            severity: Severity::HardLimit,
            description: "track-only restriction".to_string(),
        },
    ];

    let summary = ShadowCycleService::run(ShadowCycleInput {
        as_of: "2026-04-09".to_string(),
        positions,
        recommendations,
        policy_rules: rules,
    });

    assert_eq!(summary.pending_reviews, 1);
    assert_eq!(summary.warnings.len(), 1);
    assert_eq!(summary.hard_breaches.len(), 2);
    assert!(summary.total_market_value > 0.0);
}

#[test]
fn shadow_cycle_uses_rule_metadata_and_ignores_cash_for_single_name_limit() {
    let positions = vec![Position {
        asset: Asset::cash("USD", "US Dollars"),
        quantity: 1.0,
        market_value: 100.0,
        cost_basis: None,
    }];

    let recommendations = vec![Recommendation {
        id: "rec-2".to_string(),
        symbol: "EXT2".to_string(),
        thesis: "blocked track-only trade".to_string(),
        mode: RecommendationMode::ManualExecution,
        status: RecommendationStatus::Proposed,
        conviction: 55,
        track_only: true,
    }];

    let rules = vec![
        PolicyRule {
            kind: PolicyKind::SingleNameLimit,
            threshold: 0.10,
            severity: Severity::HardLimit,
            description: "single-name limit".to_string(),
        },
        PolicyRule {
            kind: PolicyKind::TrackOnlyTradeAttempt,
            threshold: 1.0,
            severity: Severity::Warning,
            description: "track-only warning".to_string(),
        },
    ];

    let summary = ShadowCycleService::run(ShadowCycleInput {
        as_of: "2026-04-09".to_string(),
        positions,
        recommendations,
        policy_rules: rules,
    });

    assert_eq!(summary.hard_breaches.len(), 0);
    assert_eq!(summary.warnings.len(), 1);
    assert_eq!(summary.warnings[0].threshold, 1.0);
    assert_eq!(summary.warnings[0].severity, Severity::Warning);
}
