# SPDX-License-Identifier: MIT
"""clawrtc miner package — RustChain Proof of Antiquity mining client."""

from .config import (
    ConfigError,
    get_config_path,
    get_default_config,
    load_config,
    save_config,
    validate_config,
)
from .pow_miners import (
    PROFIT_SWITCHING_MINERS,
    ProfitSwitchingTracker,
    detect_profit_switching_miners,
    detect_running_miners,
    generate_pow_proof,
    generate_profit_switching_proof,
    normalize_algo_coin,
)

__all__ = [
    "PROFIT_SWITCHING_MINERS",
    "ConfigError",
    "ProfitSwitchingTracker",
    "detect_profit_switching_miners",
    "detect_running_miners",
    "generate_pow_proof",
    "generate_profit_switching_proof",
    "get_config_path",
    "get_default_config",
    "load_config",
    "normalize_algo_coin",
    "save_config",
    "validate_config",
]
