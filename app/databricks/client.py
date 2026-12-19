from databricks import sql
from app.config import get_databricks_config
from app.databricks.queries import OVERBILLING_SQL, SUPPLIER_SQL
from langchain_core.tools import tool


def get_connection():

    config = get_databricks_config()

    connection = sql.connect(
        server_hostname=config["server_hostname"],
        http_path=config["http_path"],
        access_token=config["access_token"],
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
def get_overbilling_cases(po_number: str | None = None, limit: int = 5) -> list[dict]:
    """
    Retrieve supplier overbilling cases from Databricks.

    Optionally filter by purchase order number.
    Returns potential recovery amounts in JOD.
    """

    return query(OVERBILLING_SQL, {"po_number": po_number or "", "limit": limit})


@tool
def supplier_summary() -> list[dict]:
    """List suppliers with potential recovery across all qualifying CF25 rows."""
    return query(SUPPLIER_SQL, {"po_number": ""})


def query(statement, params):
    with get_connection() as connection, connection.cursor() as cursor:
        cursor.execute(statement, params)
        columns = [column[0] for column in cursor.description]
        return [dict(zip(columns, row)) for row in cursor.fetchall()]
