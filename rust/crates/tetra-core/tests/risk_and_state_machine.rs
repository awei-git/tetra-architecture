use tetra_core::domain::{
    Asset, AssetClass, RunLifecycleError, RunStateMachine, RunStatus, Sleeve,
};
use tetra_core::{ActionPlanner, RiskEngine, domain::Position};

// Illustrative policy for the tests; real targets are configuration, never compiled in.
const TARGETS: [(Sleeve, f64); 5] = [
    (Sleeve::Liquidity, 0.20),
    (Sleeve::Ballast, 0.20),
    (Sleeve::CoreEquity, 0.40),
    (Sleeve::InflationHedge, 0.10),
    (Sleeve::Opportunistic, 0.10),
];
const BAND: f64 = 0.05;
const CONCENTRATION_BAND: f64 = 0.30;

fn sample_asset(symbol: &str, asset_class: AssetClass) -> Asset {
    Asset {
        symbol: symbol.to_string(),
        name: symbol.to_string(),
        asset_class,
        sleeve: Sleeve::CoreEquity,
        track_only: false,
        tradable: true,
    }
}

#[test]
fn run_state_machine_rejects_invalid_terminal_transitions() {
    let run = RunStateMachine::start(100);
    let failed = RunStateMachine::fail(
        &run,
        120,
        Some("RuntimeError".to_string()),
        "timeout".to_string(),
        Some(true),
        Some(3),
        Some(3),
        Some(120),
    )
    .expect("failed transition should succeed");

    assert_eq!(failed.status, RunStatus::Failed);
    assert!(failed.retry.retry_exhausted);

    let err = RunStateMachine::complete(&failed, 130, 100).expect_err("terminal run must reject complete");
    assert_eq!(err, RunLifecycleError::AlreadyTerminal);
}

#[test]
fn run_state_machine_validates_retry_attempt_bounds() {
    let run = RunStateMachine::start(100);
    let err = RunStateMachine::fail(
        &run,
        120,
        Some("RuntimeError".to_string()),
        "timeout".to_string(),
        Some(true),
        Some(4),
        Some(3),
        Some(120),
    )
    .expect_err("attempt > max should fail");

    assert_eq!(err, RunLifecycleError::InvalidRetryAttempt);
}

#[test]
fn risk_engine_surfaces_worst_scenario_and_concentration() {
    let positions = vec![
        Position {
            asset: Asset::cash("USD", "US Dollars"),
            quantity: 1.0,
            market_value: 25.0,
            cost_basis: None,
        },
        Position {
            asset: sample_asset("XYZ", AssetClass::Equity),
            quantity: 10.0,
            market_value: 60.0,
            cost_basis: Some(30.0),
        },
        Position {
            asset: sample_asset("BOND1", AssetClass::FixedIncome),
            quantity: 10.0,
            market_value: 15.0,
            cost_basis: Some(14.5),
        },
    ];

    let summary = RiskEngine::evaluate(&positions);

    assert!(summary.total_market_value > 0.0);
    assert!(summary.cash_reserve_ratio > 0.0);
    assert!(summary.top_single_name_weight > 0.0);
    assert!(summary.concentration_score > 0.0);
    assert_eq!(summary.scenarios.len(), 3);
    assert!(summary.worst_scenario_key.is_some());
    assert!(summary.stressed_drawdown_pct < 0.0);
}

#[test]
fn action_planner_surfaces_liquidity_and_concentration_actions() {
    let positions = vec![
        Position {
            asset: Asset::cash("USD", "US Dollars"),
            quantity: 1.0,
            market_value: 10.0,
            cost_basis: None,
        },
        Position {
            asset: sample_asset("XYZ", AssetClass::Equity),
            quantity: 10.0,
            market_value: 70.0,
            cost_basis: Some(35.0),
        },
        Position {
            asset: sample_asset("BOND1", AssetClass::FixedIncome),
            quantity: 10.0,
            market_value: 20.0,
            cost_basis: Some(19.5),
        },
    ];

    let liquidity_plan =
        ActionPlanner::build_liquidity_action_plan(&positions, Some(30.0), 12, CONCENTRATION_BAND);
    let rebalance_plan = ActionPlanner::build_rebalance_plan(&positions, &TARGETS, BAND);

    assert_eq!(liquidity_plan.status, "action_needed");
    assert_eq!(rebalance_plan.status, "action_needed");
    assert!(liquidity_plan
        .actions
        .iter()
        .any(|item| item.action_key == "top_up_liquidity"));
    assert!(liquidity_plan
        .actions
        .iter()
        .any(|item| item.action_key == "reduce_concentration"));
    assert!(rebalance_plan
        .actions
        .iter()
        .any(|item| item.sleeve == Sleeve::Liquidity));
}

#[test]
fn action_planner_trims_unmanaged_sleeves() {
    let positions = vec![Position {
        asset: Asset {
            symbol: "MISC".to_string(),
            name: "Misc".to_string(),
            asset_class: AssetClass::Other,
            sleeve: Sleeve::Other,
            track_only: false,
            tradable: true,
        },
        quantity: 1.0,
        market_value: 50.0,
        cost_basis: None,
    }];

    let rebalance_plan = ActionPlanner::build_rebalance_plan(&positions, &TARGETS, BAND);

    assert!(rebalance_plan
        .actions
        .iter()
        .any(|item| item.sleeve == Sleeve::Other && item.action == "trim"));
}

#[test]
fn action_planner_leaves_sleeves_inside_the_band_alone() {
    let in_sleeve = |symbol: &str, asset_class: AssetClass, sleeve: Sleeve, market_value: f64| Position {
        asset: Asset {
            symbol: symbol.to_string(),
            name: symbol.to_string(),
            asset_class,
            sleeve,
            track_only: false,
            tradable: true,
        },
        quantity: 1.0,
        market_value,
        cost_basis: None,
    };
    let positions = vec![
        in_sleeve("CASH1", AssetClass::Cash, Sleeve::Liquidity, 21.0),
        in_sleeve("BOND1", AssetClass::FixedIncome, Sleeve::Ballast, 19.0),
        in_sleeve("EQ1", AssetClass::Equity, Sleeve::CoreEquity, 42.0),
        in_sleeve("REAL1", AssetClass::RealAssets, Sleeve::InflationHedge, 9.0),
        in_sleeve("OPP1", AssetClass::Alternatives, Sleeve::Opportunistic, 9.0),
    ];

    let plan = ActionPlanner::build_rebalance_plan(&positions, &TARGETS, BAND);
    assert_eq!(plan.status, "balanced");
    assert!(plan.actions.is_empty());

    let tight = ActionPlanner::build_rebalance_plan(&positions, &TARGETS, 0.01);
    assert_eq!(tight.status, "action_needed");
    assert!(tight.actions.iter().any(|item| item.sleeve == Sleeve::CoreEquity && item.action == "trim"));
}
