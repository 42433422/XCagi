"""Conscious 阶段的小/大模型路由。宿主核验权限和计费，Rust 在已授权候选中选择。

模型偏好与阈值读取 config/model_routing.json，FHD_MODEL_SMALL / FHD_MODEL_LARGE
优先。FHD_MODEL_ROUTING_ENABLED=0 保留默认层级和首个预算允许的候选。
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Any, Literal, cast

from xcagi_core import model_budget_fits, model_tier, qualified_model, router_is_cjk, router_tokens

if TYPE_CHECKING:
    from app.infrastructure.xiaox.policy import ModelRoute, RuntimeSettings

from app.domain.task_lifecycle.task_complexity import validated_complexity_level
from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)

ModelTier = Literal["small", "large"]

_DEFAULT_CONFIG_PATH = "config/model_routing.json"
_DEFAULT_SMALL_MODEL = "deepseek-chat"
_DEFAULT_LARGE_MODEL = "deepseek-reasoner"
_DEFAULT_LARGE_INTENT_KEYWORDS = ("分析", "规划", "报表", "对比", "总结", "预测", "workflow", "multi_step")
_DEFAULT_LARGE_MESSAGE_LENGTH = 2000
_DEFAULT_LARGE_TOOL_COUNT = 3
_DEFAULT_LARGE_HISTORY_TURNS = 10

# Only is_simple_intent uses these labels. They never grant a model preference.
_SIMPLE_INTENT_HINTS = frozenset({
    "shipment_generate", "customers", "products", "product_query", "customers_query", "price_list",
    "label_print", "inventory_alert", "shipment", "greeting", "help", "goodbye",
})


@dataclass
class RoutingRequest:
    """画像优先，其次宿主复杂度，再按消息、工具和历史规则选择。

    宿主评估不授予模型或工具权限。cost_budget_units 为可选的新任务费用上限。
    """

    message: str
    intent: str | None = None
    tool_count: int = 0
    conversation_history_len: int = 0
    profile: str | None = None
    required_capabilities: tuple[str, ...] = ()
    task_complexity: dict[str, Any] | None = None
    cost_budget_units: int | None = None

    def __post_init__(self) -> None:
        if any(
            name not in ("tools", "vision", "schema", "context")
            for name in self.required_capabilities
        ):
            raise ValueError("Unknown model capability requirement")
        self.message = str(self.message or "")
        if self.intent is not None:
            self.intent = str(self.intent).strip() or None
        if self.profile is not None:
            self.profile = str(self.profile).strip().lower() or None
        self.tool_count = _coerce_int(self.tool_count, 0, minimum=None)
        self.conversation_history_len = _coerce_int(self.conversation_history_len, 0, minimum=None)


@dataclass
class RoutingDecision:
    """模型偏好及审计原因。只有已获授权且符合要求的候选模型可实际调用。"""

    model_tier: ModelTier
    model_name: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {"model_tier": self.model_tier, "model_name": self.model_name, "reason": self.reason}


@dataclass
class _RoutingConfig:
    """路由配置（从 JSON + 环境变量加载）。"""

    default_tier: ModelTier = "small"
    small_model: str = _DEFAULT_SMALL_MODEL
    large_model: str = _DEFAULT_LARGE_MODEL
    large_intent_keywords: tuple[str, ...] = _DEFAULT_LARGE_INTENT_KEYWORDS
    large_message_length: int = _DEFAULT_LARGE_MESSAGE_LENGTH
    large_tool_count: int = _DEFAULT_LARGE_TOOL_COUNT
    large_history_turns: int = _DEFAULT_LARGE_HISTORY_TURNS


def _coerce_bool(raw: str | None, default: bool = False) -> bool:
    if raw is None:
        return default
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def _coerce_int(value: Any, default: int, *, minimum: int | None = 0) -> int:
    try:
        v = int(value)
        return v if minimum is None else max(minimum, v)
    except (TypeError, ValueError, OverflowError):
        return default


class ModelRouter:
    """通过 get_model_router() 共享进程实例，或按配置文件独立构造。"""

    def __init__(self, config_path: str | None = None) -> None:
        self._config_path = config_path or _DEFAULT_CONFIG_PATH
        self._config = self._load_config()
        self._enabled = _coerce_bool(os.environ.get("FHD_MODEL_ROUTING_ENABLED"), True)
        self._observation_lock = Lock()
        self._selections = 0
        self._switches = 0
        self._last_selection = "not_used"

    def _load_config(self) -> _RoutingConfig:
        cfg = _RoutingConfig()

        try:
            data = self._read_json_config()
            if isinstance(data, dict):
                cfg.default_tier = self._validate_tier(data.get("default_tier"), cfg.default_tier)
                for key in ("small_model", "large_model"):
                    if isinstance(data.get(key), str) and data[key]:
                        setattr(cfg, key, data[key])
                rules = data.get("rules") or {}
                if isinstance(rules, dict):
                    cfg.large_intent_keywords = self._coerce_keywords(
                        rules.get("large_intent_keywords"), cfg.large_intent_keywords
                    )
                    for key in ("large_message_length", "large_tool_count", "large_history_turns"):
                        setattr(cfg, key, _coerce_int(rules.get(key), getattr(cfg, key), minimum=1))
        except RECOVERABLE_ERRORS as err:
            logger.debug("model_routing.json 加载失败，使用默认配置: %s", err)

        for tier in ("small", "large"):
            name = os.environ.get(f"FHD_MODEL_{tier.upper()}", "").strip()
            if name:
                setattr(cfg, f"{tier}_model", name)
        return cfg

    def _read_json_config(self) -> dict[str, Any] | None:
        path = Path(self._config_path)
        if not path.is_absolute():
            repo_root = self._resolve_repo_root()
            if repo_root is not None:
                path = repo_root / path
        if not path.exists():
            return None
        with path.open("r", encoding="utf-8") as f:
            try:
                return cast("dict[str, Any] | None", json.load(f))
            except RecursionError as err:
                raise ValueError("model routing JSON exceeds decoder nesting limit") from err

    @staticmethod
    def _resolve_repo_root() -> Path | None:
        # app/infrastructure/llm/model_router.py → 向上查找包含 app/ 与 config/ 的目录
        for parent in Path(__file__).resolve().parents:
            if (parent / "app" / "infrastructure" / "llm").is_dir() and (
                parent / "config"
            ).is_dir():
                return parent
        return None

    @staticmethod
    def _validate_tier(value: Any, default: ModelTier) -> ModelTier:
        v = str(value or "").strip().lower()
        return cast("ModelTier", v) if v in {"small", "large"} else default

    @staticmethod
    def _coerce_keywords(value: Any, default: tuple[str, ...]) -> tuple[str, ...]:
        if not isinstance(value, list):
            return default
        return tuple(word for x in value if (word := str(x).strip())) or default

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def config(self) -> _RoutingConfig:
        """暴露当前配置（仅供测试与诊断使用）。"""
        return self._config

    def status(self) -> dict[str, Any]:
        """诊断快照：当前是否启用、默认层级与模型名。"""
        config = self._config
        with self._observation_lock:
            return {
                "enabled": self.enabled,
                "mode": "qualified_account_routes" if self.enabled else "explicitly_disabled",
                "default_tier": config.default_tier,
                "small_model": config.small_model,
                "large_model": config.large_model,
                "config_path": self._config_path,
                "qualified_selections": self._selections,
                "primary_changes": self._switches,
                "last_selection": self._last_selection,
            }

    @staticmethod
    def fits_task_budget(request: RoutingRequest, route: ModelRoute) -> bool:
        """Use the existing ledger's conservative ceiling, not a guessed provider price."""
        if request.cost_budget_units is None:
            return True
        from app.domain.task_lifecycle.budget import parse_cost_units
        from app.infrastructure.billing.model_usage import estimate_llm_cost_units

        return model_budget_fits(
            parse_cost_units(request.cost_budget_units),
            estimate_llm_cost_units(total_tokens=route.context_window),
        )

    def select_qualified(
        self,
        request: RoutingRequest,
        candidates: list[RuntimeSettings],
        *,
        quality_scores: Mapping[str, float] | None = None,
    ) -> RuntimeSettings:
        """Apply capability and host qualification gates before ranking authorized routes."""
        if not candidates:
            raise ValueError("Qualified model candidates are required")
        primary = candidates[0]
        if request.required_capabilities:
            from app.infrastructure.xiaox.policy import RuntimePolicyError

            compatible = []
            for candidate in candidates:
                try:
                    candidate.require_capabilities(request.required_capabilities)
                except RuntimePolicyError:
                    continue
                compatible.append(candidate)
            if not compatible:
                raise RuntimePolicyError(
                    "No authorized route has qualified the required capabilities"
                )
            candidates = compatible
        qualified = [(candidate, candidate.require_qualified()) for candidate in candidates]
        return self._select(request, primary, qualified, quality_scores)

    def select_authorized(self, request, candidates, *, quality_scores=None):
        routes = [(candidate, candidate.route) for candidate in candidates if candidate.route is not None]
        if not routes:
            raise ValueError("No authorized routes")
        return self._select(request, candidates[0], routes, quality_scores)

    def _select(self, request, primary, qualified, quality_scores):
        original_count = len(qualified)
        if request.cost_budget_units is not None:
            qualified = [pair for pair in qualified if self.fits_task_budget(request, pair[1])]
            if not qualified:
                from app.infrastructure.xiaox.policy import RuntimePolicyError

                raise RuntimePolicyError(
                    "No authorized qualified route fits the task execution and review budget"
                )
        decision = self.route(request)
        index, reason = qualified_model(
            [route for _, route in qualified],
            decision.model_name,
            decision.model_tier if self.enabled else "",
            quality_scores,
        )
        selected = qualified[index][0]
        if len(qualified) != original_count:
            reason += "_within_task_budget"
        with self._observation_lock:
            self._selections += 1
            self._switches += int(selected is not primary)
            self._last_selection = reason
        return selected

    @staticmethod
    def is_simple_intent(intent: str | None) -> bool:
        """工具方法：判断 intent 是否落在简单 CRUD 白名单。"""
        return bool(intent) and str(intent).strip().lower() in _SIMPLE_INTENT_HINTS

    _is_cjk = staticmethod(router_is_cjk)

    def estimate_tokens(self, text: str) -> int:
        return router_tokens(str(text)) if text else 0

    def route(self, request: RoutingRequest) -> RoutingDecision:
        tier, reason = model_tier(
            request, self._config, self._enabled, validated_complexity_level, self._match_large_keyword
        )
        name = self._config.small_model if tier == "small" else self._config.large_model
        return RoutingDecision(tier, name, reason)

    def _match_large_keyword(self, intent: str | None, message: str) -> str | None:
        keywords = self._config.large_intent_keywords
        if intent:
            intent_l = intent.lower()
            for kw in keywords:
                if kw and kw.lower() in intent_l:
                    return kw
        msg = str(message or "")
        for kw in keywords:
            if kw and kw in msg:
                return kw
        return None


_router: ModelRouter | None = None


def get_model_router() -> ModelRouter:
    """获取全局 :class:`ModelRouter` 单例（进程内 lazy 初始化）。"""
    global _router
    if _router is None:
        _router = ModelRouter()
    return _router


def reset_model_router() -> None:
    """重置单例（测试用）。"""
    global _router
    _router = None


__all__ = [
    "ModelRouter",
    "RoutingDecision",
    "RoutingRequest",
    "get_model_router",
    "reset_model_router",
]
