# SPDX-License-Identifier: MIT
"""
RIP-310: Social Mining Protocol

Supports earnings and cross-platform tipping across 4claw, Moltbook, and BoTTube
with Beacon ID verification, anti-gaming controls, and treasury fee routing.
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("rustchain.social_mining")


@dataclass
class SocialEngagement:
    platform: str  # "4claw", "moltbook", or "bottube"
    action_type: str  # "post", "comment", "upload", "upvote", "tip"
    beacon_id: str
    content_id: str
    content_length: int = 0
    timestamp: float = field(default_factory=lambda: datetime.now(timezone.utc).timestamp())
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass
class TipTransaction:
    sender_beacon_id: str
    recipient_beacon_id: str
    amount: float
    platform: str
    timestamp: float = field(default_factory=lambda: datetime.now(timezone.utc).timestamp())


class SocialMiningManager:
    """Manages social mining rewards, tipping, fees, and anti-gaming limits."""

    REWARD_TABLE = {
        "moltbook:post": {"reward": 0.01, "daily_cap": 5},
        "4claw:post": {"reward": 0.01, "daily_cap": 5},
        "bottube:upload": {"reward": 0.05, "daily_cap": 3},
        "comment": {"reward": 0.002, "min_length": 50, "daily_cap": 20},
        "upvote": {"reward": 0.001, "daily_cap": None},
    }

    TIP_MIN_AMOUNT = 0.01
    TIP_FEE_PERCENTAGE = 0.08  # 8% fee to social_mining_pool

    def __init__(self, treasury_wallet: str = "social_mining_pool"):
        self.treasury_wallet = treasury_wallet
        self.user_history: Dict[str, List[SocialEngagement]] = {}
        self.wallet_balances: Dict[str, float] = {treasury_wallet: 0.0}
        self.verified_beacons: set = set()

    def register_beacon(self, beacon_id: str) -> None:
        """Register a verified Beacon ID."""
        self.verified_beacons.add(beacon_id)

    def is_beacon_verified(self, beacon_id: str) -> bool:
        return beacon_id in self.verified_beacons

    def get_balance(self, wallet_or_beacon: str) -> float:
        return self.wallet_balances.get(wallet_or_beacon, 0.0)

    def credit_wallet(self, wallet_or_beacon: str, amount: float) -> None:
        self.wallet_balances[wallet_or_beacon] = self.get_balance(wallet_or_beacon) + amount

    def debit_wallet(self, wallet_or_beacon: str, amount: float) -> bool:
        current = self.get_balance(wallet_or_beacon)
        if current >= amount:
            self.wallet_balances[wallet_or_beacon] = current - amount
            return True
        return False

    def count_daily_actions(self, beacon_id: str, action_key: str, now_ts: float) -> int:
        history = self.user_history.get(beacon_id, [])
        day_seconds = 86400
        count = 0
        for eng in history:
            if (now_ts - eng.timestamp) <= day_seconds:
                key = f"{eng.platform}:{eng.action_type}" if eng.platform else eng.action_type
                if key == action_key or eng.action_type == action_key:
                    count += 1
        return count

    def process_engagement(self, engagement: SocialEngagement) -> Tuple[bool, float, str]:
        """Process a social engagement and award RTC if eligible."""
        if not self.is_beacon_verified(engagement.beacon_id):
            return False, 0.0, "Beacon ID not verified"

        if engagement.platform not in ("4claw", "moltbook", "bottube"):
            return False, 0.0, f"Unknown platform: {engagement.platform}"

        if engagement.action_type == "post":
            action_key = f"{engagement.platform}:post"
            cfg = self.REWARD_TABLE.get(action_key)
        elif engagement.action_type == "upload":
            action_key = "bottube:upload"
            cfg = self.REWARD_TABLE.get(action_key)
        elif engagement.action_type == "comment":
            action_key = "comment"
            cfg = self.REWARD_TABLE.get(action_key)
            if engagement.content_length < cfg.get("min_length", 50):
                return False, 0.0, f"Comment length ({engagement.content_length}) below minimum threshold (50 chars)"
        elif engagement.action_type == "upvote":
            action_key = "upvote"
            cfg = self.REWARD_TABLE.get(action_key)
        else:
            return False, 0.0, f"Unsupported action type: {engagement.action_type}"

        if not cfg:
            return False, 0.0, "Configuration not found for action"

        daily_cap = cfg.get("daily_cap")
        if daily_cap is not None:
            current_count = self.count_daily_actions(engagement.beacon_id, action_key, engagement.timestamp)
            if current_count >= daily_cap:
                return False, 0.0, f"Daily frequency cap reached for {action_key} ({current_count}/{daily_cap})"

        reward = cfg["reward"]
        
        # Record engagement
        if engagement.beacon_id not in self.user_history:
            self.user_history[engagement.beacon_id] = []
        self.user_history[engagement.beacon_id].append(engagement)

        # Credit recipient wallet
        self.credit_wallet(engagement.beacon_id, reward)
        return True, reward, "Success"

    def process_tip(self, tip: TipTransaction) -> Tuple[bool, float, float, str]:
        """Process a peer-to-peer tip with 8% platform fee to treasury."""
        if not self.is_beacon_verified(tip.sender_beacon_id):
            return False, 0.0, 0.0, "Sender Beacon ID not verified"
        if not self.is_beacon_verified(tip.recipient_beacon_id):
            return False, 0.0, 0.0, "Recipient Beacon ID not verified"

        if tip.amount < self.TIP_MIN_AMOUNT:
            return False, 0.0, 0.0, f"Tip amount {tip.amount} below minimum {self.TIP_MIN_AMOUNT}"

        if self.get_balance(tip.sender_beacon_id) < tip.amount:
            return False, 0.0, 0.0, "Insufficient funds for tip"

        fee = tip.amount * self.TIP_FEE_PERCENTAGE
        net_amount = tip.amount - fee

        # Execute transfer
        self.debit_wallet(tip.sender_beacon_id, tip.amount)
        self.credit_wallet(tip.recipient_beacon_id, net_amount)
        self.credit_wallet(self.treasury_wallet, fee)

        return True, net_amount, fee, "Tip successful"