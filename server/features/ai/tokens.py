"""AI token 估算：DeepSeek 官方换算（中文 0.6 / 其他 0.3，向上取整）。"""

# CJK 判定区间（含端点）：CJK 标点、扩展 A、统一表意文字、兼容表意文字、全角形式
_CJK_RANGES: tuple[tuple[int, int], ...] = (
    (0x3000, 0x303F),
    (0x3400, 0x4DBF),
    (0x4E00, 0x9FFF),
    (0xF900, 0xFAFF),
    (0xFF00, 0xFFEF),
)


def _is_cjk(ch: str) -> bool:
    code = ord(ch)
    return any(lo <= code <= hi for lo, hi in _CJK_RANGES)


def est_tokens(text: str) -> int:
    """估算一段文本的 token 数：CJK 字符按 0.6 token/字，其余按 0.3 token/字。

    用整数运算实现向上取整（ceil(x/10) == (10x + 9) // 10，此处 x = 6*cjk + 3*other），
    避免浮点 ceil 在恰好整值处（如 5 个汉字 = 3.0）因误差多进一位。
    """
    cjk = sum(1 for ch in text if _is_cjk(ch))
    other = len(text) - cjk
    return (6 * cjk + 3 * other + 9) // 10
