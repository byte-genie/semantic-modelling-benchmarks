"""Unit tests for Postgres -> MySQL SQL transpilation and read-only enforcement."""

from __future__ import annotations

import pytest

from smbench.transpiler import SqlTranspileError, ensure_readonly_select, transpile_sql


def test_transpile_postgres_cte_and_collate_to_mysql() -> None:
    pg_sql = """
    WITH base AS (
        SELECT department_code COLLATE "C" AS department_code, CAST(amount AS NUMERIC) AS amt
        FROM fact_expenses
        WHERE fiscal_year = 2024
    )
    SELECT department_code, SUM(amt) AS total_amt
    FROM base
    GROUP BY department_code
    ORDER BY department_code COLLATE "C" ASC
    """
    mysql_sql = transpile_sql(pg_sql, source_dialect="postgres", target_dialect="mysql")
    assert "WITH" in mysql_sql.upper()
    assert "department_code COLLATE utf8mb4_bin ASC" in mysql_sql
    assert "SELECT department_code AS department_code, CAST(amount AS DOUBLE) AS amt" in mysql_sql
    assert 'COLLATE "C"' not in mysql_sql


def test_rejects_non_select_and_multi_statement_sql() -> None:
    with pytest.raises(SqlTranspileError):
        ensure_readonly_select("DROP TABLE buildings", source_dialect="mysql")

    with pytest.raises(SqlTranspileError):
        ensure_readonly_select("SELECT 1; DELETE FROM buildings;", source_dialect="mysql")


def test_transpile_postgres_rollup_grouping_sets_to_mysql_with_rollup() -> None:
    pg_sql = """
    WITH "q0" AS (
        SELECT "dept", "level", "enrollment" FROM "courses"
    )
    SELECT "dept", "level", SUM("enrollment") AS "total_enrollment"
    FROM "q0"
    GROUP BY GROUPING SETS (("dept", "level"), ("dept"), ())
    """
    mysql_sql = transpile_sql(pg_sql, source_dialect="postgres", target_dialect="mysql")
    assert "GROUPING SETS" not in mysql_sql.upper(), mysql_sql
    assert "WITH ROLLUP" in mysql_sql.upper(), mysql_sql


def test_transpile_postgres_arbitrary_grouping_sets_to_mysql_union_all() -> None:
    pg_sql = """
    WITH s0 AS (
        SELECT "dept", "level", "enrollment" FROM "courses"
    ),
    s1 AS (
        SELECT "dept", "level", SUM("enrollment") AS "total_enrollment"
        FROM s0
        GROUP BY GROUPING SETS (("dept", "level"), ("dept"))
    )
    SELECT "dept", "level", "total_enrollment"
    FROM s1
    ORDER BY "dept" ASC
    """
    mysql_sql = transpile_sql(pg_sql, source_dialect="postgres", target_dialect="mysql")
    assert "GROUPING SETS" not in mysql_sql.upper(), mysql_sql
    assert "UNION ALL" in mysql_sql.upper(), mysql_sql
    assert "NULL AS `level`" in mysql_sql, mysql_sql
    assert ", * FROM" not in mysql_sql.upper(), mysql_sql
    ensure_readonly_select(mysql_sql, source_dialect="mysql")


def test_transpile_postgres_window_nulls_ordering_and_frame_to_mysql() -> None:
    pg_sql = """
    WITH s0 AS (
        SELECT "dept", "course_id", "enrollment", "year", "term", "cnt" FROM "courses"
    )
    SELECT
        DENSE_RANK() OVER (PARTITION BY "dept" ORDER BY "enrollment" DESC NULLS LAST, "course_id" ASC NULLS LAST) AS "rnk",
        MIN("cnt") OVER (PARTITION BY "year" ORDER BY "term" ASC NULLS LAST ROWS BETWEEN 2 PRECEDING AND 1 FOLLOWING) AS "rolling_min"
    FROM s0
    """
    mysql_sql = transpile_sql(
        pg_sql,
        source_dialect="postgres",
        target_dialect="mysql",
        table_name_map={"courses": "COURSES"},
    )
    assert "NULLS LAST" not in mysql_sql.upper(), mysql_sql
    assert "IS NULL) IS NULL" not in mysql_sql.upper(), mysql_sql
    assert "(`term` IS NULL) ASC" in mysql_sql, mysql_sql
    assert "ROWS BETWEEN 2 PRECEDING AND 1 FOLLOWING" in mysql_sql.upper(), mysql_sql
    assert "FROM `COURSES`" in mysql_sql, mysql_sql
    assert "FROM s0" in mysql_sql, mysql_sql


def test_elides_redundant_bare_casts_on_physical_columns_while_preserving_semantic_casts() -> None:
    pg_sql = """
    WITH s0 AS (
        SELECT
            CAST(t0."AREA_SQFT" AS BIGINT) AS "area_sqft",
            CAST(t0."EXACT_BUDGET" AS NUMERIC) AS "exact_budget",
            CAST(t0."RAW_PRICE_STR" AS NUMERIC) AS "parsed_price",
            CAST(t0."DEPT_CODE" AS TEXT) AS "dept_code",
            CAST(t0."EXACT_BUDGET" AS DECIMAL(10, 2)) AS "rounded_budget"
        FROM "buildings" t0
    ),
    s1 AS (
        SELECT
            s0."dept_code",
            CAST(s0."area_sqft" AS DOUBLE PRECISION) AS "area_num",
            s0."exact_budget",
            s0."parsed_price",
            s0."rounded_budget"
        FROM s0
    )
    SELECT * FROM s1
    """
    col_types = {
        "buildings": {
            "area_sqft": "double",
            "exact_budget": "decimal",
            "raw_price_str": "varchar",
            "dept_code": "varchar",
        }
    }
    mysql_sql = transpile_sql(
        pg_sql,
        source_dialect="postgres",
        target_dialect="mysql",
        table_name_map={"buildings": "BUILDINGS"},
        column_type_map=col_types,
    )
    # 1. Redundant bare casts on already-numeric/string physical columns (and downstream CTE pass-throughs) are elided:
    assert "CAST(t0.`AREA_SQFT`" not in mysql_sql
    assert "CAST(s0.`area_sqft`" not in mysql_sql
    assert "CAST(t0.`DEPT_CODE`" not in mysql_sql
    assert "t0.`EXACT_BUDGET` AS `exact_budget`" in mysql_sql
    # 2. Meaningful string->numeric cast on VARCHAR column is preserved (with bare NUMERIC -> DOUBLE):
    assert "CAST(t0.`RAW_PRICE_STR` AS DOUBLE) AS `parsed_price`" in mysql_sql
    # 3. Explicit precision/scale DECIMAL(10, 2) cast is preserved:
    assert "CAST(t0.`EXACT_BUDGET` AS DECIMAL(10, 2)) AS `rounded_budget`" in mysql_sql


def test_transpile_postgres_aggregate_filter_where_to_mysql_case() -> None:
    pg_sql = """
    SELECT
        COUNT(*) FILTER (WHERE "design_units" >= 3) AS "design_cnt",
        COUNT(DISTINCT "course_id") FILTER (WHERE "design_units" >= 3) AS "distinct_design_cnt",
        AVG("total_units") FILTER (WHERE "dept" = 'Mathematics') AS "math_avg",
        VAR_POP("total_units") FILTER (WHERE "status" = 'Previous') AS "prev_var",
        SUM("total_units") FILTER (WHERE "is_reg" = 'Y') OVER (PARTITION BY "dept") AS "win_reg_units"
    FROM "subject_offered_summary"
    GROUP BY "dept"
    """
    mysql_sql = transpile_sql(
        pg_sql,
        source_dialect="postgres",
        target_dialect="mysql",
        table_name_map={"subject_offered_summary": "SUBJECT_OFFERED_SUMMARY"},
    )
    assert "FILTER" not in mysql_sql.upper(), mysql_sql
    assert "(WHERE " not in mysql_sql.upper(), mysql_sql
    assert "COUNT(CASE WHEN `design_units` >= 3 THEN 1 ELSE NULL END) AS `design_cnt`" in mysql_sql
    assert "COUNT(DISTINCT CASE WHEN `design_units` >= 3 THEN `course_id` ELSE NULL END) AS `distinct_design_cnt`" in mysql_sql
    assert "AVG(CASE WHEN `dept` = 'Mathematics' THEN `total_units` ELSE NULL END) AS `math_avg`" in mysql_sql
    assert "VAR_POP(CASE WHEN `status` = 'Previous' THEN `total_units` ELSE NULL END) AS `prev_var`" in mysql_sql
    assert "SUM(CASE WHEN `is_reg` = 'Y' THEN `total_units` ELSE NULL END) OVER (PARTITION BY `dept`) AS `win_reg_units`" in mysql_sql
    ensure_readonly_select(mysql_sql, source_dialect="mysql")



