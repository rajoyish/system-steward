"""Text bars for the terminal: a single-value bar and a bar split between several values."""
from rich.text import Text

MIN_SHARE = .03  # a non-zero segment never gets less than this much of the bar, so it stays visible


def visible_shares(values):
    """Fractions of the total, with every non-zero value raised to at least ``MIN_SHARE``."""
    total = sum(values)
    if not total:
        return [0.0 for _ in values]
    shares = [max(value / total, MIN_SHARE) if value else 0.0 for value in values]
    scale = sum(shares)
    return [share / scale for share in shares]


def bar(fraction, width, colour, track):
    """A one-line bar ``width`` cells long, filled to ``fraction`` (0–1)."""
    filled = round(max(0.0, min(1.0, fraction)) * width)
    return Text("━" * filled, style=colour).append("━" * (width - filled), style=track)


def stacked_bar(segments, width, track):
    """One line split between [(value, colour)], every non-zero segment at least one cell wide."""
    shares = visible_shares([value for value, _ in segments])
    if not any(shares):
        return Text("━" * width, style=track)
    exact = [share * width for share in shares]
    cells = [int(value) for value in exact]
    for index in sorted(range(len(exact)), key=lambda i: exact[i] - cells[i], reverse=True)[:width - sum(cells)]:
        cells[index] += 1
    text = Text()
    for (_value, colour), length in zip(segments, cells, strict=True):
        text.append("━" * length, style=colour)
    return text
