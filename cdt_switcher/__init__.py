"""CDT-switcher package public facade."""

from __future__ import annotations

import importlib

_EXPORTS: dict[str, tuple[str, str]] = {
    "AliyunAccountClient": (".aliyun", "AliyunAccountClient"),
    "ProcessLock": (".app", "ProcessLock"),
    "main": (".app", "main"),
    "make_webhook_handler": (".app", "make_webhook_handler"),
    "APP_TZ": (".clock", "APP_TZ"),
    "TG_CONTROL_TTL_SEC": (".clock", "TG_CONTROL_TTL_SEC"),
    "current_month": (".clock", "current_month"),
    "month_recovery_ready": (".clock", "month_recovery_ready"),
    "now_iso": (".clock", "now_iso"),
    "load_config": (".config", "load_config"),
    "setup_logging": (".config", "setup_logging"),
    "AccountCfg": (".models", "AccountCfg"),
    "ArrearsError": (".models", "ArrearsError"),
    "BillBudgetSnapshot": (".models", "BillBudgetSnapshot"),
    "BillSnapshot": (".models", "BillSnapshot"),
    "BillingCfg": (".models", "BillingCfg"),
    "CloudAPIError": (".models", "CloudAPIError"),
    "Config": (".models", "Config"),
    "DUTY_TAG_KEY": (".models", "DUTY_TAG_KEY"),
    "GS_BREAKER": (".models", "GS_BREAKER"),
    "GS_MULTI": (".models", "GS_MULTI"),
    "GS_STEADY": (".models", "GS_STEADY"),
    "GS_TRANSITION": (".models", "GS_TRANSITION"),
    "GS_UNKNOWN": (".models", "GS_UNKNOWN"),
    "GS_ZERO": (".models", "GS_ZERO"),
    "InstanceObs": (".models", "InstanceObs"),
    "LOGGER": (".models", "LOGGER"),
    "NoStockError": (".models", "NoStockError"),
    "OBS_NOT_FOUND": (".models", "OBS_NOT_FOUND"),
    "OBS_RUNNING": (".models", "OBS_RUNNING"),
    "OBS_STARTING": (".models", "OBS_STARTING"),
    "OBS_STOPPED_KM": (".models", "OBS_STOPPED_KM"),
    "OBS_STOPPED_SC": (".models", "OBS_STOPPED_SC"),
    "OBS_STOPPING": (".models", "OBS_STOPPING"),
    "OBS_UNKNOWN": (".models", "OBS_UNKNOWN"),
    "RealtimeTrafficCfg": (".models", "RealtimeTrafficCfg"),
    "RealtimeTrafficState": (".models", "RealtimeTrafficState"),
    "STEP_T1": (".models", "STEP_T1"),
    "STEP_T2": (".models", "STEP_T2"),
    "STEP_T3": (".models", "STEP_T3"),
    "STEP_T4": (".models", "STEP_T4"),
    "STEP_T5": (".models", "STEP_T5"),
    "SchedulingCfg": (".models", "SchedulingCfg"),
    "StatusPageCfg": (".models", "StatusPageCfg"),
    "SwitcherError": (".models", "SwitcherError"),
    "TGCfg": (".models", "TGCfg"),
    "TRANSITION_VERSION": (".models", "TRANSITION_VERSION"),
    "Thresholds": (".models", "Thresholds"),
    "Rotator": (".rotator", "Rotator"),
    "StateJson": (".storage", "StateJson"),
    "StateStore": (".storage", "StateStore"),
    "TGClient": (".telegram", "TGClient"),
}

__all__ = [
    "APP_TZ",
    "AccountCfg",
    "AliyunAccountClient",
    "ArrearsError",
    "BillBudgetSnapshot",
    "BillSnapshot",
    "BillingCfg",
    "CloudAPIError",
    "Config",
    "DUTY_TAG_KEY",
    "GS_BREAKER",
    "GS_MULTI",
    "GS_STEADY",
    "GS_TRANSITION",
    "GS_UNKNOWN",
    "GS_ZERO",
    "InstanceObs",
    "LOGGER",
    "NoStockError",
    "OBS_NOT_FOUND",
    "OBS_RUNNING",
    "OBS_STARTING",
    "OBS_STOPPED_KM",
    "OBS_STOPPED_SC",
    "OBS_STOPPING",
    "OBS_UNKNOWN",
    "ProcessLock",
    "RealtimeTrafficCfg",
    "RealtimeTrafficState",
    "Rotator",
    "STEP_T1",
    "STEP_T2",
    "STEP_T3",
    "STEP_T4",
    "STEP_T5",
    "SchedulingCfg",
    "StateJson",
    "StateStore",
    "StatusPageCfg",
    "SwitcherError",
    "TGCfg",
    "TGClient",
    "TG_CONTROL_TTL_SEC",
    "TRANSITION_VERSION",
    "Thresholds",
    "current_month",
    "load_config",
    "main",
    "make_webhook_handler",
    "month_recovery_ready",
    "now_iso",
    "setup_logging",
]


def __getattr__(name: str) -> object:
    target = _EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    value = getattr(importlib.import_module(module_name, __name__), attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
