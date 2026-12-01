"""
LangGraph 状态图执行节点与路由定义 (Workflow Nodes - 轻量化编排适配层)
具体业务规则与决策收口至 services/ 目录，节点仅负责状态流转、interrupt 断点控制与 trace 记账。
"""

import asyncio
from typing import Dict, Any, List, Optional, Tuple
import time
from langgraph.types import interrupt

from .state import AgentState, Hit, RefundDraft
from .tool_agent import run_bounded_tool_agent
from core.qdrant_store import qdrant_store
from core.llm import deepseek_client
from services.intent_service import intent_service
from services.order_service import order_service
from services.storage_service import storage_service
from config import settings
from core.logger import cprint, trace_node


def _resolve_out_refund_no(state: AgentState, oid: str) -> str:
    """提取断点中已保存的商户退款单号，若为全新申请则生成新退款单号"""
    state_refund = state.get("refund") or {}
    if state_refund.get("out_refund_no") and state.get("order_id") == oid:
        return state_refund["out_refund_no"]
    return f"ref_{oid}_{int(time.time() * 1000)}"


def _parse_resume_payload(resume_data: Any, fallback_out_refund_no: str) -> Tuple[Optional[str], str]:
    """从 Command(resume=...) 载荷中提取确认动作与商户退款单号"""
    if isinstance(resume_data, dict):
        action = resume_data.get("action") or resume_data.get("confirm_action")
        out_refund_no = resume_data.get("out_refund_no") or fallback_out_refund_no
        return action, out_refund_no
    if isinstance(resume_data, str) and resume_data in ("confirm", "cancel"):
        return resume_data, fallback_out_refund_no
    return None, fallback_out_refund_no


@trace_node("analyze_query", "三级漏斗意图识别、情绪分析与语境改写")
async def analyze_query_node(state: AgentState) -> Dict[str, Any]:
    """1. 三级漏斗 NLU（L0 护栏 -> L1 语义路由 -> L2 LLM 结构化改写）与单轮瞬态字段复位"""
    t0 = time.time()
    session_id = state.get("session_id")
    session_data = storage_service.get_session(session_id) if session_id else None
    raw_message = state.get("user_message", "")

    nlu_res = await intent_service.analyze_query(
        raw_message,
        confirm_action=state.get("confirm_action"),
        recent_messages=(session_data or {}).get("messages", []),
        memory_summary=(session_data or {}).get("summaryMemory", ""),
        user_profile=state.get("user_profile"),
    )
    duration = int((time.time() - t0) * 1000)
    rewrite_note = (
        f", 改写={nlu_res.rewritten_query}"
        if nlu_res.rewritten_query and nlu_res.rewritten_query != raw_message.strip()
        else ""
    )

    path_tag = " [慢路径:BoundedAgent]" if nlu_res.needs_tool_agent else ""

    # PostgreSQL Checkpointer 会持久化同 thread_id 的历史状态，每轮入口复位瞬态输出字段以防跨轮污染
    return {
        "intent": nlu_res.intent,
        "sentiment": nlu_res.sentiment,
        "rewritten_query": nlu_res.rewritten_query,
        "query_embedding": nlu_res.query_vector,
        "needs_tool_agent": nlu_res.needs_tool_agent,
        "order_id": None,
        "refund": None,
        "reply": None,
        "handoff": False,
        "escalation_reason": None,
        "hits": [],
        "trace": [
            "__RESET__",
            f"analyze_query: [{nlu_res.route_source}]{path_tag} 意图={nlu_res.intent} (置信度={nlu_res.confidence:.2f}), "
            f"情绪={nlu_res.sentiment}{rewrite_note} ({duration}ms)",
        ],
    }


@trace_node("order_query", "订单与物流中台检索")
def order_query_node(state: AgentState) -> Dict[str, Any]:
    """2. 订单与物流中台检索（优先消费上下文改写后的 query）"""
    t0 = time.time()
    effective_query = state.get("rewritten_query") or state.get("user_message", "")
    order = order_service.detect_and_query_order(
        effective_query,
        state.get("user_profile", {}),
    )
    order_id = order["orderId"] if order else None
    duration = int((time.time() - t0) * 1000)

    return {
        "order_id": order_id,
        "trace": [f"order_query: 命中订单 [{order_id or '无'}] ({duration}ms)"],
    }


@trace_node("order_refund", "订单退款门控与二次确认执行")
def order_refund_node(state: AgentState) -> Dict[str, Any]:
    """3. 订单退款门控 (LangGraph interrupt) 与二次确认执行"""
    t0 = time.time()
    order = order_service.get_owned_order(state.get("order_id"), state.get("user_profile"))
    if not order:
        duration = int((time.time() - t0) * 1000)
        return {
            "order_id": None,
            "refund": None,
            "reply": "未检测到您关联的有效订单信息，请提供正确的订单编号，我来为您核验办理。",
            "trace": [f"order_refund: 未命中有效归属订单，流程终止 ({duration}ms)"],
        }

    oid = order["orderId"]
    action = state.get("confirm_action")
    out_refund_no = _resolve_out_refund_no(state, oid)

    # 首次发起退款申请：触发 LangGraph interrupt 挂起，等待 Command(resume=...) 唤醒
    if not action and state.get("intent") == "退款申请与审批":
        gate_reply = order_service.build_refund_gate_reply(order)
        resume_data = interrupt({
            "order_id": oid,
            "out_refund_no": out_refund_no,
            "reply": gate_reply,
        })
        action, out_refund_no = _parse_resume_payload(resume_data, out_refund_no)

    if action not in ("confirm", "cancel"):
        duration = int((time.time() - t0) * 1000)
        return {
            "order_id": oid,
            "refund": None,
            "reply": "未收到有效的确认操作，请在退款确认卡片中点击【确认提交退款】或【取消 / 我再想想】。",
            "trace": [f"order_refund: 无效确认动作 action={action} ({duration}ms)"],
        }

    try:
        outcome = order_service.execute_refund_decision(order, action, out_refund_no)
        duration = int((time.time() - t0) * 1000)
        draft: RefundDraft = {"out_refund_no": outcome["out_refund_no"], "status": outcome["status"]}
        res: Dict[str, Any] = {
            "order_id": outcome["order_id"],
            "refund": draft,
            "reply": outcome["reply"],
            "trace": [f"order_refund: action={action}, status={outcome['status']} ({duration}ms)"],
        }
        if outcome.get("handoff"):
            res["handoff"] = True
            res["escalation_reason"] = outcome.get("escalation_reason")
        return res
    except Exception as e:
        duration = int((time.time() - t0) * 1000)
        cprint.error(f"[order_refund_node 异常兜底]: {e}")
        return {
            "order_id": oid,
            "refund": None,
            "reply": "系统在处理您的退款申请时遇到临时校验异常，已为您转接人工客服专员为您紧急处理，请稍候...",
            "handoff": True,
            "escalation_reason": f"退款处理节点异常兜底: {e}",
            "trace": [f"order_refund: action={action}, status=error ({duration}ms)"],
        }


@trace_node("qdrant_retrieve", "BGE-M3 向量编码与 Qdrant FAQ 检索")
async def qdrant_retrieve_node(state: AgentState) -> Dict[str, Any]:
    """4. 基于 BGE-M3 向量嵌入检索 FAQ 条款（优先消费上下文改写 query，复用未改写句向量）"""
    t0 = time.time()
    raw_msg = (state.get("user_message") or "").strip()
    query = state.get("rewritten_query") or raw_msg
    reusable_vec = state.get("query_embedding") if query == raw_msg else None
    hits = await asyncio.to_thread(
        qdrant_store.similarity_search,
        query,
        k=settings.TOP_K_RETRIEVAL,
        query_vector=reusable_vec,
    )
    top_score = hits[0]["score"] if hits else 0.0
    top_title = hits[0]["doc"].get("title", "无直接匹配") if hits else "无"
    top_channel = hits[0].get("matchSource", "") if hits else ""
    formatted_hits: List[Hit] = qdrant_store.format_filtered_hits(hits)

    duration = int((time.time() - t0) * 1000)
    channel_tag = f" [{top_channel}]" if top_channel else ""
    return {
        "hits": formatted_hits,
        "trace": [
            f"qdrant_retrieve: hits={len(formatted_hits)}, top_score={top_score:.2f}, 最佳=《{top_title}》{channel_tag} ({duration}ms)"
        ],
    }


@trace_node("deepseek_generate", "组装上下文并调用 DeepSeek 生成答复")
async def deepseek_generate_node(state: AgentState) -> Dict[str, Any]:
    """5. 调用 DeepSeek 大模型生成严谨回答（按需加载会话记忆摘要与订单事实）"""
    t0 = time.time()
    session_id = state.get("session_id")
    session_data = storage_service.get_session(session_id) if session_id else None
    memory_summary = (session_data or {}).get("summaryMemory", "")
    recent_messages = (session_data or {}).get("messages", [])

    order_id = state.get("order_id")
    user_profile = state.get("user_profile", {})
    business_facts = order_service.build_business_facts(order_id, user_profile)

    llm_result = await deepseek_client.generate_completion(
        user_message=state.get("user_message", ""),
        hits=state.get("hits", []),
        memory_summary=memory_summary,
        user_profile=user_profile,
        business_facts=business_facts,
        order_id=order_id,
        recent_messages=recent_messages,
        mode="customer",
    )
    duration = int((time.time() - t0) * 1000)
    status_label = f"降级兜底({llm_result.error})" if llm_result.is_fallback else f"生成答复 ({len(llm_result.content)} 字)"
    return {
        "reply": llm_result.content,
        "handoff": False,
        "trace": [f"deepseek_generate: {status_label} ({duration}ms)"],
    }


@trace_node("human_escalation", "触发人工客服接入与转接升级")
def human_escalation_node(state: AgentState) -> Dict[str, Any]:
    """6. 人工接入触发节点"""
    t0 = time.time()
    reason, reply = intent_service.build_escalation_info(
        intent=state.get("intent", ""),
        sentiment=state.get("sentiment", "neutral"),
        hits=state.get("hits", []),
        similarity_threshold=settings.SIMILARITY_THRESHOLD,
    )
    duration = int((time.time() - t0) * 1000)
    return {
        "reply": reply,
        "handoff": True,
        "escalation_reason": reason,
        "trace": [f"human_escalation: 触发转人工 (原因: {reason}) ({duration}ms)"],
    }


@trace_node("bounded_agent", "有界并发 Tool-Calling 规划与多步取证")
async def bounded_agent_node(state: AgentState) -> Dict[str, Any]:
    """7. 慢路径节点：并发执行只读工具 (query_order/search_knowledge/check_after_sales_eligibility)，写操作移交 interrupt()"""
    t0 = time.time()
    session_id = state.get("session_id")
    session_data = storage_service.get_session(session_id) if session_id else None
    raw_message = state.get("user_message", "")
    rewritten_query = state.get("rewritten_query") or raw_message

    agent_out = await run_bounded_tool_agent(
        user_message=raw_message,
        rewritten_query=rewritten_query,
        user_profile=state.get("user_profile"),
        memory_summary=(session_data or {}).get("summaryMemory", ""),
        recent_messages=(session_data or {}).get("messages", []),
        initial_intent=state.get("intent", "常规售后咨询"),
    )
    duration = int((time.time() - t0) * 1000)
    traces = list(agent_out.get("trace") or [])
    traces.append(
        f"bounded_agent: 完成 (order={agent_out.get('order_id') or '无'}, "
        f"hits={len(agent_out.get('hits') or [])}, {duration}ms)"
    )
    agent_out["trace"] = traces
    return agent_out


# ================= 智能条件路由 =================


def router_after_analysis(state: AgentState) -> str:
    """意图分析后的快慢双路径路由：回调/转人工优先，复合跨域进 bounded_agent，其余走高速确定性 DAG"""
    confirm_action = state.get("confirm_action")
    intent = state.get("intent", "")
    if confirm_action in ("confirm", "cancel"):
        return "order_query"
    if intent == "handoff":
        return "human_escalation"
    if state.get("needs_tool_agent"):
        return "bounded_agent"
    if intent_service.requires_order_query(intent):
        return "order_query"
    return "qdrant_retrieve"


def router_after_bounded_agent(state: AgentState) -> str:
    """慢路径出口路由：触发退款门控进 order_refund (interrupt)，失败升级进 human_escalation，否则直接结束"""
    if state.get("intent") == "退款申请与审批" and state.get("order_id") and not state.get("reply"):
        return "order_refund"
    if state.get("handoff"):
        return "human_escalation"
    return "end"


def router_after_order_query(state: AgentState) -> str:
    """订单查询后的路由：退款申请或确认回调进 order_refund，纯查物流/查政策进知识检索"""
    confirm_action = state.get("confirm_action")
    intent = state.get("intent", "")
    if confirm_action in ("confirm", "cancel") or intent == "退款申请与审批":
        return "order_refund"
    return "qdrant_retrieve"


def router_after_retrieval(state: AgentState) -> str:
    """向量检索后的路由：低分情绪预警转人工；常规未知咨询且无任何知识/订单依据时也转人工防大模型幻觉"""
    hits = state.get("hits", [])
    sentiment = state.get("sentiment", "neutral")
    if not hits and sentiment in ("frustrated", "angry"):
        return "human_escalation"
    effective_query = state.get("rewritten_query") or state.get("user_message", "")
    if (
        state.get("intent") == "常规售后咨询"
        and not hits
        and not state.get("order_id")
        and not intent_service.is_chitchat(effective_query)
    ):
        return "human_escalation"
    return "deepseek_generate"
