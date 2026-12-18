"""A deliberately small SOQL interpreter.

Supported grammar (case-insensitive keywords):

    SELECT field[, field | Parent.Field ...] | COUNT()
    FROM Object
    [WHERE cond [AND cond ...]]
    [ORDER BY field [ASC|DESC]]
    [LIMIT n] [OFFSET n]

    cond  := field op literal | field IN (literal, ...)
    op    := = | != | < | <= | > | >= | LIKE
    literal := 'string' | number | true | false | null | 2026-01-01 | 2026-01-01T00:00:00Z

That is enough for incremental sync (``WHERE SystemModstamp >= ...``), lookups
by external id and the UI list views. Anything else returns MALFORMED_QUERY,
which is what a real org does for syntax it does not understand.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .schema import OBJECTS, all_field_names
from .store import ApiError, Store, parse_sf_datetime

DT_LITERAL = re.compile(r"^\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:?\d{2})?)?$")
TOKEN = re.compile(r"\s*('(?:[^'\\]|\\.)*'|\(|\)|,|!=|<=|>=|=|<|>|[^\s(),=<>!]+)")


@dataclass
class Condition:
    field: str
    op: str
    value: Any


@dataclass
class Query:
    obj: str
    fields: list[str]
    count_only: bool = False
    where: list[Condition] = field(default_factory=list)
    order_by: str | None = None
    descending: bool = False
    limit: int | None = None
    offset: int = 0


def _malformed(msg: str) -> ApiError:
    return ApiError(400, "MALFORMED_QUERY", msg)


def tokenize(q: str) -> list[str]:
    tokens, pos = [], 0
    q = q.strip()
    while pos < len(q):
        m = TOKEN.match(q, pos)
        if not m:
            raise _malformed(f"unexpected token near: {q[pos:pos + 20]}")
        tokens.append(m.group(1))
        pos = m.end()
    return tokens


def _literal(tok: str) -> Any:
    if tok.startswith("'"):
        return tok[1:-1].replace("\\'", "'")
    low = tok.lower()
    if low == "null":
        return None
    if low in ("true", "false"):
        return low == "true"
    if DT_LITERAL.match(tok):
        return parse_sf_datetime(tok) if "T" in tok else tok
    try:
        return float(tok) if "." in tok else int(tok)
    except ValueError:
        raise _malformed(f"unexpected literal: {tok}")


def parse(q: str) -> Query:
    try:
        return _parse(q)
    except (IndexError, ValueError):
        raise _malformed("unexpected end of query or bad token")


def _parse(q: str) -> Query:
    t = tokenize(q)
    i = 0

    def peek(k: int = 0) -> str | None:
        return t[i + k] if i + k < len(t) else None

    def expect(word: str) -> None:
        nonlocal i
        if (peek() or "").upper() != word:
            raise _malformed(f"expecting '{word}', found '{peek()}'")
        i += 1

    expect("SELECT")
    fields: list[str] = []
    count_only = False
    if (peek() or "").upper() == "COUNT" and peek(1) == "(":
        i += 3  # COUNT ( )
        count_only = True
    else:
        while True:
            tok = peek()
            if tok is None:
                raise _malformed("unexpected end of query")
            fields.append(tok)
            i += 1
            if peek() == ",":
                i += 1
                continue
            break
    expect("FROM")
    obj = peek()
    i += 1
    canonical = {k.lower(): k for k in OBJECTS}
    if obj is None or obj.lower() not in canonical:
        raise ApiError(400, "INVALID_TYPE", f"sObject type '{obj}' is not supported.")
    obj = canonical[obj.lower()]
    query = Query(obj=obj, fields=fields, count_only=count_only)

    valid = {f.lower(): f for f in all_field_names(obj)}

    def resolve(name: str) -> str:
        if "." in name:
            return name  # relationship path, validated at projection time
        if name.lower() not in valid:
            raise ApiError(400, "INVALID_FIELD", f"No such column '{name}' on entity '{obj}'.")
        return valid[name.lower()]

    query.fields = [resolve(f) for f in fields]

    while i < len(t):
        kw = t[i].upper()
        if kw == "WHERE":
            i += 1
            while True:
                fname = resolve(t[i]); i += 1
                op = t[i].upper(); i += 1
                if op == "IN":
                    if t[i] != "(":
                        raise _malformed("expecting '(' after IN")
                    i += 1
                    values = []
                    while t[i] != ")":
                        if t[i] != ",":
                            values.append(_literal(t[i]))
                        i += 1
                    i += 1
                    query.where.append(Condition(fname, "IN", values))
                else:
                    if op not in ("=", "!=", "<", "<=", ">", ">=", "LIKE"):
                        raise _malformed(f"unexpected operator '{op}'")
                    query.where.append(Condition(fname, op, _literal(t[i])))
                    i += 1
                if i < len(t) and t[i].upper() == "AND":
                    i += 1
                    continue
                if i < len(t) and t[i].upper() == "OR":
                    raise _malformed("OR is not supported by this mock")
                break
        elif kw == "ORDER":
            i += 1
            expect("BY")
            query.order_by = resolve(t[i]); i += 1
            if i < len(t) and t[i].upper() in ("ASC", "DESC"):
                query.descending = t[i].upper() == "DESC"
                i += 1
        elif kw == "LIMIT":
            query.limit = int(t[i + 1]); i += 2
        elif kw == "OFFSET":
            query.offset = int(t[i + 1]); i += 2
        else:
            raise _malformed(f"unexpected token: '{t[i]}'")
    return query


def _cmp_value(v: Any) -> Any:
    if isinstance(v, str) and DT_LITERAL.match(v.replace(".000+0000", "Z")) and "T" in v:
        return parse_sf_datetime(v)
    return v


def _match(rec: dict, c: Condition) -> bool:
    left = rec.get(c.field)
    if c.op == "IN":
        if isinstance(left, str):
            return left.lower() in {v.lower() if isinstance(v, str) else v for v in c.value}
        return left in c.value
    if c.op == "LIKE":
        pattern = "^" + re.escape(str(c.value)).replace("%", ".*").replace("_", ".") + "$"
        return left is not None and re.match(pattern, str(left), re.IGNORECASE) is not None
    right = c.value
    if isinstance(right, datetime):
        if left is None:
            return False
        left = _cmp_value(left)
    if isinstance(left, str) and isinstance(right, str):  # text comparisons are case-insensitive in SOQL
        left, right = left.lower(), right.lower()
    if c.op == "=":
        return left == right
    if c.op == "!=":
        return left != right
    if left is None or right is None:
        return False
    try:
        return {"<": left < right, "<=": left <= right, ">": left > right, ">=": left >= right}[c.op]
    except TypeError:
        return False


def execute(store: Store, q: Query, include_deleted: bool = False) -> tuple[int, list[dict]]:
    rows = [r for r in store.all(q.obj, include_deleted=include_deleted)
            if all(_match(r, c) for c in q.where)]
    if q.order_by:
        key = q.order_by
        rows.sort(key=lambda r: (r.get(key) is None, _cmp_value(r.get(key)) if r.get(key) is not None else 0),
                  reverse=q.descending)
    if q.count_only:
        return len(rows), []
    rows = rows[q.offset:]
    if q.limit is not None:
        rows = rows[: q.limit]
    return len(rows), [project(store, q.obj, r, q.fields) for r in rows]


def project(store: Store, obj: str, rec: dict, fields: list[str]) -> dict:
    from .schema import API_VERSION
    out: dict[str, Any] = {"attributes": {"type": obj, "url": f"/services/data/{API_VERSION}/sobjects/{obj}/{rec['Id']}"}}
    for f in fields:
        if "." in f:
            rel, child = f.split(".", 1)
            ref_field = rel + "Id"
            meta = OBJECTS[obj]["fields"].get(ref_field)
            if not meta or meta.get("type") != "reference":
                raise ApiError(400, "INVALID_FIELD", f"Didn't understand relationship '{rel}' in field path.")
            target = meta["reference_to"]
            parent = store.get(target, rec.get(ref_field)) if rec.get(ref_field) else None
            out[rel] = None if parent is None else {
                "attributes": {"type": target, "url": f"/services/data/{API_VERSION}/sobjects/{target}/{parent['Id']}"},
                child: parent.get(child),
            }
        else:
            out[f] = rec.get(f)
    return out
