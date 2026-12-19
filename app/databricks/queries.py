_CASES = """
WITH base AS (
    SELECT
        po_number,
        supplier_name,
        buyer_name,
        po_total_qty,
        po_total_value,
        grn_qty,
        invoice_value,
        invoice_quantity,
        try_divide(invoice_value_JOD, invoice_value) AS fx_to_jod,
        AdjustedDN_JOD
    FROM dbw_lakehouse_we_uat.platinum.vw_rpt_ap
    WHERE UPPER(po_number) LIKE 'CF25%'
      AND po_total_qty > 0
      AND po_total_value > 0
      AND po_total_qty = grn_qty
      AND grn_qty = invoice_quantity
      AND invoice_value > po_total_value * 1.01
      AND (:po_number = '' OR po_number = :po_number)
)
SELECT
    po_number,
    supplier_name,
    buyer_name,
    po_total_qty,
    ROUND(po_total_value, 2) AS po_total_value,
    grn_qty,
    ROUND(invoice_value, 2) AS invoice_value,
    invoice_quantity,
    ROUND(invoice_value - po_total_value, 2) AS overbilled_value,
    ROUND((invoice_value / po_total_value - 1) * 100, 2) AS overbilling_pct,
    ROUND((invoice_value - po_total_value) * fx_to_jod, 2) AS overbilled_JOD,
    ROUND(AdjustedDN_JOD, 2) AS debit_note_already_raised_JOD,
    ROUND(
        (invoice_value - po_total_value) * fx_to_jod
        - AdjustedDN_JOD, 2
    ) AS net_potential_recovery_JOD
FROM base
WHERE (invoice_value - po_total_value) * fx_to_jod
      - AdjustedDN_JOD > 0
"""

OVERBILLING_SQL = _CASES + """
ORDER BY net_potential_recovery_JOD DESC
LIMIT :limit
"""

SUPPLIER_SQL = f"""
SELECT supplier_name, COUNT(DISTINCT po_number) AS orders,
       ROUND(SUM(net_potential_recovery_JOD), 2) AS recovery
FROM ({_CASES}) AS candidates
GROUP BY supplier_name
ORDER BY recovery DESC, supplier_name
"""
