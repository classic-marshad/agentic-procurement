"""Databricks evidence on local POC purchase returns."""
from decimal import Decimal

LABELS = {
    "po_number": "PO number",
    "supplier_name": "Source supplier",
    "buyer_name": "Buyer",
    "po_total_qty": "PO quantity",
    "po_total_value": "PO value (source)",
    "grn_qty": "Received quantity (GRN)",
    "invoice_value": "Invoice value (source)",
    "invoice_quantity": "Invoice quantity",
    "overbilled_value": "Invoice minus PO (source)",
    "overbilling_pct": "Overbilling (% of PO JOD)",
    "overbilled_JOD": "Overbilled (JOD)",
    "debit_note_already_raised_JOD": "Already raised (JOD)",
    "net_potential_recovery_JOD": "Net potential recovery (JOD)",
}


def key(field):
    return "custom_dbx_" + field.lower()


def definitions():
    fields = []

    def add(name, kind, label, **options):
        after = fields[-1]["fieldname"] if fields else "bill_date"
        fields.append(dict(fieldname=key(name), label=label, fieldtype=kind,
                           insert_after=after, no_copy=1, **options))

    add("section", "Section Break", "Databricks overbilling",
        depends_on="eval:doc.is_return && doc.custom_dbx_po_number")
    for i, (name, label) in enumerate(LABELS.items()):
        if i in (4, 9):
            add("column_" + str(i), "Column Break", "")
        if i < 3:
            add(name, "Data", label, read_only=1)
        else:
            add(name, "Percent" if name == "overbilling_pct" else "Float",
                label, read_only=1, precision="6" if name.endswith(("qty", "quantity")) else "2")
    return fields


def values(evidence):
    return {key(k): evidence[k] for k in LABELS}


def matches(doc, evidence):
    for i, name in enumerate(LABELS):
        actual = doc.get(key(name))
        if actual is None:
            return False
        if i < 3:
            if actual != evidence[name]:
                return False
        elif Decimal(str(actual)) != Decimal(evidence[name]):
            return False
    return True


if __name__ == "__main__":
    import json
    import subprocess

    options = {"custom_fields": {"Purchase Invoice": definitions()}, "update": 0}
    subprocess.run(["docker", "exec", "frappe_docker-backend-1", "bench", "--site", "frontend",
                    "execute", "frappe.custom.doctype.custom_field.custom_field.create_custom_fields",
                    "--kwargs", json.dumps(options)], check=True)
