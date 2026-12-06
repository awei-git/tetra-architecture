# rust: tetra-core

A standalone Rust crate with the domain core: assets and positions, a policy engine, a risk
engine with stress scenarios, a sleeve rebalance and liquidity action planner, a shadow-cycle
service and a run state machine. Policy targets (sleeve weights, bands) are passed in by the
caller. No dependencies.

## Tests

```bash
cd rust && cargo test
```

Edition 2024: needs Rust 1.85 or later.
