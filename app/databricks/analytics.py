"""Bounded, read-only analytics over the two procurement report views."""
from sqlglot import exp, parse
from sqlglot.errors import ParseError

from app.databricks.client import get_connection


CATALOG = "dbw_lakehouse_we_uat"
SCHEMA = "platinum"
VIEWS = {
    "vw_rpt_ap": (
        "po_number po_total_qty po_total_value po_total_value_JOD po_created_date "
        "supplier_name buyer_name year asn_qty grn_qty invoice_quantity invoice_value "
        "invoice_value_JOD tax_amount tax_amount_JOD apportioned_additional_charge "
        "apportioned_additional_charge_JOD AP_Value AP_Value_JOD paid_value paid_value_JOD "
        "Balance_Payable Balance_Payable_JOD OnAccountDebit OnAccountCredit OnAccountNet "
        "OnAccountDebitJOD OnAccountCreditJOD OnAccountNetJOD ExpenseInvoiceBP_General "
        "ExpenseInvoiceBP_General_JOD AdjustmentVoucherAmount DocType "
        "ExpenseInvoiceBP_ServicePO ExpenseInvoiceBP_ServicePO_JOD AdjustedDN AdjustedCN "
        "OpeningBalanceAdjustedDebit OpeningBalanceAdjustedCredit AdjustedDN_JOD "
        "AdjustedCN_JOD OpeningBalanceAdjustedDebit_JOD OpeningBalanceAdjustedCredit_JOD "
        "UnadjustedOpeningBalance Unadjusted_DN Unadjusted_CN Unadjusted_DN_JOD "
        "Unadjusted_CN_JOD"
    ).split(),
    "vw_rpt_purchase_report": (
        "supplier_name origin_country_name po_number po_sent_date po_year po_month season "
        "product_category product_group product_subcategory article_code article_name "
        "color_code size_code po_ordered_units po_unit_value po_total_value additional_charges "
        "additional_charges_JOD grn_number grn_date grn_count grn_unit_value "
        "grn_received_units grn_total_value foc_qty inhouse_site invoice_number invoice_date "
        "invoice_qty invoice_foc_qty gold_load_timestamp"
    ).split(),
}
DATASET_DESCRIPTION = " ".join(
    f"{CATALOG}.{SCHEMA}.{view} columns: {', '.join(columns)}."
    for view, columns in VIEWS.items()
)
SAFE_FUNCTIONS = {
    "ABS", "AVG", "CAST", "COALESCE", "CONCAT", "CONTAINS", "COUNT", "COUNT_IF",
    "CURRENT_DATE", "DATE_ADD", "DATE_SUB", "DATE_TRUNC", "DAY", "IF", "LENGTH",
    "LOWER", "MAX", "MIN", "MONTH", "NULLIF", "ROUND", "SAFE_DIVIDE", "SUBSTRING",
    "SUM", "TRIM", "TRY_CAST", "TRY_DIVIDE", "TS_OR_DS_TO_DATE", "UPPER", "YEAR",
}
MAX_ROWS = 50


def validate_select(statement: str) -> str:
    """Reject writes, other sources, unsafe functions and multi-statement SQL."""
    if not isinstance(statement, str) or not statement.strip() or len(statement) > 4000:
        raise ValueError("Provide one SELECT query of at most 4,000 characters.")
    try:
        statements = parse(statement, read="databricks")
    except ParseError as exc:
        raise ValueError("The query is not valid Databricks SELECT syntax.") from exc
    if len(statements) != 1 or not isinstance(statements[0], exp.Select):
        raise ValueError("Only one SELECT query is allowed.")
    tree = statements[0]
    for node in tree.walk():
        if isinstance(node, (exp.DDL, exp.DML, exp.Command, exp.Into, exp.Parameter, exp.Placeholder)):
            raise ValueError("Only read-only SELECT expressions are allowed.")
        if isinstance(node, exp.With) and node.args.get("recursive"):
            raise ValueError("Recursive queries are not available.")
        if isinstance(node, exp.Func) and node.sql_name().upper() not in SAFE_FUNCTIONS:
            raise ValueError("This query uses a function outside the read-only allowlist.")
    ctes = {cte.alias.lower() for cte in tree.find_all(exp.CTE)}
    tables = list(tree.find_all(exp.Table))
    if not tables:
        raise ValueError("Select from one of the approved procurement views.")
    for table in tables:
        approved = (table.catalog.lower() == CATALOG and table.db.lower() == SCHEMA
                    and table.name.lower() in VIEWS)
        cte = not table.catalog and not table.db and table.name.lower() in ctes
        if not (approved or cte):
            raise ValueError("Queries may read only the two approved procurement views.")
    return statement.strip().rstrip(";")


def select_rows(statement: str) -> tuple[list[str], list[list]]:
    safe = validate_select(statement)
    bounded = f"SELECT * FROM ({safe}) AS procurement_result LIMIT {MAX_ROWS}"
    with get_connection() as connection, connection.cursor() as cursor:
        cursor.execute(bounded)
        columns = [column[0] for column in cursor.description]
        rows = [[str(value)[:500] if value is not None else "" for value in row]
                for row in cursor.fetchall()]
    return columns, rows
