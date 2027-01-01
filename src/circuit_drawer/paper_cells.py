"""Abbreviation of a verified two-terminal string *inside* a larger circuit."""


def displayed_cells(count, capacity, *, focus=None):
    """Numbered cells to show. Never pass a whole system or an untraced string.

    Keep the ends and any cell selected for the inset. With room for three
    cells it is usually clearer to show all three. Ellipsis is an open
    interval between blocks, never a wire shorting the omitted string.
    """
    if count < 3 or count <= capacity:
        return list(range(count))
    kept = {0, count-1}
    if focus is not None:
        kept.add(focus)
    return sorted(kept)
