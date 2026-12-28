_CASES = """
WITH base AS (
    SELECT
        po_number,
        supplier_name,
        buyer_name,
        po_total_qty,
        po_total_value,
        po_total_value_JOD,
        grn_qty,
        invoice_value,
        invoice_value_JOD,
        invoice_quantity,
        paid_value_JOD,
        AP_Value_JOD,
        Balance_Payable_JOD,
        COALESCE(paid_value_JOD, 0) + COALESCE(AP_Value_JOD, 0) AS overbilled_JOD,
        COALESCE(AdjustedDN_JOD, 0) AS dn_JOD
    FROM dbw_lakehouse_we_uat.platinum.vw_rpt_ap
    WHERE UPPER(po_number) LIKE 'CF25%'
      AND po_total_qty > 0
      AND po_total_value > 0
      AND po_total_qty = grn_qty
      AND grn_qty = invoice_quantity
      AND (NULLIF(TRIM(:po_number), '') IS NULL OR po_number = :po_number)
      AND contains(lower(supplier_name), lower(:supplier))
)
SELECT
    po_number,
    supplier_name,
    buyer_name,
    po_total_qty,
    ROUND(po_total_value, 2) AS po_total_value,
    ROUND(po_total_value_JOD, 2) AS po_total_value_JOD,
    grn_qty,
    ROUND(invoice_value, 2) AS invoice_value,
    ROUND(invoice_value_JOD, 2) AS invoice_value_JOD,
    invoice_quantity,
    ROUND(invoice_value - po_total_value, 2) AS overbilled_value,
    ROUND(100 * try_divide(overbilled_JOD, po_total_value_JOD), 2) AS overbilling_pct,
    ROUND(AP_Value_JOD, 2) AS AP_Value_JOD,
    ROUND(paid_value_JOD, 2) AS paid_value_JOD,
    ROUND(overbilled_JOD, 2) AS overbilled_JOD,
    ROUND(dn_JOD, 2) AS debit_note_already_raised_JOD,
    ROUND(overbilled_JOD - dn_JOD, 2) AS net_potential_recovery_JOD,
    ROUND(Balance_Payable_JOD, 2) AS balance_payable_JOD
FROM base
WHERE overbilled_JOD - dn_JOD > 0
"""

OVERBILLING_SQL = _CASES + """
ORDER BY net_potential_recovery_JOD DESC, po_number, supplier_name
LIMIT :limit OFFSET :offset_rows
"""

SUPPLIER_SQL = f"""
SELECT supplier_name, COUNT(DISTINCT po_number) AS orders,
       ROUND(SUM(net_potential_recovery_JOD), 2) AS recovery
FROM ({_CASES}) AS candidates
GROUP BY supplier_name
ORDER BY recovery DESC, supplier_name
LIMIT :limit
"""

PERCENTAGE_PO_SQL = f"""
SELECT po_number, supplier_name, overbilling_pct, net_potential_recovery_JOD,
       po_total_value_JOD, invoice_value_JOD, AP_Value_JOD, paid_value_JOD
FROM ({_CASES}) AS cases
WHERE overbilling_pct >= :min_percent
  AND (overbilling_pct < :max_percent OR (:include_max = 1 AND overbilling_pct = :max_percent))
ORDER BY net_potential_recovery_JOD DESC, po_number
LIMIT :limit
"""

PERCENTAGE_SUPPLIER_SQL = f"""
SELECT supplier_name, COUNT(DISTINCT po_number) AS orders,
       ROUND(SUM(net_potential_recovery_JOD), 2) AS recovery_JOD
FROM ({_CASES}) AS cases
WHERE overbilling_pct >= :min_percent
  AND (overbilling_pct < :max_percent OR (:include_max = 1 AND overbilling_pct = :max_percent))
GROUP BY supplier_name
ORDER BY recovery_JOD DESC, supplier_name
LIMIT :limit
"""

DETAIL_SQL = f"""
WITH cases AS ({_CASES}),
lines AS (
    SELECT p.*, COUNT(*) OVER (PARTITION BY p.po_number) AS line_count
    FROM dbw_lakehouse_we_uat.platinum.vw_rpt_purchase_report p
    WHERE p.po_number IN (SELECT po_number FROM cases)
)
SELECT c.po_number, c.supplier_name, p.invoice_number, p.grn_number, p.article_code,
       c.po_total_qty, c.grn_qty, c.invoice_quantity, p.po_unit_value,
       CASE WHEN p.line_count = 1 AND p.supplier_name = c.supplier_name
                 AND p.invoice_qty = c.invoice_quantity AND p.grn_received_units = c.grn_qty
                 AND p.po_ordered_units = c.po_total_qty AND p.po_total_value = c.po_total_value
                 AND p.invoice_number IS NOT NULL AND p.grn_number IS NOT NULL
                 AND p.po_unit_value * c.po_total_qty = c.po_total_value
            THEN round(c.invoice_value / c.invoice_quantity, 6) END AS derived_invoice_rate,
       c.overbilled_value, c.debit_note_already_raised_JOD, c.net_potential_recovery_JOD
FROM cases c LEFT JOIN lines p ON c.po_number = p.po_number
WHERE :invoice = '' OR p.invoice_number = :invoice
QUALIFY (NULLIF(TRIM(:po_number), '') IS NOT NULL OR :invoice <> '' OR
         (derived_invoice_rate > po_unit_value AND debit_note_already_raised_JOD = 0
          AND count(*) OVER (PARTITION BY c.po_number) = 1))
ORDER BY c.net_potential_recovery_JOD DESC
LIMIT :limit
"""
