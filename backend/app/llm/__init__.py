from __future__ import annotations

from .async_summaries import (
    AsyncSummaryQueue,
    mulligan_summary_request,
    post_game_summary_request,
)
from .analysis import (
    ContextAssembler,
    analyze_with_dag,
    review_after_game_over,
    review_game_over,
    schedule_game_over_review,
)
from app.core.contracts import CandidateLine, CardCoverage, RerankDecision, RouteDecision, RouteTier
from .gating import SolverAnchor, gate_and_rerank, gated_analysis
from .llama_manager import LlamaServerConfig, LlamaServerManager
from .prompt import gate3_json_schema, render_gate3_prompt
from .ranking import (
    RiskAnchors,
    RiskEvaluator,
    anchors_from_risk_evaluation,
    default_risk_evaluator,
)
from .learned_router import (
    CascadeRouteDecision,
    CascadeRouterConfig,
    LearnedCascadeFit,
    LearnedCascadeRouter,
    PairedRouterTelemetry,
    QualityUpgradeRatePoint,
    StaticCascadeFallback,
    quality_upgrade_rate_curve,
)
from .router import (
    AsyncDAG,
    DAGNode,
    DeterministicSSEStub,
    LLMEndpoint,
    LLMRequest,
    LLMRouter,
    RoutingTier,
    ThreeTierRouter,
    TierRouter,
    WatchdogLimits,
    WatchdogResult,
    WatchdogTrip,
)

__all__ = [
    "AsyncDAG",
    "AsyncSummaryQueue",
    "CascadeRouteDecision",
    "CascadeRouterConfig",
    "CandidateLine",
    "CardCoverage",
    "ContextAssembler",
    "DAGNode",
    "DeterministicSSEStub",
    "LLMEndpoint",
    "LLMRequest",
    "LLMRouter",
    "LearnedCascadeFit",
    "LearnedCascadeRouter",
    "PairedRouterTelemetry",
    "QualityUpgradeRatePoint",
    "RoutingTier",
    "ThreeTierRouter",
    "TierRouter",
    "WatchdogLimits",
    "WatchdogResult",
    "WatchdogTrip",
    "LlamaServerConfig",
    "LlamaServerManager",
    "RerankDecision",
    "RiskAnchors",
    "RiskEvaluator",
    "RouteDecision",
    "RouteTier",
    "SolverAnchor",
    "StaticCascadeFallback",
    "analyze_with_dag",
    "anchors_from_risk_evaluation",
    "default_risk_evaluator",
    "render_gate3_prompt",
    "gate3_json_schema",
    "gate_and_rerank",
    "gated_analysis",
    "mulligan_summary_request",
    "post_game_summary_request",
    "quality_upgrade_rate_curve",
    "review_after_game_over",
    "review_game_over",
    "schedule_game_over_review",
]
