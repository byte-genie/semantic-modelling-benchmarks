"""Database query execution (with threaded timeouts), read-only role provisioning, and CSV export."""

from __future__ import annotations

import csv
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_QUERY_TIMEOUT_S = 10.0
CONNECTION_TIMEOUT_S = 10


@dataclass(frozen=True)
class QueryExecutionResult:
    columns: list[str]
    rows: list[tuple[Any, ...]]
    elapsed_ms: float
    error: str | None = None
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.error is None and not self.timed_out


def _mysql_worker(sql: str, mysql_kwargs: dict[str, Any], holder: dict[str, Any]) -> None:
    import mysql.connector

    conn = None
    cursor = None
    try:
        # Pure-Python connector avoids C-extension segfaults if a timed-out query thread lingers.
        conn = mysql.connector.connect(
            **mysql_kwargs,
            connection_timeout=CONNECTION_TIMEOUT_S,
            use_pure=True,
        )
        cursor = conn.cursor()
        cursor.execute(sql)
        if cursor.description is None:
            holder["columns"] = []
            holder["rows"] = []
        else:
            holder["columns"] = [desc[0] for desc in cursor.description]
            holder["rows"] = [tuple(r) for r in cursor.fetchall()]
        holder["completed"] = True
    except Exception as exc:  # noqa: BLE001
        holder["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        for obj in (cursor, conn):
            if obj is not None:
                try:
                    obj.close()
                except Exception:  # noqa: BLE001
                    pass


def execute_mysql_query(
    sql: str,
    mysql_kwargs: dict[str, Any],
    *,
    timeout_s: float = DEFAULT_QUERY_TIMEOUT_S,
) -> QueryExecutionResult:
    """Execute a read-only SQL statement against MySQL with a strict wall-clock timeout."""
    holder: dict[str, Any] = {"columns": [], "rows": [], "error": None, "completed": False}
    started = time.perf_counter()
    worker = threading.Thread(target=_mysql_worker, args=(sql, mysql_kwargs, holder), daemon=True)
    worker.start()
    worker.join(timeout=timeout_s)
    elapsed_ms = (time.perf_counter() - started) * 1000.0

    if worker.is_alive():
        return QueryExecutionResult(
            columns=[],
            rows=[],
            elapsed_ms=elapsed_ms,
            error=f"Query timed out after {timeout_s:.1f}s",
            timed_out=True,
        )
    if holder["completed"]:
        return QueryExecutionResult(
            columns=holder["columns"],
            rows=holder["rows"],
            elapsed_ms=elapsed_ms,
        )
    return QueryExecutionResult(
        columns=[],
        rows=[],
        elapsed_ms=elapsed_ms,
        error=holder["error"] or "Unknown MySQL error",
    )


def _postgres_worker(sql: str, dsn: str, holder: dict[str, Any]) -> None:
    import psycopg2

    conn = None
    try:
        conn = psycopg2.connect(dsn, connect_timeout=CONNECTION_TIMEOUT_S)
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY;")
            cur.execute(sql)
            if cur.description is None:
                holder["columns"] = []
                holder["rows"] = []
            else:
                holder["columns"] = [desc[0] for desc in cur.description]
                holder["rows"] = [tuple(r) for r in cur.fetchall()]
        holder["completed"] = True
    except Exception as exc:  # noqa: BLE001
        holder["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass


def execute_postgres_query(
    sql: str,
    dsn: str,
    *,
    timeout_s: float = 30.0,
) -> QueryExecutionResult:
    """Execute a read-only SQL statement against PostgreSQL with a strict wall-clock timeout."""
    holder: dict[str, Any] = {"columns": [], "rows": [], "error": None, "completed": False}
    started = time.perf_counter()
    worker = threading.Thread(target=_postgres_worker, args=(sql, dsn, holder), daemon=True)
    worker.start()
    worker.join(timeout=timeout_s)
    elapsed_ms = (time.perf_counter() - started) * 1000.0

    if worker.is_alive():
        return QueryExecutionResult(
            columns=[],
            rows=[],
            elapsed_ms=elapsed_ms,
            error=f"Query timed out after {timeout_s:.1f}s",
            timed_out=True,
        )
    if holder["completed"]:
        return QueryExecutionResult(
            columns=holder["columns"],
            rows=holder["rows"],
            elapsed_ms=elapsed_ms,
        )
    return QueryExecutionResult(
        columns=[],
        rows=[],
        elapsed_ms=elapsed_ms,
        error=holder["error"] or "Unknown PostgreSQL error",
    )


def provision_mysql_readonly_user(
    admin_kwargs: dict[str, Any],
    *,
    reader_user: str,
    reader_password: str,
    databases: list[str],
) -> None:
    """Create or update a strict SELECT-only MySQL user scoped solely to target benchmark DBs."""
    import mysql.connector

    if not reader_user.replace("_", "").isalnum():
        raise ValueError(f"Unsafe MySQL username: {reader_user!r}")

    conn = mysql.connector.connect(**admin_kwargs, use_pure=True)
    try:
        cur = conn.cursor()
        cur.execute(f"CREATE USER IF NOT EXISTS '{reader_user}'@'%' IDENTIFIED BY %s;", (reader_password,))
        cur.execute(f"ALTER USER '{reader_user}'@'%' IDENTIFIED BY %s;", (reader_password,))
        for db_name in databases:
            safe_db = db_name.replace("`", "``")
            cur.execute(f"GRANT SELECT ON `{safe_db}`.* TO '{reader_user}'@'%';")
        cur.execute("FLUSH PRIVILEGES;")
        conn.commit()
    finally:
        conn.close()


def export_mysql_database_to_csvs(
    mysql_kwargs: dict[str, Any],
    output_dir: Path,
    *,
    force: bool = False,
) -> list[Path]:
    """Stream all base tables of a MySQL database to UTF-8 CSV files for ByteGenie dataset upload."""
    import mysql.connector

    output_dir.mkdir(parents=True, exist_ok=True)
    conn = mysql.connector.connect(**mysql_kwargs, use_pure=True)
    exported: list[Path] = []
    try:
        cur = conn.cursor()
        cur.execute("SHOW FULL TABLES WHERE Table_type = 'BASE TABLE';")
        tables = sorted(str(row[0]) for row in cur.fetchall())
        for table_name in tables:
            csv_path = output_dir / f"{table_name}.csv"
            if csv_path.exists() and csv_path.stat().st_size > 0 and not force:
                exported.append(csv_path)
                continue
            safe_tbl = table_name.replace("`", "``")
            cur.execute(f"SELECT * FROM `{safe_tbl}`;")
            headers = [desc[0] for desc in (cur.description or [])]
            with csv_path.open("w", encoding="utf-8", newline="") as fh:
                writer = csv.writer(fh)
                writer.writerow(headers)
                while True:
                    batch = cur.fetchmany(2000)
                    if not batch:
                        break
                    for row in batch:
                        writer.writerow(
                            [
                                "" if cell is None else (cell.decode("utf-8", errors="replace") if isinstance(cell, (bytes, bytearray)) else str(cell))
                                for cell in row
                            ]
                        )
            exported.append(csv_path)
    finally:
        conn.close()
    return exported


def provision_postgres_readonly_user(
    admin_dsn: str,
    *,
    reader_user: str,
    reader_password: str,
    db_name: str,
    schemas: list[str],
) -> None:
    """Create or update a strict SELECT-only PostgreSQL role with multi-schema search_path."""
    import psycopg2
    from psycopg2 import sql as pgsql

    if not reader_user.replace("_", "").isalnum():
        raise ValueError(f"Unsafe PostgreSQL username: {reader_user!r}")

    conn = psycopg2.connect(admin_dsn, connect_timeout=CONNECTION_TIMEOUT_S)
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s;", (reader_user,))
            if cur.fetchone() is None:
                cur.execute(
                    pgsql.SQL("CREATE ROLE {} LOGIN PASSWORD %s;").format(pgsql.Identifier(reader_user)),
                    (reader_password,),
                )
            else:
                cur.execute(
                    pgsql.SQL("ALTER ROLE {} WITH LOGIN PASSWORD %s;").format(pgsql.Identifier(reader_user)),
                    (reader_password,),
                )
            cur.execute(
                pgsql.SQL("GRANT CONNECT ON DATABASE {} TO {};").format(
                    pgsql.Identifier(db_name),
                    pgsql.Identifier(reader_user),
                )
            )
            search_path_list = ["public", *[s for s in schemas if s != "public"]]
            sp_sql = pgsql.SQL(", ").join(pgsql.Identifier(s) for s in search_path_list)
            cur.execute(
                pgsql.SQL("ALTER DATABASE {} SET search_path TO {};").format(
                    pgsql.Identifier(db_name),
                    sp_sql,
                )
            )
            cur.execute(
                pgsql.SQL("ALTER ROLE {} IN DATABASE {} SET search_path TO {};").format(
                    pgsql.Identifier(reader_user),
                    pgsql.Identifier(db_name),
                    sp_sql,
                )
            )
            for schema_name in search_path_list:
                cur.execute(
                    pgsql.SQL("GRANT USAGE ON SCHEMA {} TO {};").format(
                        pgsql.Identifier(schema_name),
                        pgsql.Identifier(reader_user),
                    )
                )
                cur.execute(
                    pgsql.SQL("GRANT SELECT ON ALL TABLES IN SCHEMA {} TO {};").format(
                        pgsql.Identifier(schema_name),
                        pgsql.Identifier(reader_user),
                    )
                )
    finally:
        conn.close()

