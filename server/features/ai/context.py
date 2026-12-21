"""AI 上下文规划：切轮、token 预算开窗、历史组装的纯函数。压缩编排由后续任务追加。"""

from features.ai.tokens import est_tokens

# 送给模型的固定开销（系统提示等）的 token 估算值，开窗时从预算里预留
FIXED_OVERHEAD_TOKENS = 30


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
