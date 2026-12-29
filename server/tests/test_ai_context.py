"""AI 上下文规划：开窗、组装、压缩编排。摘要模型打桩，不触网。"""

import uuid
from collections.abc import Iterator
from types import SimpleNamespace
from typing import NoReturn

import pytest

import db
from features.ai import context, repo


def m(mid: int, role: str, text: str) -> dict:
    return {"id": mid, "role": role, "content": text}


def ascii_round(first_id: int, tag: str, chars: int = 100) -> list[dict]:
    """一轮 = user + assistant，每条 chars 个 ASCII 字符（10 字符 = 3 token，100 字符 = 30 token）。"""
    return [m(first_id, "user", tag + "x" * (chars - len(tag))), m(first_id + 1, "assistant", "y" * chars)]


@pytest.fixture
def ctx_uid() -> Iterator[str]:
    """每个用例独立的 uid，结束后清掉它的会话、消息与审计行。"""
    name = "u-ctx-" + uuid.uuid4().hex[:8]
    yield name
    db.ex("DELETE FROM ai_messages WHERE conversation_id IN (SELECT id FROM ai_conversations WHERE uid=?)", (name,))
    db.ex("DELETE FROM ai_conversations WHERE uid=?", (name,))
    db.ex("DELETE FROM ai_usage WHERE uid=?", (name,))


def test_split_rounds_groups_each_user_with_following_assistants() -> None:
    msgs = [m(1, "user", "q1"), m(2, "assistant", "a1"), m(3, "user", "q2"), m(4, "assistant", "a2")]
    assert [[x["id"] for x in r] for r in context.split_rounds(msgs)] == [[1, 2], [3, 4]]


def test_split_rounds_handles_unpaired_and_assistant_only() -> None:
    unpaired = [m(1, "user", "q1"), m(2, "user", "q2"), m(3, "assistant", "a2")]
    assert [[x["id"] for x in r] for r in context.split_rounds(unpaired)] == [[1], [2, 3]]
    assert [[x["id"] for x in r] for r in context.split_rounds([m(9, "assistant", "a")])] == [[9]]
    assert context.split_rounds([]) == []


def test_window_takes_newest_whole_rounds_within_cap() -> None:
    rounds = [ascii_round(1, "a"), ascii_round(3, "b"), ascii_round(5, "c"), ascii_round(7, "d")]  # 每轮 60 token
    assert [r[0]["id"] for r in context.window(rounds, cap=150, base_tokens=30)] == [5, 7]


def test_window_returns_all_rounds_when_they_fit() -> None:
    rounds = [ascii_round(1, "a"), ascii_round(3, "b")]
    assert context.window(rounds, cap=150, base_tokens=30) == rounds  # 30 + 60 + 60 = 150 恰好装下


def test_window_keeps_latest_round_even_if_it_alone_exceeds_cap() -> None:
    big = [m(1, "user", "x" * 4000), m(2, "assistant", "y" * 4000)]  # 2400 token
    assert [r[0]["id"] for r in context.window([big], cap=100, base_tokens=0)] == [1]
    assert [r[0]["id"] for r in context.window([big, ascii_round(3, "c")], cap=100, base_tokens=0)] == [3]


def test_build_history_without_preamble_when_nothing_pinned() -> None:
    rounds = [ascii_round(1, "a")]
    assert context.build_history(summary="", pin_question=None, rounds=rounds) == [
        ("human", rounds[0][0]["content"]),
        ("ai", rounds[0][1]["content"]),
    ]


def test_build_history_preamble_variants() -> None:
    rounds = [ascii_round(3, "b")]
    tail = [("human", rounds[0][0]["content"]), ("ai", rounds[0][1]["content"])]
    both = context.build_history("摘要S", "开场Q", rounds)
    assert both[0] == ("human", "【此前对话】\n开场问题：开场Q\n\n摘要：\n摘要S") and both[1:] == tail
    assert context.build_history("", "开场Q", rounds)[0] == ("human", "【此前对话】\n开场问题：开场Q")
    assert context.build_history("摘要S", None, rounds)[0] == ("human", "【此前对话】\n摘要：\n摘要S")


class _FakeSummaryModel:
    """替代 client.summary_model()：invoke 记录消息并返回固定内容，或抛 error。"""

    def __init__(self, content: str, error: Exception | None = None) -> None:
        self.content, self.error, self.calls = content, error, []

    def invoke(self, messages: list[tuple[str, str]]) -> SimpleNamespace:
        self.calls.append(messages)
        if self.error:
            raise self.error
        return SimpleNamespace(
            content=self.content, response_metadata={"token_usage": {"prompt_tokens": 12, "completion_tokens": 5}}
        )


def _summarize_rows(uid: str) -> list[dict]:
    return db.q("SELECT ok FROM ai_usage WHERE uid=? AND kind='summarize'", (uid,))


def test_node_summarize_builds_prompt_and_audits_ok(monkeypatch, ctx_uid) -> None:
    from features.ai import client

    fake = _FakeSummaryModel("  新摘要\n")
    monkeypatch.setattr(client, "summary_model", lambda: fake)
    out = context.node_summarize("旧摘要", "第一问的原文", [m(1, "user", "问1"), m(2, "assistant", "答1")], uid=ctx_uid)
    assert out == "新摘要"
    system, human = fake.calls[0]
    assert system == ("system", context.SUMMARY_SYSTEM) and human[0] == "human"
    for part in ("第一问的原文", "旧摘要", "用户：问1", "助手：答1"):  # 开场问题、现有摘要、新增对话都进了提示词
        assert part in human[1]
    assert [(int(r["ok"]),) for r in _summarize_rows(ctx_uid)] == [(1,)]


def test_node_summarize_empty_output_raises_and_audits_failure(monkeypatch, ctx_uid) -> None:
    from features.ai import client

    monkeypatch.setattr(client, "summary_model", lambda: _FakeSummaryModel("   "))
    with pytest.raises(ValueError):
        context.node_summarize("", "开场问题", [m(1, "user", "问1")], uid=ctx_uid)
    assert [int(r["ok"]) for r in _summarize_rows(ctx_uid)] == [0]


def test_node_summarize_truncates_overlong_output(monkeypatch, ctx_uid) -> None:
    from features.ai import client

    monkeypatch.setattr(client, "summary_model", lambda: _FakeSummaryModel("摘" * 1500))
    out = context.node_summarize("", "开场问题", [m(1, "user", "问1")], uid=ctx_uid)
    assert len(out) == context.SUMMARY_MAX_CHARS == 1000
    assert [int(r["ok"]) for r in _summarize_rows(ctx_uid)] == [1]


def test_node_summarize_model_error_audits_failure_and_reraises(monkeypatch, ctx_uid) -> None:
    from features.ai import client

    monkeypatch.setattr(client, "summary_model", lambda: _FakeSummaryModel("", error=RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        context.node_summarize("", "开场问题", [m(1, "user", "问1")], uid=ctx_uid)
    assert [int(r["ok"]) for r in _summarize_rows(ctx_uid)] == [0]


def seed_round(conv_id: str, tag: str, chars: int = 100) -> int:
    """绕过模型直接落一轮（每轮 60 token），返回本轮首条消息的真实 id。"""
    before = len(repo.context_state(conv_id)["messages"])
    repo.append_messages(
        conv_id,
        [
            {"role": "user", "content": tag + "x" * (chars - len(tag)), "sources": None},
            {"role": "assistant", "content": "y" * chars, "sources": []},
        ],
    )
    return repo.context_state(conv_id)["messages"][before]["id"]


def test_plan_returns_all_rounds_without_calling_summarizer(ctx_uid, monkeypatch) -> None:
    calls = []
    monkeypatch.setattr(context, "node_summarize", lambda *a, **k: calls.append(a) or "不应被调用")
    conv_id = repo.create_conversation(ctx_uid, "短会话")
    seed_round(conv_id, "q0")
    seed_round(conv_id, "q1")
    plan = context.plan(conv_id, ctx_uid, budget=1000)
    assert [(role, text[:2]) for role, text in plan.history] == [
        ("human", "q0"),
        ("ai", "yy"),
        ("human", "q1"),
        ("ai", "yy"),
    ]
    assert plan.prev_question.startswith("q1")
    assert calls == [] and plan.compressed is False and plan.hard_trimmed is False


def test_plan_compresses_uncovered_overflow_and_saves_watermark(ctx_uid, monkeypatch) -> None:
    seen = {}

    def fake_summarize(old_summary: str, opening_question: str, messages: list[dict], uid: str | None = None) -> str:
        seen.update(old=old_summary, opening=opening_question, ids=[x["id"] for x in messages], uid=uid)
        return "新摘要"

    monkeypatch.setattr(context, "node_summarize", fake_summarize)
    conv_id = repo.create_conversation(ctx_uid, "长会话")
    for i in range(4):
        seed_round(conv_id, f"q{i}")
    plan = context.plan(conv_id, ctx_uid, budget=200)
    msgs = repo.context_state(conv_id)["messages"]
    # 全预算窗口（扣开场问题 30 后上限 170）= 第 3、4 轮；第 1、2 轮在窗口外且未被覆盖 → 压缩
    # 半预算窗口（上限 100 − 30 = 70）= 仅第 4 轮 → 待摘要 = 第 1–3 轮，共 6 条
    assert (seen["old"], seen["uid"]) == ("", ctx_uid) and seen["opening"].startswith("q0")
    assert seen["ids"] == [x["id"] for x in msgs[:6]]
    assert plan.compressed is True and plan.hard_trimmed is False
    assert plan.history[0] == ("human", "【此前对话】\n开场问题：" + seen["opening"] + "\n\n摘要：\n新摘要")
    assert [(role, text[:2]) for role, text in plan.history[1:]] == [("human", "q3"), ("ai", "yy")]
    assert plan.prev_question.startswith("q3")
    saved = repo.context_state(conv_id)
    assert (saved["summary"], saved["summary_upto_id"]) == ("新摘要", msgs[6]["id"] - 1)


def test_plan_hard_trims_when_summarizer_fails(ctx_uid, monkeypatch) -> None:
    def boom(*a: object, **k: object) -> NoReturn:
        raise RuntimeError("模型挂了")

    monkeypatch.setattr(context, "node_summarize", boom)
    conv_id = repo.create_conversation(ctx_uid, "失败硬裁")
    for i in range(4):
        seed_round(conv_id, f"q{i}")
    plan = context.plan(conv_id, ctx_uid, budget=200)
    assert plan.hard_trimmed is True and plan.compressed is False
    assert plan.history[0] == ("human", "【此前对话】\n开场问题：q0" + "x" * 98)
    assert [(role, text[:2]) for role, text in plan.history[1:]] == [
        ("human", "q2"),
        ("ai", "yy"),
        ("human", "q3"),
        ("ai", "yy"),
    ]
    saved = repo.context_state(conv_id)
    assert (saved["summary"], saved["summary_upto_id"]) == (None, None)


def test_plan_hysteresis_and_pinned_opening_question_cost(ctx_uid, monkeypatch) -> None:
    calls = []
    monkeypatch.setattr(
        context, "node_summarize", lambda old, opening, messages, uid=None: calls.append(old) or f"摘要{len(calls)}"
    )
    conv_id = repo.create_conversation(ctx_uid, "滞回")
    for i in range(4):
        seed_round(conv_id, f"q{i}")
    first = context.plan(conv_id, ctx_uid, budget=200)
    assert first.compressed is True and len(calls) == 1
    seed_round(conv_id, "q4")
    second = context.plan(conv_id, ctx_uid, budget=200)
    assert second.compressed is False and len(calls) == 1  # 压缩后窗口只占一半，加一轮仍不触发
    seed_round(conv_id, "q5")
    third = context.plan(conv_id, ctx_uid, budget=215)
    # 预算 215：开场问题已被摘要覆盖，必须扣掉它的 30 token（有效上限 185）才只装得下 2 轮并触发；
    # 漏算则 32 + 180 = 212 ≤ 215 装下 3 轮，不会触发
    assert third.compressed is True and len(calls) == 2 and calls[1] == "摘要1"


def test_plan_budget_shrunk_feeds_all_overflow_to_summarizer(ctx_uid, monkeypatch) -> None:
    """评审聚焦点 5：预算被调小后，老会话首次压缩的输入恰好是水位线到半预算窗口之间的全部消息。"""
    seen = []
    monkeypatch.setattr(
        context,
        "node_summarize",
        lambda old, opening, messages, uid=None: seen.append([x["id"] for x in messages]) or "新摘要",
    )
    conv_id = repo.create_conversation(ctx_uid, "预算调小")
    for i in range(6):
        seed_round(conv_id, f"q{i}")  # 6 轮从未压缩
    plan = context.plan(conv_id, ctx_uid, budget=200)
    msgs = repo.context_state(conv_id)["messages"]
    # 全预算窗口 = 第 5、6 轮；半预算窗口 = 仅第 6 轮 → 待摘要 = 第 1–5 轮，共 10 条
    assert seen == [[x["id"] for x in msgs[:10]]]
    assert plan.compressed is True


def test_plan_with_lone_user_message_does_not_crash(ctx_uid, monkeypatch) -> None:
    """评审聚焦点 1：消息不成对（末尾一条孤立的 user）时按整轮开窗，不崩。"""
    monkeypatch.setattr(context, "node_summarize", lambda *a, **k: "新摘要")
    conv_id = repo.create_conversation(ctx_uid, "不成对")
    seed_round(conv_id, "q0")
    repo.append_messages(conv_id, [{"role": "user", "content": "孤立的追问", "sources": None}])
    plan = context.plan(conv_id, ctx_uid, budget=1000)
    assert [(role, text[:2]) for role, text in plan.history] == [("human", "q0"), ("ai", "yy"), ("human", "孤立")]
    assert plan.prev_question == "孤立的追问" and plan.compressed is False
