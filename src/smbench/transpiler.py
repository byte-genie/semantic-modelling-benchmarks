"""Dialect transpilation for compiled SQL plans using sqlglot."""

from __future__ import annotations

import sys
from collections.abc import Mapping

import sqlglot
from sqlglot import exp
from sqlglot.errors import ErrorLevel, SqlglotError

# sqlglot's recursive-descent parser uses ~14 Python stack frames per nested parenthesis
# in MySQL dialect; raise recursion limit so deeply nested CASE/boolean ASTs never trip 1000.
if sys.getrecursionlimit() < 10000:
    sys.setrecursionlimit(10000)

DIALECT_MAP = {
    "mysql": "mysql",
    "postgres": "postgres",
    "postgresql": "postgres",
    "sqlite": "sqlite",
}


class SqlTranspileError(ValueError):
    """Raised when SQL is not a single read-only query or cannot be transpiled cleanly."""


def ensure_readonly_select(sql: str, *, source_dialect: str = "postgres") -> exp.Expression:
    """Parse and verify that *sql* is a single read-only SELECT / UNION / CTE query."""
    cleaned = (sql or "").strip().rstrip(";").strip()
    if not cleaned:
        raise SqlTranspileError("Empty SQL query")
    read_dialect = DIALECT_MAP.get(source_dialect.lower(), source_dialect)
    try:
        trees = sqlglot.parse(cleaned, read=read_dialect)
    except SqlglotError as exc:
        raise SqlTranspileError(f"Failed to parse SQL ({read_dialect}): {exc}") from exc

    trees = [t for t in trees if t is not None]
    if len(trees) != 1:
        raise SqlTranspileError(f"Expected exactly 1 SQL statement, got {len(trees)}")
    root = trees[0]
    if not isinstance(root, (exp.Select, exp.Union, exp.Intersect, exp.Except)):
        raise SqlTranspileError(f"Disallowed non-SELECT SQL statement: {type(root).__name__}")
    return root


def _extract_grouping_set_items(gs_node: exp.GroupingSets) -> list[list[exp.Expression]]:
    sets_out: list[list[exp.Expression]] = []
    for member in gs_node.expressions:
        if isinstance(member, exp.Tuple):
            sets_out.append([e.copy() for e in member.expressions])
        elif isinstance(member, exp.Paren):
            sets_out.append([member.this.copy()] if member.this is not None else [])
        else:
            sets_out.append([member.copy()])
    return sets_out


def _col_sig(node: exp.Expression) -> str:
    return node.sql(dialect="postgres")


def _is_rollup_prefix_chain(sets_list: list[list[exp.Expression]]) -> list[exp.Expression] | None:
    if not sets_list:
        return None
    longest = max(sets_list, key=len)
    if len(sets_list) != len(longest) + 1:
        return None
    longest_sigs = [_col_sig(c) for c in longest]
    expected_prefixes = {tuple(longest_sigs[:i]) for i in range(len(longest_sigs), -1, -1)}
    actual_sets = {tuple(_col_sig(c) for c in gs) for gs in sets_list}
    if actual_sets == expected_prefixes and len(actual_sets) == len(sets_list):
        return longest
    return None


def _rewrite_grouping_sets_for_dialect(query: exp.Expression, dst: str) -> exp.Expression:
    if dst not in {"mysql", "sqlite"}:
        return query

    def _transform(node: exp.Expression) -> exp.Expression:
        if not isinstance(node, exp.Select):
            return node
        group = node.args.get("group")
        if not isinstance(group, exp.Group):
            return node
        gs_nodes = [e for e in group.expressions if isinstance(e, exp.GroupingSets)]
        if len(gs_nodes) != 1 or len(group.expressions) != 1:
            return node
        sets_list = _extract_grouping_set_items(gs_nodes[0])
        rollup_cols = _is_rollup_prefix_chain(sets_list)
        if dst == "mysql" and rollup_cols is not None and rollup_cols:
            new_sel = node.copy()
            new_sel.set("group", exp.Group(expressions=[c.copy() for c in rollup_cols], rollup=[exp.Rollup()]))
            return new_sel

        # General fallback (SQLite or non-rollup GROUPING SETS in MySQL): UNION ALL of grouped SELECT branches
        with_clause = node.args.get("with")
        order_clause = node.args.get("order")
        limit_clause = node.args.get("limit")
        offset_clause = node.args.get("offset")

        all_group_sigs = {_col_sig(c) for gs in sets_list for c in gs}
        branches: list[exp.Select] = []
        for gs in sets_list:
            active_sigs = {_col_sig(c) for c in gs}
            branch = node.copy()
            branch.set("with", None)
            branch.set("order", None)
            branch.set("limit", None)
            branch.set("offset", None)
            new_exprs: list[exp.Expression] = []
            for sel_item in branch.expressions:
                target_expr = sel_item.this if isinstance(sel_item, exp.Alias) else sel_item
                alias_ident = (
                    sel_item.args.get("alias").copy()
                    if isinstance(sel_item, exp.Alias) and sel_item.args.get("alias") is not None
                    else (target_expr.this.copy() if isinstance(target_expr, exp.Column) else None)
                )
                sig = _col_sig(target_expr)
                if sig in all_group_sigs and sig not in active_sigs:
                    null_val: exp.Expression = exp.Null()
                    new_exprs.append(exp.Alias(this=null_val, alias=alias_ident) if alias_ident is not None else null_val)
                else:
                    new_exprs.append(sel_item)
            branch.set("expressions", new_exprs)
            if gs:
                branch.set("group", exp.Group(expressions=[c.copy() for c in gs]))
            else:
                branch.set("group", None)
            branches.append(branch)

        acc: exp.Expression = branches[0]
        for nxt in branches[1:]:
            acc = exp.union(acc, nxt, distinct=False, copy=False)

        outer = exp.select("*").from_(
            exp.Subquery(this=acc, alias=exp.TableAlias(this=exp.Identifier(this="_gs_union")))
        )
        if with_clause is not None:
            outer.set("with", with_clause.copy())
        if order_clause is not None:
            outer.set("order", order_clause.copy())
        if limit_clause is not None:
            outer.set("limit", limit_clause.copy())
        if offset_clause is not None:
            outer.set("offset", offset_clause.copy())
        return outer

    return query.transform(_transform)


def _rewrite_aggregate_filters_for_mysql(query: exp.Expression, dst: str) -> None:
    """Rewrite SQL:2003 `AGG(x) FILTER (WHERE cond)` into ANSI `AGG(CASE WHEN cond THEN x ELSE NULL END)` for MySQL."""
    if dst != "mysql":
        return
    # Walk bottom-up in case a filter predicate itself contains an expression
    for filter_node in reversed(list(query.find_all(exp.Filter))):
        agg = filter_node.this
        where_node = filter_node.expression
        if not isinstance(agg, exp.AggFunc) or not isinstance(where_node, exp.Where) or where_node.this is None:
            continue
        cond = where_node.this.copy()
        new_agg = agg.copy()
        if isinstance(new_agg, exp.Count) and isinstance(new_agg.this, exp.Star):
            new_agg.set(
                "this",
                exp.Case(ifs=[exp.If(this=cond, true=exp.Literal.number(1))], default=exp.Null()),
            )
            filter_node.replace(new_agg)
        elif (
            isinstance(new_agg, exp.Count)
            and isinstance(new_agg.this, exp.Distinct)
            and len(new_agg.this.expressions) == 1
        ):
            inner = new_agg.this.expressions[0].copy()
            new_agg.this.set(
                "expressions",
                [exp.Case(ifs=[exp.If(this=cond, true=inner)], default=exp.Null())],
            )
            filter_node.replace(new_agg)
        elif isinstance(new_agg.this, exp.Expression):
            inner = new_agg.this.copy()
            new_agg.set(
                "this",
                exp.Case(ifs=[exp.If(this=cond, true=inner)], default=exp.Null()),
            )
            filter_node.replace(new_agg)


def _rewrite_nulls_ordering_for_mysql(query: exp.Expression, dst: str) -> None:
    if dst != "mysql":
        return
    # sqlglot natively translates NULLS FIRST/LAST on top-level ORDER BY and ranking windows,
    # but drops NULLS FIRST/LAST inside aggregate window functions (SUM/MIN/MAX/AVG/COUNT OVER ...).
    # In MySQL, ASC places NULLS FIRST (`nulls_first=True`) and DESC places NULLS LAST (`nulls_first=False`).
    for win_node in list(query.find_all(exp.Window)):
        if not isinstance(win_node.this, exp.AggFunc):
            continue
        order_node = win_node.args.get("order")
        if not isinstance(order_node, exp.Order):
            continue
        new_items: list[exp.Expression] = []
        changed = False
        for item in order_node.expressions:
            if not isinstance(item, exp.Ordered) or item.args.get("nulls_first") is None:
                new_items.append(item)
                continue
            is_desc = bool(item.args.get("desc"))
            nulls_first = bool(item.args.get("nulls_first"))
            native_nulls_first = not is_desc
            clean_item = item.copy()
            clean_item.set("nulls_first", native_nulls_first)
            changed = True
            if nulls_first != native_nulls_first:
                null_flag = exp.Paren(this=exp.Is(this=item.this.copy(), expression=exp.Null()))
                new_items.append(
                    exp.Ordered(
                        this=null_flag,
                        desc=nulls_first,
                        nulls_first=(not nulls_first),
                    )
                )
            new_items.append(clean_item)
        if changed:
            order_node.set("expressions", new_items)


def _rewrite_physical_table_casing(query: exp.Expression, table_name_map: Mapping[str, str] | None) -> None:
    if not table_name_map:
        return
    lc_map = {str(k).lower(): str(v) for k, v in table_name_map.items()}
    cte_names = {cte.alias_or_name.lower() for cte in query.find_all(exp.CTE) if cte.alias_or_name}
    for tbl in query.find_all(exp.Table):
        raw_name = tbl.name
        if not raw_name:
            continue
        low = raw_name.lower()
        if not tbl.db and low in cte_names:
            continue
        mapped = lc_map.get(low)
        if mapped and mapped != raw_name:
            tbl.set("this", exp.Identifier(this=mapped, quoted=True))


_PHYS_NUMERIC_TYPES = frozenset(
    {
        "tinyint",
        "smallint",
        "mediumint",
        "int",
        "integer",
        "bigint",
        "int2",
        "int4",
        "int8",
        "float",
        "float4",
        "float8",
        "double",
        "double precision",
        "real",
        "decimal",
        "numeric",
        "dec",
        "fixed",
    }
)
_PHYS_STRING_TYPES = frozenset(
    {
        "char",
        "character",
        "varchar",
        "character varying",
        "text",
        "tinytext",
        "mediumtext",
        "longtext",
        "enum",
        "set",
    }
)
_CAST_BARE_NUMERIC_TARGETS = frozenset(
    {
        "TINYINT",
        "SMALLINT",
        "MEDIUMINT",
        "INT",
        "INTEGER",
        "BIGINT",
        "SIGNED",
        "SIGNED INTEGER",
        "FLOAT",
        "DOUBLE",
        "DOUBLE PRECISION",
        "REAL",
        "DECIMAL",
        "NUMERIC",
    }
)
_CAST_BARE_STRING_TARGETS = frozenset({"CHAR", "VARCHAR", "TEXT", "NCHAR", "NVARCHAR"})


def _elide_redundant_physical_casts(
    query: exp.Expression,
    column_type_map: Mapping[str, Mapping[str, str]] | None,
    dst: str,
) -> None:
    """Strip bare defensive casts on columns whose target physical DDL already shares the scalar family."""
    if not column_type_map or dst != "mysql":
        return
    phys_types: dict[str, dict[str, str]] = {
        str(t_k).lower(): {str(c_k).lower(): str(c_v).strip().lower() for c_k, c_v in cols.items()}
        for t_k, cols in column_type_map.items()
        if isinstance(cols, Mapping)
    }
    if not phys_types:
        return

    cte_col_types: dict[str, dict[str, str]] = {}

    def _source_map_for_select(sel: exp.Select) -> dict[str, str]:
        alias_to_rel: dict[str, str] = {}
        from_clause = sel.args.get("from_") or sel.args.get("from")
        if isinstance(from_clause, exp.From) and isinstance(from_clause.this, exp.Table):
            t = from_clause.this
            if t.name:
                alias_to_rel[(t.alias or t.name).lower()] = t.name.lower()
        for j in sel.args.get("joins") or ():
            if isinstance(j, exp.Join) and isinstance(j.this, exp.Table) and j.this.name:
                alias_to_rel[(j.this.alias or j.this.name).lower()] = j.this.name.lower()
        return alias_to_rel

    def _lookup_col_type(col_node: exp.Column, alias_to_rel: dict[str, str]) -> str | None:
        col_name = col_node.name.lower()
        if not col_name:
            return None
        tbl_qual = col_node.table.lower() if col_node.table else ""
        candidate_rels: list[str] = []
        if tbl_qual and tbl_qual in alias_to_rel:
            candidate_rels.append(alias_to_rel[tbl_qual])
        elif not tbl_qual and len(alias_to_rel) == 1:
            candidate_rels.append(next(iter(alias_to_rel.values())))
        elif not tbl_qual:
            matches = [
                rel
                for rel in set(alias_to_rel.values())
                if col_name in phys_types.get(rel, {}) or col_name in cte_col_types.get(rel, {})
            ]
            if len(matches) == 1:
                candidate_rels.append(matches[0])
        for rel in candidate_rels:
            if rel in cte_col_types and col_name in cte_col_types[rel]:
                return cte_col_types[rel][col_name]
            if rel in phys_types and col_name in phys_types[rel]:
                return phys_types[rel][col_name]
        return None

    def _unwrap_expr_type(node: exp.Expression, alias_to_rel: dict[str, str]) -> str | None:
        cur = node
        while isinstance(cur, (exp.Paren, exp.Collate)):
            cur = cur.this
        if isinstance(cur, exp.Column):
            return _lookup_col_type(cur, alias_to_rel)
        return None

    def _process_select(sel: exp.Select) -> dict[str, str]:
        alias_to_rel = _source_map_for_select(sel)
        if alias_to_rel:
            # Walk bottom-up so nested redundant casts unwrap cleanly
            for cast_node in reversed(list(sel.find_all(exp.Cast, exp.TryCast))):
                if cast_node.find_ancestor(exp.Select) is not sel:
                    continue
                dt = cast_node.to
                if not isinstance(dt, exp.DataType) or dt.expressions:
                    continue
                dt_name = str(dt.this.value if hasattr(dt.this, "value") else dt.this).upper()
                col_tp = _unwrap_expr_type(cast_node.this, alias_to_rel)
                if not col_tp:
                    continue
                if (col_tp in _PHYS_NUMERIC_TYPES and dt_name in _CAST_BARE_NUMERIC_TARGETS) or (
                    col_tp in _PHYS_STRING_TYPES and dt_name in _CAST_BARE_STRING_TARGETS
                ):
                    cast_node.replace(cast_node.this.copy())

        out_cols: dict[str, str] = {}
        for proj in sel.expressions:
            target = proj.this if isinstance(proj, exp.Alias) else proj
            out_name = proj.alias_or_name.lower()
            if not out_name:
                continue
            tp = _unwrap_expr_type(target, alias_to_rel)
            if tp:
                out_cols[out_name] = tp
        return out_cols

    for cte in query.find_all(exp.CTE):
        cte_name = cte.alias_or_name.lower()
        if not cte_name:
            continue
        if isinstance(cte.this, exp.Select):
            cte_col_types[cte_name] = _process_select(cte.this)
        elif isinstance(cte.this, exp.Union):
            merged: dict[str, str] = {}
            for sub_sel in cte.this.find_all(exp.Select):
                sub_cols = _process_select(sub_sel)
                if not merged:
                    merged.update(sub_cols)
            cte_col_types[cte_name] = merged

    cte_select_ids = {id(s) for cte in query.find_all(exp.CTE) for s in cte.find_all(exp.Select)}
    for sel in query.find_all(exp.Select):
        if id(sel) not in cte_select_ids:
            _process_select(sel)


def transpile_sql(
    sql: str,
    *,
    source_dialect: str = "postgres",
    target_dialect: str = "mysql",
    table_name_map: Mapping[str, str] | None = None,
    column_type_map: Mapping[str, Mapping[str, str]] | None = None,
) -> str:
    """Transpile a read-only SQL query from *source_dialect* (e.g. ByteGenie Postgres) to *target_dialect*."""
    src = DIALECT_MAP.get(source_dialect.lower(), source_dialect)
    dst = DIALECT_MAP.get(target_dialect.lower(), target_dialect)
    tree = ensure_readonly_select(sql, source_dialect=src)
    query = tree.copy()
    _rewrite_physical_table_casing(query, table_name_map)
    if src == dst:
        return query.sql(dialect=dst)

    # In PostgreSQL, base projections emit `col COLLATE "C"` for deterministic ordering,
    # which in MySQL overrides native column collations and disables B-tree index pushdown on joins/filters.
    # Keep `utf8mb4_bin` only inside explicit ORDER BY clauses and unwrap projection/filter COLLATE "C".
    for collate in list(query.find_all(exp.Collate)):
        coll_expr = collate.expression
        coll_name = coll_expr.name if isinstance(coll_expr, exp.Identifier) else str(coll_expr).strip('"`')
        if coll_name.upper() == "C":
            if dst == "mysql":
                if collate.find_ancestor(exp.Order) is not None:
                    collate.set("expression", exp.var("utf8mb4_bin"))
                else:
                    collate.replace(collate.this)
            elif dst == "sqlite":
                collate.set("expression", exp.var("BINARY"))

    if src == "postgres":
        _elide_redundant_physical_casts(query, column_type_map, dst)
        _rewrite_aggregate_filters_for_mysql(query, dst)
        # PostgreSQL bare `NUMERIC` / `DECIMAL` preserves arbitrary fractional scale,
        # whereas MySQL bare `CAST(x AS DECIMAL)` defaults to `DECIMAL(10, 0)` (integer rounding).
        if dst == "mysql":
            for dt in list(query.find_all(exp.DataType)):
                if dt.this == exp.DataType.Type.DECIMAL and not dt.expressions:
                    dt.set("this", exp.DataType.Type.DOUBLE)
        query = _rewrite_grouping_sets_for_dialect(query, dst)
        _rewrite_nulls_ordering_for_mysql(query, dst)

    try:
        return query.sql(dialect=dst, unsupported_level=ErrorLevel.WARN)
    except SqlglotError as exc:
        raise SqlTranspileError(f"Failed to transpile SQL from {src} to {dst}: {exc}") from exc
