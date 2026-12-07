from .schemas import (
    ChatRequest,
    ChatResponse,
    TransferRequest,
    InterveneRequest,
    HumanMessageRequest,
    HumanMessageResponse,
    OrderStatusUpdateRequest,
    OrderRefundRequest,
    OrderRefundAuditRequest,
    KnowledgeSearchRequest,
    GenerateSuggestionRequest,
)
from .sql_models import (
    CustomerEntity,
    AgentEntity,
    OrderEntity,
    SessionEntity,
    TransferLogEntity,
)


def __getattr__(name: str):
    """惰性导出 AgentState，避免 models -> workflow -> services -> models 循环导入"""
    if name == "AgentState":
        from workflow.state import AgentState

        return AgentState
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "ChatRequest",
    "ChatResponse",
    "TransferRequest",
    "InterveneRequest",
    "HumanMessageRequest",
    "HumanMessageResponse",
    "OrderStatusUpdateRequest",
    "OrderRefundRequest",
    "OrderRefundAuditRequest",
    "KnowledgeSearchRequest",
    "GenerateSuggestionRequest",
    "AgentState",
    "CustomerEntity",
    "AgentEntity",
    "OrderEntity",
    "SessionEntity",
    "TransferLogEntity",
]
