import json
import os
import re
from decimal import Decimal
from html import unescape
from urllib.parse import quote, urlsplit

import requests
from dotenv import load_dotenv

from app.ledgermind import flags


class ERPNext:
    def __init__(self):
        load_dotenv()
        self.base = os.environ["ERPNEXT_BASE_URL"].rstrip("/")
        parsed = urlsplit(self.base)
        if parsed.scheme != "https" and parsed.hostname not in (
            "localhost",
            "127.0.0.1",
            "::1",
        ):
            raise ValueError("Remote ERPNext connections require HTTPS")
        self.session = requests.Session()
        self.transport = self.base
        if parsed.hostname == "localhost" and parsed.scheme == "http":
            self.transport = self.base.replace(
                "http://localhost", "http://127.0.0.1", 1
            )
            self.session.headers["Host"] = parsed.netloc
        self.session.headers["Authorization"] = (
            f"token {os.environ['ERPNEXT_API_KEY']}:{os.environ['ERPNEXT_API_SECRET']}"
        )

    def request(self, path, **kwargs):
        method = "POST" if "json" in kwargs else "GET"
        response = self.session.request(
            method,
            f"{self.transport}/api/resource/{path}",
            timeout=15,
            allow_redirects=False,
            **kwargs,
        )
        if not 200 <= response.status_code < 300:
            detail = ""
            if response.status_code == 417:
                try:
                    data = response.json()
                    messages = json.loads(data.get("_server_messages", "[]"))
                    detail = next(
                        (
                            item.get("message", "")
                            for item in messages
                            if isinstance(item, dict) and item.get("message")
                        ),
                        "",
                    )
                    detail = detail or data.get("message", "")
                except (ValueError, TypeError, AttributeError):
                    pass
            detail = re.sub(
                r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", str(detail)))
            ).strip()[:240]
            suffix = f": {detail}" if detail else ""
            raise RuntimeError(
                f"ERPNext {method} failed (HTTP {response.status_code}){suffix}"
            )
        return response.json(parse_float=Decimal)["data"]

    def submit_purchase_return(self, doc, *, authorized=False):
        """Low-level transport only; caller must verify posting configuration.

        Never retry this request automatically. Read back the same document
        to reconcile any uncertain outcome.
        """
        if (
            authorized is not True
            or os.getenv("ERPNEXT_LOCAL_POC") != "1"
            or flags.get("LEDGERMIND_AUTO_SUBMIT") != "1"
            or urlsplit(self.base).hostname not in ("localhost", "127.0.0.1", "::1")
        ):
            raise ValueError("Local automatic submission is not authorized.")
        if (
            doc.get("doctype") != "Purchase Invoice"
            or not doc.get("name")
            or doc.get("docstatus") != 0
            or doc.get("is_return") != 1
            or doc.get("update_stock") != 0
            or doc.get("return_against")
            or "DO NOT SUBMIT" in str(doc.get("remarks", "")).upper()
        ):
            raise ValueError(
                "Only posting-compatible standalone return drafts may be submitted."
            )
        # Frappe accepts a JSON string for doc. Keep Decimal values as exact
        # JSON numeric tokens, rather than converting them to binary floats.
        payload = _document_json(doc)
        response = self.session.request(
            "POST",
            f"{self.transport}/api/method/frappe.client.submit",
            json={"doc": payload},
            timeout=30,
            allow_redirects=False,
        )
        if not 200 <= response.status_code < 300:
            raise RuntimeError(
                f"ERPNext submission failed (HTTP {response.status_code}); reconcile document status."
            )
        return response.json(parse_float=Decimal)["message"]

    def invoice(self, name):
        return self.request("Purchase Invoice/" + quote(name, safe=""))

    def supplier_id(self, supplier_name):
        rows = self.request(
            "Supplier",
            params={
                "filters": json.dumps([["supplier_name", "=", supplier_name]]),
                "fields": '["name","supplier_name","disabled"]',
                "limit_page_length": 2,
            },
        )
        if not rows:
            return None
        if (
            len(rows) != 1
            or rows[0]["supplier_name"].strip().casefold() != supplier_name.casefold()
        ):
            raise ValueError(
                "ERPNext supplier match is ambiguous. Check the supplier master."
            )
        if rows[0]["disabled"]:
            raise ValueError("ERPNext supplier is disabled. Draft blocked.")
        return rows[0]["name"]

    def create_supplier(self, supplier_name):
        supplier = self.request(
            "Supplier",
            json={
                "doctype": "Supplier",
                "supplier_name": supplier_name,
                "supplier_type": "Company",
            },
        )
        if self.supplier_id(supplier_name) != supplier["name"]:
            raise RuntimeError(
                "ERPNext supplier could not be verified. No draft created."
            )
        return supplier["name"]

    def poc_setup(self, company, payable, item):
        """Verify the local POC references before any supplier or draft write."""
        checks = (
            (
                "Company",
                [["name", "=", company]],
                '["name"]',
                f"Draft company {company} is unavailable. Ask an administrator to check the company setting.",
            ),
            (
                "Account",
                [
                    ["name", "=", payable],
                    ["company", "=", company],
                    ["account_currency", "=", "JOD"],
                    ["account_type", "=", "Payable"],
                    ["is_group", "=", 0],
                ],
                '["name"]',
                f"ERPNext POC JOD payable account {payable} is missing for {company}.",
            ),
            (
                "Item",
                [["name", "=", item]],
                '["name"]',
                f"ERPNext POC item {item} is missing.",
            ),
        )
        for kind, filters, columns, error in checks:
            rows = self.request(
                kind,
                params={
                    "filters": json.dumps(filters),
                    "fields": columns,
                    "limit_page_length": 1,
                },
            )
            if not rows:
                raise ValueError(error)

    def invoices_for_po(self, po):
        """Filter on invoice lines, even when the PO predates the recent list."""
        filters = [
            ["Purchase Invoice Item", "purchase_order", "=", po],
            ["docstatus", "=", 1],
            ["is_return", "=", 0],
        ]
        rows = self.request(
            "Purchase Invoice",
            params={
                "filters": json.dumps(filters),
                "fields": '["name"]',
                "order_by": "name asc",
                "limit_page_length": 21,
            },
        )
        if len(rows) >= 21:
            raise ValueError(
                "Too many linked rows. Review a specific ERPNext invoice ID."
            )
        return list(dict.fromkeys(row["name"] for row in rows))

    def has_active_source_po(self, po):
        """Find an exact active PO or invoice carrying the warehouse PO ID."""
        for kind, filters in (
            ("Purchase Order", [["name", "=", po], ["docstatus", "!=", 2]]),
            (
                "Purchase Invoice",
                [["custom_dbx_po_number", "=", po], ["docstatus", "!=", 2]],
            ),
        ):
            if self.request(
                kind,
                params={
                    "filters": json.dumps(filters),
                    "fields": '["name"]',
                    "limit_page_length": 1,
                },
            ):
                return True
        return False

    def recent(self, kind, limit=20):
        if kind not in (
            "Purchase Invoice",
            "Debit Note",
            "Purchase Order",
            "Purchase Receipt",
        ):
            raise ValueError("Unsupported document type")
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("ERPNext list size must be between 1 and 50")
        filters = [["docstatus", "!=", 2]]
        resource = kind
        if kind in ("Purchase Invoice", "Debit Note"):
            resource = "Purchase Invoice"
            filters.append(["is_return", "=", int(kind == "Debit Note")])
        return self.request(
            resource,
            params={
                "filters": json.dumps(filters),
                "fields": json.dumps(
                    [
                        "name",
                        "supplier",
                        "supplier_name",
                        "status",
                        "currency",
                        "grand_total",
                    ]
                ),
                "order_by": "modified desc",
                "limit_page_length": limit,
            },
        )

    def source(self, kind, name):
        if kind not in ("Purchase Order", "Purchase Receipt") or not name:
            raise ValueError("Missing PO or receipt reference")
        return self.request(kind + "/" + quote(name, safe=""))

    def adjustments(self, name):
        filters = [
            ["return_against", "=", name],
            ["is_return", "=", 1],
            ["docstatus", "!=", 2],
        ]
        return self.request(
            "Purchase Invoice",
            params={
                "filters": json.dumps(filters),
                "fields": '["name","docstatus"]',
                "limit_page_length": 2,
            },
        )

    def link(self, name):
        return f"{self.base}/app/purchase-invoice/{quote(name, safe='')}"


def _document_json(value):
    """Serialize JSON-compatible ERPNext data without rounding Decimal."""
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("Non-finite decimal in ERPNext document.")
        return str(value)
    if isinstance(value, dict):
        if any(not isinstance(key, str) for key in value):
            raise TypeError("ERPNext document keys must be strings.")
        return (
            "{"
            + ",".join(
                json.dumps(k) + ":" + _document_json(v) for k, v in value.items()
            )
            + "}"
        )
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(_document_json(v) for v in value) + "]"
    return json.dumps(value, allow_nan=False)
