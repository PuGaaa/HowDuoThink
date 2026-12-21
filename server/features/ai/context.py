"""AI 上下文规划：切轮、token 预算开窗、历史组装的纯函数。压缩编排由后续任务追加。"""

import logging
import time

from features.ai import client, usage
from features.ai.tokens import est_tokens

logger = logging.getLogger("server")

# 送给模型的固定开销（系统提示等）的 token 估算值，开窗时从预算里预留
FIXED_OVERHEAD_TOKENS = 30

# 摘要后处理上限：超过即截断采用（模型侧 max_tokens=1000 已限输出，此处兜底）
SUMMARY_MAX_CHARS: int = 1000
SUMMARY_SYSTEM: str = "你是技术对话的摘要助手，只输出摘要正文。"
SUMMARY_PROMPT: str = """把「新增对话」并入「现有摘要」，输出合并后的新摘要，供后续对话作为上文使用。

要求：
- 中文，不超过 500 个汉字，纯文本分点
- 保留：用户的问题与目标、关键结论、已排除的原因、用户交代的环境/约束、未解决的问题
- 不写思维链、不写寒暄、不复制大段原文
- 开场问题单独给出，只作为理解脉络的锚点，不必复述

【开场问题】
{opening}

【现有摘要】
{old_summary}

【新增对话】
{transcript}
"""


def split_rounds(messages: list[dict]) -> list[list[dict]]:
    """把会话消息切成轮：每条 user 消息开启新一轮，其后的 assistant 归入该轮。

    开头没有 user 的 assistant 自成一轮；消息不成对（连续 user、缺 assistant）不会崩，
    仍按上述规则整轮取舍。
    """
    rounds: list[list[dict]] = []
    for msg in messages:
        if msg["role"] == "user" or not rounds:
            rounds.append([msg])
        else:
            rounds[-1].append(msg)
    return rounds


def window(rounds: list[list[dict]], cap: int, base_tokens: int) -> list[list[dict]]:
    """在 token 预算内从最新一轮往旧开窗：base_tokens + Σ轮内各条 est_tokens 不超过 cap。

    至少保留最新一轮（即使它自己就超预算，否则追问失忆）；返回的轮保持时间升序
    （最新一轮在最后）；不修改传入参数。开场问题的开销不在这里处理（调用方调小 cap）。
    """
    kept: list[list[dict]] = []
    total = base_tokens
    for rnd in reversed(rounds):
        cost = sum(est_tokens(msg["content"]) for msg in rnd)
        if kept and total + cost > cap:
            break
        kept.append(rnd)
        total += cost
    kept.reverse()
    return kept


def build_history(summary: str, pin_question: str | None, rounds: list[list[dict]]) -> list[tuple[str, str]]:
    """把滚动摘要与可选的开场问题和各轮组装成送给模型的消息序列。

    摘要与开场问题拼成一条 human 前置消息（两段都没有时不产生）；其后依次是
    各轮的 ("human", 提问)、("ai", 回答)。
    """
    parts: list[str] = []
    if pin_question:
        parts.append(f"开场问题：{pin_question}")
    if summary:
        parts.append(f"摘要：\n{summary}")
    history: list[tuple[str, str]] = []
    if parts:
        history.append(("human", "【此前对话】\n" + "\n\n".join(parts)))
    for rnd in rounds:
        for msg in rnd:
            history.append(("human" if msg["role"] == "user" else "ai", msg["content"]))
    return history


def node_summarize(old_summary: str, opening_question: str, messages: list[dict], uid: str | None = None) -> str:
    """压缩节点：旧摘要 + 新溢出的对话交给摘要模型，产出合并后的新摘要。

    transcript 每条一行（user 前缀「用户：」，assistant 前缀「助手：」）；old_summary 为空填（无）。
    后处理：strip 后为空抛 ValueError；超过 SUMMARY_MAX_CHARS 截断并告警。失败抛异常，
    由任务 8 的 plan 按预算硬裁兜底。审计照 node_answer_stream：finally 里恰好落一行
    kind='summarize'（成功/异常/空输出三条路径都覆盖），不计日配额、不经限速。
    """
    transcript = "\n".join(("用户：" if msg["role"] == "user" else "助手：") + msg["content"] for msg in messages)
    prompt = SUMMARY_PROMPT.format(opening=opening_question, old_summary=old_summary or "（无）", transcript=transcript)
    t0 = time.perf_counter()
    ok = False
    pin = pout = 0
    try:
        resp = client.summary_model().invoke([("system", SUMMARY_SYSTEM), ("human", prompt)])
        pin, pout = usage.extract_tokens(resp)
        out = (resp.content or "").strip()
        if not out:
            raise ValueError("摘要模型返回空白输出")
        if len(out) > SUMMARY_MAX_CHARS:
            out = out[:SUMMARY_MAX_CHARS]
            logger.warning("[ai-summarize] 摘要超长，已截断到 %d 字符", SUMMARY_MAX_CHARS)
        ok = True
        return out
    finally:
        usage.log_usage(uid, "summarize", pin, pout, int((time.perf_counter() - t0) * 1000), ok=ok)
