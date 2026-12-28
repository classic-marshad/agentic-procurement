"""Read-only accounting inventory. Report stays in the Git-ignored instance folder."""
import json
from pathlib import Path
from app.erpnext.client import ERPNext


def inventory(api):
    report = {}
    for kind, columns, filters in (
        ("Company", ["name", "default_currency", "default_payable_account", "default_expense_account", "cost_center"], []),
        ("Account", ["name", "company", "account_currency", "account_type", "root_type"], [["is_group", "=", 0], ["disabled", "=", 0]]),
        ("Cost Center", ["name", "company"], [["is_group", "=", 0], ["disabled", "=", 0]]),
        ("Item", ["name", "stock_uom", "is_purchase_item"], [["is_stock_item", "=", 0], ["disabled", "=", 0]]),
        ("Accounting Dimension", ["name", "document_type", "fieldname", "disabled"], []),
    ):
        try:
            rows = api.request(kind, params={"fields": json.dumps(columns), "filters": json.dumps(filters),
                                           "limit_page_length": 501})
            report[kind] = {"records": rows[:500], "truncated": len(rows) > 500}
            if kind == "Company":
                report[kind]["unverified_fields"] = sorted(set(columns) - set(rows[0])) if rows else columns
        except Exception as exc:
            report[kind] = {"error": f"Read unavailable ({type(exc).__name__}); verify permissions or schema"}
    return report


if __name__ == "__main__":
    report = inventory(ERPNext())
    target = Path("instance/recovery-accounting-inventory.json")
    target.parent.mkdir(exist_ok=True)
    target.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    for kind, result in report.items():
        print(f"{kind}: {len(result.get('records', []))} records" if "records" in result else f"{kind}: read unavailable")
    companies = report.get("Company", {}).get("records", [])
    print("JOD companies:", sum(row.get("default_currency") == "JOD" for row in companies))
    print("Private configuration inventory saved in instance/recovery-accounting-inventory.json")
