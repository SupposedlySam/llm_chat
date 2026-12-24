"""How the server answers a list. Both fake servers answer through this.

THE CAP IS THE POINT. zonai answers `GET /db/list` with at most 500 rows,
whatever `limit` asks for, and says how many matched in `total`. A fake that
answered with every row hid that for months: `channels`, `who` and `owed` read
the first 500 rows of a machine's 1,444 memberships and nothing said so.

Measured on zonai 0.9.1, 2026-12-24: a limit over 500 answers 500; `offset`,
`order_by` ([{"column", "direction"}]) and a `gt` on `id` work; without
`order_by` the rows come in no promised order.
"""

MOST_ROWS = 500


class Unsupported(ValueError):
    """A clause this fake does not know. The caller says it its own way."""


def matches(row, where):
    if not where:
        return True
    kind = where.get("type")
    if kind == "and":
        return all(matches(row, c) for c in where["conditions"])
    if kind == "or":
        return any(matches(row, c) for c in where["conditions"])
    if kind not in ("eq", "gt", "lt"):
        raise Unsupported("unsupported clause %r" % kind)
    value = row.get(where["column"])
    if kind == "eq":
        return value == where["value"]
    if value is None:
        return False
    return value > where["value"] if kind == "gt" else value < where["value"]


def answer(rows, request):
    """The `data` of a list answer: the page of `rows` asked for, copied."""
    found = [dict(r) for r in rows if matches(r, request.get("where"))]
    total = len(found)
    for term in reversed(request.get("order_by") or []):
        column = term["column"]
        # Nulls first, as SQLite sorts them.
        found.sort(key=lambda r: (r.get(column) is not None,
                                  0 if r.get(column) is None else r[column]),
                   reverse=term.get("direction") == "desc")
    limit = request.get("limit")
    limit = MOST_ROWS if limit is None else max(1, min(limit, MOST_ROWS))
    start = request.get("offset") or 0
    return {"items": found[start:start + limit], "total": total}
