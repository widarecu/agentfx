# Import all models here to make them available via the models package
from .evolution import (
    AgentType,
    DecisionLog,
    EvolutionRun,
    EvolutionRunStatus,
    Generation,
    GenomeOrigin,
    StrategyGenome,
    UserAction,
    HoldoutEvaluation,
    ValidationAttempt,
    ValidationFold,
)
from .instrument import Instrument
from .market_data import Candle, MarketDataUpdate
from .optimization import (
    JobStatus,
    OptimizationJob,
    OptimizationSignal,
    OptimizationTrade,
    OptimizationTrial,
    StrategyType,
)
from .run import (
    Order,
    PaperEquitySnapshot,
    Run,
    RunEnvironment,
    RunStatus,
    Trade,
)
from .strategy import Strategy
from .user import User, UserRole
from .user_credentials import (
    OandaEnvironment,
    UserOandaAccount,
    UserOandaAccountPoolStatus,
    UserOandaCredentials,
)
from .agent_decision import AgentDecision, AgentRole
from .agent_workspace_run import AgentWorkspaceRun, AgentWorkspaceRunStatus
from .evidence_call import EvidenceCall
from .linear_webhook_delivery import LinearWebhookDelivery
from .platform_log_event import PlatformLogEvent
from .pr_review_run import PRReviewRun
from .qa_case_file import QACaseFile
from .verified_gap import VerifiedEmptyGap

# Make models available at the package level
__all__ = [
    "User",
    "UserRole",
    "Run",
    "Trade",
    "Order",
    "PaperEquitySnapshot",
    "RunStatus",
    "RunEnvironment",
    "Strategy",
    "Candle",
    "MarketDataUpdate",
    "Instrument",
    # Optimization (v0.2.0)
    "OptimizationJob",
    "OptimizationTrial",
    "OptimizationSignal",
    "OptimizationTrade",
    "JobStatus",
    "StrategyType",
    "VerifiedEmptyGap",
    # Evolution (v0.3.0)
    "EvolutionRun",
    "EvolutionRunStatus",
    "Generation",
    "StrategyGenome",
    "GenomeOrigin",
    "HoldoutEvaluation",
    "ValidationAttempt",
    "ValidationFold",
    "DecisionLog",
    "AgentType",
    "UserAction",
    # User credentials (US-019 / v0.6.0; AFX-7 adds fleet-pool state)
    "UserOandaCredentials",
    "UserOandaAccount",
    "UserOandaAccountPoolStatus",
    "OandaEnvironment",
    # Agent Fleet (v0.8.0)
    "AgentDecision",
    "AgentRole",
    "EvidenceCall",
    "PlatformLogEvent",
    # PE Managed Agents workspace dispatches (v0.8.1 C.2 Phase 2)
    "AgentWorkspaceRun",
    "AgentWorkspaceRunStatus",
    "PRReviewRun",
    "QACaseFile",
    # Linear Agent webhook deliveries (AFX-66 Phase 1)
    "LinearWebhookDelivery",
]
