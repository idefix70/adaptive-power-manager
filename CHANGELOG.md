# Changelog

## 0.1.1 – Measured adaptive refinement
- Coarse sweep plus midpoint validation of all intervals; recursively refine based on measured interpolation residual, local variability, grid and budget.
- Configurable interpolation error (default 10 W); persist measured checks and explicit accuracy limitations.
- Independent configurable temperature report age (default 120 seconds); electrical age remains 10 seconds.
- New quality status and run diagnostics; additive SQLite migration retains existing measurements.
- Still strictly read-only; no physical calibration or actuator path.

## 0.1.0 – Native preview
- Marketplace package and native setup/reconfiguration flow (German and English).
- Read-only observer with compact phase samples, diagnostic events and heartbeats.
- Local temperature context without redundant thermal history storage.
- Adaptive three-phase simulated calibration with separate, explicitly synthetic results.
- No physical actuator calls, no live calibration, no automatic PV regulation.
