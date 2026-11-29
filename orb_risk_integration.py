"""Vrotex Bot V1 - ORB risk gate and broker-based volume sizing.

This module is deliberately a gate only: it does not create signals, alter
ORB rules, submit orders, or depend on SMC/ProTrend/CounterTrend evidence.
The caller must provide a complete, current RiskSnapshot and verified broker
instrument economics/volume constraints. Missing inputs fail closed.
"""
from __future__ import annotations

from dataclasses import asdict
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

from risk_manager import risk_manager as shared_risk_manager, RiskManager
from orb_position_sizer import (
    ORBPositionSizingError, calculate_orb_position_size,
)


class ORBRiskIntegrationError(ValueError):
    """Raised when required ORB risk or broker inputs are invalid."""


class ORBSharedRiskGate:
    VERSION = "3.1"
    APPROVED_SYMBOLS = frozenset({"EURUSD", "GBPUSD", "BTCUSD"})

    def __init__(self, risk_manager: Optional[RiskManager] = None):
        self.risk_manager = risk_manager or shared_risk_manager

    @staticmethod
    def _decimal(value: Any, name: str, *, allow_zero: bool = False) -> Decimal:
        try:
            result = Decimal(str(value))
        except (InvalidOperation, TypeError, ValueError):
            raise ORBRiskIntegrationError(f"{name} is missing or invalid.")
        if not result.is_finite() or (result < 0 if allow_zero else result <= 0):
            qualifier = "non-negative" if allow_zero else "greater than zero"
            raise ORBRiskIntegrationError(f"{name} must be finite and {qualifier}.")
        return result

    @staticmethod
    def _positive_decimal(value: Any, name: str) -> Decimal:
        try:
            result = Decimal(str(value))
        except (InvalidOperation, TypeError, ValueError):
            raise ORBRiskIntegrationError(f"{name} is missing or invalid.")
        if not result.is_finite() or result <= 0:
            raise ORBRiskIntegrationError(
                f"{name} must be finite and greater than zero."
            )
        return result

    def evaluate_authorized_candidate(
        self,
        authorization: dict,
        *,
        equity: Any,
        account_currency: str,
        instrument_conditions: dict,
        quote_to_account_rate: Any = None,
        spread: Any = None,
        maximum_spread: Any = None,
        spread_valid: Optional[bool] = None,
    ) -> dict:
        """Approve risk and size an ORB candidate. Fails closed on any gap."""
        if not isinstance(authorization, dict):
            return self._reject("", "INVALID_AUTHORIZATION_PAYLOAD")

        symbol = str(authorization.get("symbol", "")).strip().upper()
        if (str(authorization.get("strategy", "")).strip().upper() != "ORB"
                or authorization.get("strategy_authorized") is not True):
            return self._reject(symbol, "ORB_CENTRAL_STRATEGY_AUTHORIZATION_REQUIRED")
        if symbol not in self.APPROVED_SYMBOLS:
            return self._reject(symbol, "INSTRUMENT_NOT_APPROVED_FOR_V1")

        # Shared risk approval: daily, consecutive-loss and lock limits,
        # per-instrument duplicate guard, stop/target validity, spread,
        # reward-to-risk. Risk is always the manager's configured value.
        risk_authorization = dict(authorization)
        risk_authorization["risk_percent"] = self.risk_manager.max_risk_percent
        risk_result = self.risk_manager.check_orb_trade(
            risk_authorization,
            spread=spread,
            maximum_spread=maximum_spread,
            spread_valid=spread_valid,
        )
        if risk_result.get("status") != "RISK_APPROVED":
            return self._reject(
                symbol,
                "RISK_MANAGER_REJECTED",
                risk_result=risk_result,
            )

        # Normalize direction with the risk manager's alias table, so
        # LONG/SHORT/BULL/BEAR map to BUY/SELL before sizing.
        direction = RiskManager._direction(authorization.get("direction"))
        if direction is None:
            return self._reject(symbol, "INVALID_ORB_DIRECTION", risk_result=risk_result)

        # Broker-verified volume sizing at the manager's configured risk.
        try:
            equity_value = self._positive_decimal(equity, "equity")
            sized = calculate_orb_position_size(
                symbol=symbol,
                direction=direction,
                entry_price=authorization.get("entry_price"),
                stop_loss=authorization.get("stop_loss"),
                equity=equity_value,
                account_currency=account_currency,
                instrument_conditions=instrument_conditions,
                quote_to_account_rate=quote_to_account_rate,
                risk_percent=Decimal(str(self.risk_manager.max_risk_percent)),
            )
        except (ORBRiskIntegrationError, ORBPositionSizingError) as exc:
            return self._reject(
                symbol,
                f"POSITION_SIZING_REJECTED: {exc}",
                risk_result=risk_result,
            )

        actual_risk = sized.volume_lots * sized.loss_per_lot_at_stop
        return {
            "success": True,
            "strategy": "ORB",
            "symbol": symbol,
            "direction": direction,
            "risk_approved": True,
            # Final execution authorization is assigned only by the caller.
            "execution_authorized": False,
            "position_size_required": False,
            "entry_price": float(sized.entry_price),
            "stop_loss": float(sized.stop_loss),
            "volume_lots": float(sized.volume_lots),
            "risk_percent": float(self.risk_manager.max_risk_percent),
            "risk_amount": float(actual_risk),
            "actual_risk_percent": float(actual_risk / sized.equity * Decimal("100")),
            "loss_per_lot_at_stop": float(sized.loss_per_lot_at_stop),
            "stop_distance": float(sized.stop_distance),
            "position_sizing": {
                "account_currency": sized.account_currency,
                "quote_currency": sized.quote_currency,
                "quote_to_account_rate": str(sized.quote_to_account_rate),
                "contract_size": str(sized.contract_size),
                "raw_volume_lots": str(sized.raw_volume_lots),
                "volume_min": str(sized.volume_min),
                "volume_max": str(sized.volume_max),
                "volume_step": str(sized.volume_step),
            },
            "risk_result": risk_result,
            "reason": "ORB_SHARED_RISK_AND_BROKER_VOLUME_CHECKS_PASSED",
        }

    def _check_orb_shared_limits(self, snapshot: RiskSnapshot, symbol: str) -> tuple[bool, str]:
        """Apply shared daily limits without imposing SMC's A+ requirement on ORB."""
        self.risk_manager._validate_snapshot(snapshot)
        if snapshot.daily_loss_percent >= self.risk_manager.max_daily_loss_percent:
            return False, "BLOCKED: maximum daily loss limit reached."
        if snapshot.consecutive_losses_today >= self.risk_manager.max_daily_losses:
            return False, "BLOCKED: two consecutive losses reached; learning-only until next trading day."
        if snapshot.trades_taken_today >= self.risk_manager.max_trades_per_day:
            return False, "BLOCKED: maximum daily trade count reached."
        if (self.risk_manager.max_open_trades is not None
                and snapshot.open_trade_count >= self.risk_manager.max_open_trades):
            return False, "BLOCKED: configured simultaneous open-trade limit reached."
        reserved = {item.strip().upper() for
