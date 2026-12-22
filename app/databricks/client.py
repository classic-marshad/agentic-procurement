from databricks import sql
from app.config import get_databricks_config
from app.databricks.queries import (OVERBILLING_SQL, SUPPLIER_SQL, DETAIL_SQL,
                                     PERCENTAGE_PO_SQL, PERCENTAGE_SUPPLIER_SQL)
from langchain_core.tools import tool
from threading import Lock
from time import monotonic


_top_cases = {}
_top_lock = Lock()
_top_ttl_seconds = 30


def get_connection():

    config = get_databricks_config()

    connection = sql.connect(
        server_hostname=config["server_hostname"],
        http_path=config["http_path"],
        access_token=config["access_token"],
        _socket_timeout=60,
        _retry_stop_after_attempts_count=2,
        _retry_stop_after_attempts_duration=120.0,
    )

    return connection


def test_connection():

    connection = get_connection()

    try:
        with connection.cursor() as cursor:

            cursor.execute("""
                SELECT
                    current_user(),
                    current_catalog(),
                    current_schema()
            """)

            result = cursor.fetchone()

            return {
                "success": True,
                "user": result[0],
                "catalog": result[1],
                "schema": result[2],
            }

    finally:
        connection.close()


def test_overbilling_table_access():

    connection = get_connection()

    try:
        with connection.cursor() as cursor:

            cursor.execute("""
                SELECT *
                FROM dbw_lakehouse_we_uat.platinum.vw_rpt_ap
                LIMIT 1
            """)

            result = cursor.fetchone()

            return {"success": True, "sample_row": result}

    finally:
        connection.close()


@tool
def get_overbilling_cases(po_number: str | None = None, limit: int = 5, supplier: str = "",
                          offset_rows: int = 0) -> list[dict]:
    """
    Retrieve supplier overbilling cases from Databricks.

    Optionally filter by purchase order number.
    Returns potential recovery amounts in JOD.
    """

    cache_key = limit if not po_number and not supplier and offset_rows == 0 else None
    if cache_key is not None:
        with _top_lock:
            cached = _top_cases.get(cache_key)
            if cached and cached[0] > monotonic():
                return [row.copy() for row in cached[1]]
    rows = query(OVERBILLING_SQL, {"po_number": po_number or None, "limit": limit,
                                   "supplier": supplier, "offset_rows": offset_rows})
    if cache_key is not None and rows:
        with _top_lock:
            _top_cases[cache_key] = monotonic() + _top_ttl_seconds, [row.copy() for row in rows]
    return rows


@tool
def supplier_summary(supplier: str = "", limit: int = 20) -> list[dict]:
    """List suppliers with potential recovery across all qualifying CF25 rows."""
    return query(SUPPLIER_SQL, {"po_number": None, "supplier": supplier, "limit": limit})


def percentage_cases(min_percent: float, max_percent: float, include_max: bool,
                     group_by: str, limit: int = 5) -> list[dict]:
    """Read standard CF25 cases, applying percentage bounds before supplier grouping."""
    if (group_by not in ("po", "supplier") or type(include_max) is not bool
            or type(limit) is not int or not 1 <= limit <= 50
            or type(min_percent) not in (int, float) or type(max_percent) not in (int, float)
            or not -100 <= min_percent <= max_percent <= 100000):
        raise ValueError("Invalid overbilling percentage range.")
    sql = PERCENTAGE_PO_SQL if group_by == "po" else PERCENTAGE_SUPPLIER_SQL
    return query(sql, {"po_number": None, "supplier": "", "min_percent": min_percent,
                       "max_percent": max_percent, "include_max": int(include_max), "limit": limit})


@tool
def invoice_details(document: str, limit: int = 20) -> list[dict]:
    """Read AP and purchase report evidence for a CF25 PO or invoice."""
    po = document.upper().startswith("CF25")
    return query(DETAIL_SQL, {"po_number": document if po else None,
                              "invoice": "" if po else document, "supplier": "", "limit": limit})


def query(statement, params):
    with get_connection() as connection, connection.cursor() as cursor:
        cursor.execute(statement, params)
        columns = [column[0] for column in cursor.description]
        return [dict(zip(columns, row)) for row in cursor.fetchall()]
