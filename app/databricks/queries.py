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
      AND ROUND(invoice_value, 2) > ROUND(po_total_value, 2)
      AND ROUND(invoice_value_JOD, 2) > ROUND(po_total_value_JOD, 2)
      -- The AP view currently reports grn_qty = 0 for CF25 rows. Verify
      -- receipt quantity from the purchase report during reconciliation.
      AND po_total_qty = invoice_quantity
      AND (:po_number IS NULL OR po_number = :po_number)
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
raw AS (
 SELECT p.*, upper(trim(p.supplier_name)) AS supplier_key,
        try_cast(p.po_ordered_units AS DECIMAL(28,6)) AS ordered,
        try_cast(p.invoice_qty AS DECIMAL(28,6)) AS invoiced,
        try_cast(p.grn_received_units AS DECIMAL(28,6)) AS received,
        try_cast(p.po_total_value AS DECIMAL(28,6)) AS line_value,
        try_cast(p.po_unit_value AS DECIMAL(28,6)) AS unit_price,
        count(*) OVER (PARTITION BY p.po_number, upper(trim(p.supplier_name)),
          p.article_code,p.color_code,p.size_code,p.invoice_number,p.grn_number) AS grain_count
 FROM dbw_lakehouse_we_uat.platinum.vw_rpt_purchase_report p
 WHERE p.po_number IN (SELECT po_number FROM cases)
),
pairs AS (
 SELECT po_number, invoice_number, count(DISTINCT grn_number) AS grns_per_invoice
 FROM raw GROUP BY po_number,invoice_number
),
reverse_pairs AS (
 SELECT po_number, grn_number, count(DISTINCT invoice_number) AS invoices_per_grn
 FROM raw GROUP BY po_number,grn_number
),
evidence AS (
 SELECT r.po_number, count(*) AS evidence_rows,
 count(DISTINCT supplier_key) AS supplier_count, min(supplier_key) AS supplier_key,
 sort_array(collect_set(r.supplier_name)) AS source_supplier_names,
 concat_ws('; ',sort_array(collect_set(r.invoice_number))) AS invoice_number,
 concat_ws('; ',sort_array(collect_set(r.grn_number))) AS grn_number,
 concat_ws('; ',sort_array(collect_set(r.article_code))) AS article_code,
 sort_array(collect_set(r.invoice_number)) AS invoice_references,
 sum(ordered) AS ordered, sum(invoiced) AS invoiced, sum(received) AS received,
 sum(line_value) AS total_value,
 max(grain_count) AS max_grain_count,
 max(p.grns_per_invoice) AS grns_per_invoice, max(g.invoices_per_grn) AS invoices_per_grn,
 sum(CASE WHEN supplier_key IS NULL OR supplier_key='' OR r.invoice_number IS NULL
 OR trim(r.invoice_number)='' OR r.grn_number IS NULL OR trim(r.grn_number)=''
 OR r.article_code IS NULL OR trim(r.article_code)='' THEN 1 ELSE 0 END) AS missing_refs,
 sum(CASE WHEN ordered IS NULL OR invoiced IS NULL OR received IS NULL OR unit_price IS NULL
 OR line_value IS NULL OR ordered<=0 OR invoiced<=0 OR received<=0 OR unit_price<=0 OR line_value<=0
 THEN 1 ELSE 0 END) AS invalid_values,
 sum(CASE WHEN round(unit_price*ordered,2) != round(line_value,2) THEN 1 ELSE 0 END) AS invalid_line_value,
 collect_list(named_struct('supplier',r.supplier_name,'article',r.article_code,'color',r.color_code,
 'size',r.size_code,'invoice',r.invoice_number,'grn',r.grn_number,'ordered',ordered,
 'invoiced',invoiced,'received',received,'po_value',line_value,'unit_price',unit_price)) AS purchase_evidence
 FROM raw r JOIN pairs p ON r.po_number=p.po_number AND r.invoice_number <=> p.invoice_number
 JOIN reverse_pairs g ON r.po_number=g.po_number AND r.grn_number <=> g.grn_number
 GROUP BY r.po_number
),
checked AS (
 SELECT c.*, e.invoice_number,e.grn_number,e.article_code,e.invoice_references,
 e.source_supplier_names,e.purchase_evidence,e.evidence_rows,e.received AS verified_grn_qty,
 round(try_divide(e.total_value,e.ordered),6) AS po_unit_value,
 CASE
 WHEN count(*) OVER(PARTITION BY c.po_number) != 1 THEN 'Multiple AP candidate rows for this PO'
 WHEN e.po_number IS NULL THEN 'Missing purchase-report evidence'
 WHEN e.supplier_count != 1 OR e.supplier_key != upper(trim(c.supplier_name)) THEN 'Supplier evidence conflicts'
 WHEN e.missing_refs>0 THEN 'Missing invoice, GRN, article or supplier reference'
 WHEN e.max_grain_count>1 THEN 'Duplicate or conflicting purchase-report grain'
 WHEN e.grns_per_invoice>1 OR e.invoices_per_grn>1 THEN 'Ambiguous invoice and GRN association'
 WHEN e.invalid_values>0 THEN 'Invalid purchase-report numeric values'
 WHEN e.invalid_line_value>0 THEN 'Purchase line quantity and unit value do not reconcile'
 WHEN e.ordered != try_cast(c.po_total_qty AS DECIMAL(28,6)) THEN 'Ordered quantity total differs from AP'
 WHEN e.invoiced != try_cast(c.invoice_quantity AS DECIMAL(28,6)) THEN 'Invoice quantity total differs from AP'
 WHEN e.received != try_cast(c.invoice_quantity AS DECIMAL(28,6)) THEN 'Received quantity total differs from AP'
 WHEN round(e.total_value,2) != round(try_cast(c.po_total_value AS DECIMAL(28,6)),2) THEN 'PO value total differs from AP'
 WHEN c.debit_note_already_raised_JOD != 0 THEN 'Prior debit-note recovery requires explicit allocation'
 WHEN c.net_potential_recovery_JOD <= 0 OR c.invoice_value <= c.po_total_value
 OR c.invoice_value_JOD <= c.po_total_value_JOD THEN 'No positive verified overbilling'
 ELSE '' END AS reconciliation_reason
 FROM cases c LEFT JOIN evidence e ON c.po_number=e.po_number
)
SELECT po_number,supplier_name,invoice_number,grn_number,article_code,po_total_qty,grn_qty,
 invoice_quantity,verified_grn_qty,po_unit_value,
 CASE WHEN reconciliation_reason='' THEN round(try_divide(
 try_cast(invoice_value AS DECIMAL(28,6)),try_cast(invoice_quantity AS DECIMAL(28,6))),6)
 END AS derived_invoice_rate,
 overbilled_value,debit_note_already_raised_JOD,net_potential_recovery_JOD,
 reconciliation_reason,source_supplier_names,purchase_evidence,evidence_rows,
 (reconciliation_reason='') AS reconciliation_valid
FROM checked
WHERE (:invoice='' OR array_contains(invoice_references,:invoice))
 AND (:po_number IS NOT NULL OR :invoice<>'' OR reconciliation_reason='')
ORDER BY net_potential_recovery_JOD DESC,po_number
LIMIT :limit
"""
