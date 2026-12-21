"""AI token 估算：DeepSeek 官方换算（中文 0.6 / 其他 0.3，向上取整）。"""

from features.ai.tokens import est_tokens


def test_est_tokens_cjk_ascii_mixed_and_empty():
    assert est_tokens("") == 0
    assert est_tokens("中文") == 2  # 1.2 → 2
    assert est_tokens("abcd") == 2  # 1.2 → 2
    assert est_tokens("a") == 1  # 0.3 → 1
    assert est_tokens("中文ab") == 2  # 1.8 → 2
    assert est_tokens("中文abcd") == 3  # 2.4 → 3


def test_est_tokens_cjk_punctuation_and_fullwidth_count_as_cjk():
    assert est_tokens("，。") == 2  # U+3000–303F
    assert est_tokens("ＡＢ") == 2  # U+FF00–FFEF


def test_est_tokens_exact_at_whole_number_boundaries():
    assert est_tokens("中" * 5) == 3  # 恰好 3.0，不得因浮点误差进位成 4
    assert est_tokens("中" * 10) == 6
    assert est_tokens("a" * 10) == 3
