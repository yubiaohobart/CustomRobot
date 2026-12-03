"""
快慢双路径之慢路径执行器：LangGraph 子图 + @tool + ToolNode 有界并发 Agent
核心设计：
1. 原生图拓扑：在局部 StateGraph 中注册 "agent" 节点与 "tools" 节点 (ToolNode)，
   通过条件边构建 START -> agent -> tools -> agent -> END 闭环；
   子图不绑定 Checkpointer，中间 ToolMessage 不污染主图 AgentState 与 PostgreSQL 断点。
2. 声明式工具：使用 @tool 与 convert_to_openai_tool 自动生成 AGENT_TOOLS Schema，
   ToolNode 原生并发调度 (asyncio.gather) 与错误捕获 (handle_tool_errors=True)。
3. 隔离与安全边界：客户画像、同轮查单合并上下文 (_RequestToolContext) 通过 RunnableConfig 注入，
   对大模型完全不可见；写操作 request_refund_card 仅触发并移交主图 order_refund interrupt() 门控。
"""

import asyncio
from dataclasses import dataclass, field
import json
import time
from typing import Annotated, Any, Dict, List, Optional, Tuple, TypedDict

from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool
from langchain_core.utils.function_calling import convert_to_openai_tool
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.prebuilt import ToolNode

from config import settings
from core.llm import deepseek_client
from core.qdrant_store import qdrant_store
from services.order_service import order_service
from workflow.state import Hit


@dataclass
class _RequestToolContext:
    """单次 Agent 请求作用域上下文：封装客户画像与同轮并发查单合并"""

    user_profile: Dict[str, Any]
    _order_tasks: Dict[str, asyncio.Task[Optional[Dict[str, Any]]]] = field(default_factory=dict)

    async def get_order(self, order_id_or_keyword: str) -> Optional[Dict[str, Any]]:
        kw = (order_id_or_keyword or "").strip()
        if not kw:
            return None
        key = kw.upper()
        task = self._order_tasks.get(key)
        if task is None:
            task = asyncio.create_task(
                asyncio.wait_for(
                    asyncio.to_thread(order_service.detect_and_query_order, kw, self.user_profile),
                    timeout=settings.AGENT_TOOL_TIMEOUT_SECONDS,
                )
            )
            self._order_tasks[key] = task
        try:
            return await task
        except Exception:
            self._order_tasks.pop(key, None)
            raise


def _get_tool_ctx(config: RunnableConfig) -> Tuple[Dict[str, Any], Optional[_RequestToolContext]]:
    cfg = (config or {}).get("configurable") or {}
    ctx = cfg.get("tool_ctx")
    if isinstance(ctx, _RequestToolContext):
        return ctx.user_profile, ctx
    profile = cfg.get("user_profile")
    return (profile if isinstance(profile, dict) else {}), None


async def _fetch_owned_order(
    order_id_or_keyword: str,
    config: RunnableConfig,
) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
    profile, ctx = _get_tool_ctx(config)
    if ctx is not None:
        return profile, await ctx.get_order(order_id_or_keyword)
    kw = (order_id_or_keyword or "").strip()
    if not kw:
        return profile, None
    order = await asyncio.wait_for(
        asyncio.to_thread(order_service.detect_and_query_order, kw, profile),
        timeout=settings.AGENT_TOOL_TIMEOUT_SECONDS,
    )
    return profile, order


@tool
async def query_order(
    order_id_or_keyword: Annotated[str, "订单编号（如 ORD-2026-8801）或商品关键词/别名（如 扫地机器人、降噪耳机）"],
    config: RunnableConfig,
) -> str:
    """只读查询归属当前客户的订单详情、商品明细、实付金额与最新快递物流轨迹。"""
    _, order = await _fetch_owned_order(order_id_or_keyword, config)
    if not order:
        return json.dumps({"found": False, "message": "未命中归属当前客户的订单"}, ensure_ascii=False)
    summary = order_service.format_order_summary_text(order)
    return json.dumps(
        {"found": True, "orderId": order.get("orderId"), "summary": summary},
        ensure_ascii=False,
    )


@tool
async def search_knowledge(
    query: Annotated[str, "需要检索的政策子问题或核心关键词"],
    config: RunnableConfig,
    top_k: Annotated[int, "返回条款条数（1~5，默认3）"] = 3,
) -> str:
    """只读检索 XX商城售后服务与退换货政策知识库（支持按子问题拆词多次或并发检索）。"""
    del config  # 保留 RunnableConfig 注入签名以兼容 ToolNode 统一调度
    try:
        k = max(1, min(5, int(top_k)))
    except Exception:
        k = settings.TOP_K_RETRIEVAL

    raw_hits = await asyncio.wait_for(
        asyncio.to_thread(qdrant_store.similarity_search, query.strip(), k=k),
        timeout=settings.AGENT_TOOL_TIMEOUT_SECONDS,
    )
    filtered: List[Hit] = qdrant_store.format_filtered_hits(raw_hits)
    return json.dumps(
        {
            "count": len(filtered),
            "clauses": [
                {
                    "id": h["id"],
                    "title": h["title"],
                    "score": h["score"],
                    "content": h["snippet"],
                }
                for h in filtered
            ],
        },
        ensure_ascii=False,
    )


@tool
async def check_after_sales_eligibility(
    order_id_or_keyword: Annotated[str, "订单编号或商品关键词"],
    config: RunnableConfig,
) -> str:
    """只读核验订单的 7 天无理由退货期、会员退货运费补贴、15 天免费换新/1 年联保资格以及退款审批门槛。"""
    profile, order = await _fetch_owned_order(order_id_or_keyword, config)
    if not order:
        return json.dumps(
            {
                "found": False,
                "message": "未找到归属当前客户的对应订单，无法精确核验订单级售后时效；可依据商城通用政策答复。",
            },
            ensure_ascii=False,
        )
    elig = order_service.check_after_sales_eligibility(order_id_or_keyword, profile, order=order)
    return json.dumps(elig, ensure_ascii=False)


@tool
async def request_refund_card(
    order_id_or_keyword: Annotated[str, "待退款的订单编号或商品关键词"],
    config: RunnableConfig,
) -> str:
    """触发退款二次确认卡片门控（写操作安全边界）。不会直接执行扣款，仅在客户明确提出立即退款/退货退款时调用。"""
    _, order = await _fetch_owned_order(order_id_or_keyword, config)
    if not order:
        return json.dumps(
            {
                "accepted": False,
                "refundGate": False,
                "message": "未找到归属当前客户的有效订单，请提示用户提供准确订单编号",
            },
            ensure_ascii=False,
        )
    return json.dumps(
        {
            "accepted": True,
            "refundGate": True,
            "orderId": order.get("orderId"),
            "message": "已通过安全门控校验，即将移交 LangGraph interrupt() 弹出退款确认卡片",
        },
        ensure_ascii=False,
    )


_TOOLS = [query_order, search_knowledge, check_after_sales_eligibility, request_refund_card]
AGENT_TOOLS: List[Dict[str, Any]] = [convert_to_openai_tool(t) for t in _TOOLS]

_TOOL_AGENT_SYSTEM_PROMPT = (
    "你是 XX商城 的资深售后智能体规划器，负责处理包含多个诉求或需要跨系统取证的复杂客户咨询。\n"
    "请遵守以下执行纪律：\n"
    "1. 如需同时查询订单物流、检索售后条款或核验保修/退换资格，请在单轮中并发调用多个只读工具收集完整证据，避免串行浪费轮次；\n"
    "2. 严格依据工具返回的真实订单数据与知识库条款逐条作答，严禁编造订单号、金额、时效或服务承诺；\n"
    "3. 写操作安全边界：只有当客户明确要求“立即发起/提交退款或退货退款”时才调用 request_refund_card；"
    "若客户只是咨询政策、运费或询问“能不能退/怎么修”，严禁调用 request_refund_card；\n"
    "4. 信息收集完毕后，直接给出清晰、分点、有温度的中文回复。"
)


def _safe_parse_json(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


class _ToolAgentState(TypedDict, total=False):
    """慢路径局部子图内部状态（不写入主图 Checkpointer）"""

    messages: Annotated[List[AnyMessage], add_messages]
    system_prompt: str
    initial_intent: str
    intent: str
    step: int
    max_steps: int
    last_llm_ms: int
    order_id: Optional[str]
    hits_by_id: Dict[str, Hit]
    reply: Optional[str]
    handoff: bool
    trace: List[str]


def _to_openai_messages(system_prompt: str, lc_messages: List[AnyMessage]) -> List[Dict[str, Any]]:
    oai: List[Dict[str, Any]] = [{"role": "system", "content": system_prompt}]
    for msg in lc_messages:
        if isinstance(msg, AIMessage):
            item: Dict[str, Any] = {"role": "assistant", "content": str(msg.content or "")}
            if getattr(msg, "tool_calls", None):
                item["tool_calls"] = [
                    {
                        "id": tc.get("id", ""),
                        "type": "function",
                        "function": {
                            "name": tc.get("name", ""),
                            "arguments": json.dumps(tc.get("args") or {}, ensure_ascii=False),
                        },
                    }
                    for tc in msg.tool_calls
                ]
            oai.append(item)
        elif isinstance(msg, ToolMessage):
            oai.append(
                {
                    "role": "tool",
                    "tool_call_id": msg.tool_call_id,
                    "content": msg.content if isinstance(msg.content, str) else json.dumps(msg.content, ensure_ascii=False),
                }
            )
        else:
            oai.append({"role": "user", "content": str(msg.content or "")})
    return oai


def _collect_trailing_tool_results(
    lc_messages: List[AnyMessage],
    *,
    step: int,
    last_llm_ms: int,
    resolved_order_id: Optional[str],
    hits_by_id: Dict[str, Hit],
    traces: List[str],
) -> Tuple[Optional[str], bool]:
    trailing: List[ToolMessage] = []
    for msg in reversed(lc_messages):
        if isinstance(msg, ToolMessage):
            trailing.append(msg)
        else:
            break
    if not trailing:
        return resolved_order_id, False

    trailing.reverse()
    tool_labels: List[str] = []
    refund_gate_triggered = False

    for tm in trailing:
        tool_labels.append(getattr(tm, "name", "") or "tool")
        t_content = tm.content if isinstance(tm.content, str) else json.dumps(tm.content, ensure_ascii=False)
        parsed = _safe_parse_json(t_content)
        if parsed.get("orderId"):
            resolved_order_id = parsed["orderId"]
        for clause in parsed.get("clauses") or []:
            cid = clause.get("id")
            if not cid:
                continue
            hit: Hit = {
                "id": cid,
                "title": clause.get("title", ""),
                "score": float(clause.get("score") or 0.0),
                "snippet": clause.get("content", ""),
            }
            prev = hits_by_id.get(cid)
            if prev is None or hit["score"] > prev["score"]:
                hits_by_id[cid] = hit
        if parsed.get("refundGate"):
            refund_gate_triggered = True

    mode_tag = "ToolNode并发" if len(tool_labels) > 1 else "ToolNode调用"
    traces.append(f"bounded_agent[step{step}]: {mode_tag} [{', '.join(tool_labels)}] (LLM={last_llm_ms}ms)")
    return resolved_order_id, refund_gate_triggered


async def _agent_llm_node(state: _ToolAgentState) -> Dict[str, Any]:
    """慢路径决策节点：聚合上一轮 ToolNode 输出、检查退款门控与步数预算，并调用 DeepSeek"""
    lc_messages = list(state.get("messages") or [])
    step = int(state.get("step") or 0)
    max_steps = max(1, int(state.get("max_steps") or settings.AGENT_MAX_STEPS))
    hits_by_id = dict(state.get("hits_by_id") or {})
    traces = list(state.get("trace") or [])
    resolved_order_id, refund_gate_triggered = _collect_trailing_tool_results(
        lc_messages,
        step=step,
        last_llm_ms=int(state.get("last_llm_ms") or 0),
        resolved_order_id=state.get("order_id"),
        hits_by_id=hits_by_id,
        traces=traces,
    )

    if refund_gate_triggered and resolved_order_id:
        traces.append(
            f"bounded_agent: 捕获写操作 request_refund_card，移交订单 [{resolved_order_id}] 至 order_refund interrupt() 安全门控"
        )
        return {
            "intent": "退款申请与审批",
            "order_id": resolved_order_id,
            "hits_by_id": hits_by_id,
            "trace": traces,
        }

    next_step = step + 1
    system_prompt = state.get("system_prompt") or _TOOL_AGENT_SYSTEM_PROMPT
    oai_messages = _to_openai_messages(system_prompt, lc_messages)

    if next_step > max_steps:
        converge_prompt = "已达到工具调用步数上限，请立即停止调用任何工具，直接基于上述已获取的事实给出完整准确的最终答复。"
        oai_messages.append({"role": "user", "content": converge_prompt})
        conv_res = await deepseek_client.chat_with_tools(oai_messages, tools=None, tool_choice=None)
        if conv_res.ok and conv_res.content:
            traces.append(
                f"bounded_agent[converge]: 达到 max_steps={max_steps} 步数封顶，强制收敛输出 ({conv_res.latency_ms}ms)"
            )
            return {
                "messages": [HumanMessage(content=converge_prompt), AIMessage(content=conv_res.content)],
                "order_id": resolved_order_id,
                "hits_by_id": hits_by_id,
                "reply": conv_res.content,
                "trace": traces,
            }
        traces.append("bounded_agent[escalation]: 强制收敛失败，升级人工坐席兜底")
        return {
            "order_id": resolved_order_id,
            "hits_by_id": hits_by_id,
            "handoff": True,
            "trace": traces,
        }

    res = await deepseek_client.chat_with_tools(oai_messages, tools=AGENT_TOOLS, tool_choice="auto")
    if not res.ok:
        traces.append(f"bounded_agent[step{next_step}]: LLM 调用失败 ({res.error})，升级人工坐席兜底")
        return {
            "step": next_step,
            "order_id": resolved_order_id,
            "hits_by_id": hits_by_id,
            "handoff": True,
            "trace": traces,
        }

    if not res.tool_calls:
        traces.append(f"bounded_agent[step{next_step}]: 直接收敛生成答复 ({res.latency_ms}ms)")
        return {
            "messages": [AIMessage(content=res.content)],
            "step": next_step,
            "order_id": resolved_order_id,
            "hits_by_id": hits_by_id,
            "reply": res.content,
            "trace": traces,
        }

    ai_msg = AIMessage(
        content=res.content or "",
        tool_calls=[
            {
                "id": tc.get("id", ""),
                "name": (tc.get("function") or {}).get("name", ""),
                "args": _safe_parse_json((tc.get("function") or {}).get("arguments")),
                "type": "tool_call",
            }
            for tc in res.tool_calls
        ],
    )
    return {
        "messages": [ai_msg],
        "step": next_step,
        "last_llm_ms": res.latency_ms,
        "order_id": resolved_order_id,
        "hits_by_id": hits_by_id,
        "trace": traces,
    }


def _route_after_agent(state: _ToolAgentState) -> str:
    msgs = state.get("messages") or []
    last = msgs[-1] if msgs else None
    if isinstance(last, AIMessage) and getattr(last, "tool_calls", None):
        return "tools"
    return "end"


_sub_builder = StateGraph(_ToolAgentState)
_sub_builder.add_node("agent", _agent_llm_node)
_sub_builder.add_node("tools", ToolNode(_TOOLS, handle_tool_errors=True))
_sub_builder.add_edge(START, "agent")
_sub_builder.add_conditional_edges("agent", _route_after_agent, {"tools": "tools", "end": END})
_sub_builder.add_edge("tools", "agent")
_TOOL_AGENT_GRAPH = _sub_builder.compile()


async def run_bounded_tool_agent(
    *,
    user_message: str,
    rewritten_query: str,
    user_profile: Optional[Dict[str, Any]],
    memory_summary: str,
    recent_messages: Optional[List[Dict[str, Any]]],
    initial_intent: str,
) -> Dict[str, Any]:
    """
    执行基于 LangGraph 子图 (agent <-> ToolNode) 的有界并发 Tool-Calling 循环：
    返回字段可直接合并至主图 AgentState。
    """
    profile = user_profile or {}
    recent_order = profile.get("recentOrder") if isinstance(profile.get("recentOrder"), dict) else {}
    bound_oid = profile.get("orderId") or recent_order.get("orderId") or "暂无"

    user_context = (
        f"客户称呼：{profile.get('name') or profile.get('userName') or '尊敬的客户'}\n"
        f"会员等级：{profile.get('vipLevel') or profile.get('tier') or '普通会员'}\n"
        f"画像关联订单号：{bound_oid}\n"
        f"历史摘要：{memory_summary.strip() or '无'}\n"
        f"NLU 语境改写：{rewritten_query or user_message}\n"
        f"原始客户提问：{user_message}"
    )

    turns = deepseek_client.extract_recent_turns(
        recent_messages,
        current_user_message=user_message,
        max_history=4,
    )
    initial_messages: List[AnyMessage] = [
        AIMessage(content=t["content"]) if t["role"] == "assistant" else HumanMessage(content=t["content"])
        for t in turns
    ]
    initial_messages.append(HumanMessage(content=user_context))

    max_steps = max(1, settings.AGENT_MAX_STEPS)
    ctx = _RequestToolContext(user_profile=profile)
    sub_config: RunnableConfig = {
        "recursion_limit": max(12, max_steps * 3 + 4),
        "configurable": {"user_profile": profile, "tool_ctx": ctx},
    }

    final_state = await _TOOL_AGENT_GRAPH.ainvoke(
        {
            "messages": initial_messages,
            "system_prompt": _TOOL_AGENT_SYSTEM_PROMPT,
            "initial_intent": initial_intent,
            "intent": initial_intent,
            "step": 0,
            "max_steps": max_steps,
            "last_llm_ms": 0,
            "order_id": None,
            "hits_by_id": {},
            "reply": None,
            "handoff": False,
            "trace": [],
        },
        config=sub_config,
    )

    hits_by_id = final_state.get("hits_by_id") or {}
    sorted_hits = sorted(hits_by_id.values(), key=lambda x: x["score"], reverse=True)[: settings.TOP_K_RETRIEVAL]
    traces = list(final_state.get("trace") or [])
    reply = final_state.get("reply")
    handoff = bool(final_state.get("handoff"))
    intent = final_state.get("intent") or initial_intent
    resolved_order_id = final_state.get("order_id")

    if not reply and not handoff and not (intent == "退款申请与审批" and resolved_order_id):
        traces.append("bounded_agent[escalation]: 未能收敛有效答复，升级人工坐席兜底")
        handoff = True

    out: Dict[str, Any] = {
        "intent": intent,
        "order_id": resolved_order_id,
        "hits": sorted_hits,
        "handoff": handoff,
        "trace": traces,
    }
    if reply is not None:
        out["reply"] = reply
    return out
