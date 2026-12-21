"""AI 上下文规划：开窗、组装、压缩编排。摘要模型打桩，不触网。"""

import uuid
from types import SimpleNamespace

import pytest

import db
from features.ai import context, repo  # noqa: F401  # repo 供任务 7/8 的用例使用


def m(mid, role, text):
    return {"id": mid, "role": role, "content": text}


def ascii_round(first_id, tag, chars=100):
    """一轮 = user + assistant，每条 chars 个 ASCII 字符（10 字符 = 3 token，100 字符 = 30 token）。"""
    return [m(first_id, "user", tag + "x" * (chars - len(tag))), m(first_id + 1, "assistant", "y" * chars)]


@pytest.fixture
def ctx_uid():
    """每个用例独立的 uid，结束后清掉它的会话、消息与审计行。"""
    name = "u-ctx-" + uuid.uuid4().hex[:8]
    yield name
    db.ex("DELETE FROM ai_messages WHERE conversation_id IN (SELECT id FROM ai_conversations WHERE uid=?)", (name,))
    db.ex("DELETE FROM ai_conversations WHERE uid=?", (name,))
    db.ex("DELETE FROM ai_usage WHERE uid=?", (name,))


def test_split_rounds_groups_each_user_with_following_assistants():
    msgs = [m(1, "user", "q1"), m(2, "assistant", "a1"), m(3, "user", "q2"), m(4, "assistant", "a2")]
    assert [[x["id"] for x in r] for r in context.split_rounds(msgs)] == [[1, 2], [3, 4]]


def test_split_rounds_handles_unpaired_and_assistant_only():
    unpaired = [m(1, "user", "q1"), m(2, "user", "q2"), m(3, "assistant", "a2")]
    assert [[x["id"] for x in r] for r in context.split_rounds(unpaired)] == [[1], [2, 3]]
    assert [[x["id"] for x in r] for r in context.split_rounds([m(9, "assistant", "a")])] == [[9]]
    assert context.split_rounds([]) == []


def test_window_takes_newest_whole_rounds_within_cap():
    rounds = [ascii_round(1, "a"), ascii_round(3, "b"), ascii_round(5, "c"), ascii_round(7, "d")]  # 每轮 60 token
    assert [r[0]["id"] for r in context.window(rounds, cap=150, base_tokens=30)] == [5, 7]


def test_window_returns_all_rounds_when_they_fit():
    rounds = [ascii_round(1, "a"), ascii_round(3, "b")]
    assert context.window(rounds, cap=150, base_tokens=30) == rounds  # 30 + 60 + 60 = 150 恰好装下


def test_window_keeps_latest_round_even_if_it_alone_exceeds_cap():
    big = [m(1, "user", "x" * 4000), m(2, "assistant", "y" * 4000)]  # 2400 token
    assert [r[0]["id"] for r in context.window([big], cap=100, base_tokens=0)] == [1]
    assert [r[0]["id"] for r in context.window([big, ascii_round(3, "c")], cap=100, base_tokens=0)] == [3]


def test_build_history_without_preamble_when_nothing_pinned():
    rounds = [ascii_round(1, "a")]
    assert context.build_history(summary="", pin_question=None, rounds=rounds) == [
        ("human", rounds[0][0]["content"]),
        ("ai", rounds[0][1]["content"]),
    ]


def test_build_history_preamble_variants():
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
