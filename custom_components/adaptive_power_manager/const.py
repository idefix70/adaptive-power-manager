"""Integration constants. Device-specific entity IDs reside in the local config entry."""
DOMAIN = "adaptive_power_manager"
NAME = "Adaptive Power Manager"
VERSION = "0.1.0"
PHASES = (1, 2, 3)
REQUIRED_PHASE = ("slp", "ilp", "wp", "ap", "vp")
OPTIONAL_PHASE = ("rp", "lfp")
PHASE_KEYS = (*REQUIRED_PHASE, *OPTIONAL_PHASE)
TEMPERATURE_KEYS = ("bottom", "top")
THRESHOLDS = {"slp": 0.01, "ilp": 0.01, "wp": 1.0, "ap": 0.01}
POLL_SECONDS = 1
HEARTBEAT_SECONDS = 60
STABILITY_SECONDS = 60
ELECTRIC_MAX_AGE = 10
TEMPERATURE_MAX_AGE = 30
# First native preview cannot issue actuator calls. No UI/option can override this.
LIVE_CALIBRATION_SUPPORTED = False
DEFAULT_TEMP_LIMIT = 95.0
DEFAULT_TEMP_MARGIN = 2.0
