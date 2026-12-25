"""Normalize and format counts reported by platforms."""

_COUNT_UNITS = ((1_000_000_000, "B"), (1_000_000, "M"), (1_000, "k"))


def format_compact_count(count: int | None) -> str | None:
    """Display counts from one hundred thousand in compact k/M/B units.

    Args:
        count: The available numeric count.

    Returns:
        The count rounded to one decimal with a ``k``, ``M`` or ``B`` suffix,
        or None below the threshold.
    """
    # 本插件本地差异：上游按 10,000 起用 w，这里改为通用的 k/M/B，100,000 起显示；
    # 10 万以下由调用方显示原始数字或来源的近似计数。
    if count is None or count < 100_000:
        return None
    for index, (scale, suffix) in enumerate(_COUNT_UNITS):
        if count < scale:
            continue
        tenths = (count + scale // 20) // (scale // 10)
        if tenths >= 10_000 and index > 0:
            scale, suffix = _COUNT_UNITS[index - 1]
            tenths = (count + scale // 20) // (scale // 10)
        whole, fraction = divmod(tenths, 10)
        return f"{whole}.{fraction}{suffix}"
    return None


def interaction_count_labels(value: object) -> dict[str, str]:
    """Read the source labels for approximate post interaction counts.

    Args:
        value: The parser's approximate count mapping.

    Returns:
        Non-empty source labels keyed by interaction field.
    """
    if not isinstance(value, dict):
        return {}
    return {
        key: label
        for key, label in value.items()
        if key in {"like_count", "favorite_count", "share_count"}
        and isinstance(label, str)
        and label.strip()
    }


def parse_count(value: object) -> int | None:
    """Read a nonnegative integer reported as a number or decimal string.

    Args:
        value: Raw count from the platform.

    Returns:
        The exact count when available, or None.
    """
    if type(value) is int:
        return value if value >= 0 else None
    if isinstance(value, str) and (digits := value.strip()).isdecimal():
        try:
            return int(digits)
        except ValueError:
            return None
    return None


def parse_rating_value(value: object) -> float | None:
    """Read a finite nonnegative rating or scale from source data.

    Args:
        value: Raw score or maximum score.

    Returns:
        The reported value, or None when it is unavailable.
    """
    if type(value) not in (str, int, float):
        return None
    try:
        rating = float(value)
    except (ValueError, OverflowError):
        return None
    return rating if 0 <= rating < float("inf") else None
