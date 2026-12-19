from decimal import Decimal
from threading import Lock


_draft_lock = Lock()


def require(condition, message):
    if not condition:
        raise ValueError(message)


def investigate(api, name):
    case = compare_prices(api, name)
    require(not api.adjustments(name), "Existing debit note found. No new draft allowed.")
    return case


def compare_prices(api, name):
    """Explain a historical variance even when an adjustment already exists."""
    invoice = api.invoice(name)
    require(invoice["name"] == name and not invoice["is_return"], "Invalid source invoice")
    require(len(invoice["items"]) == 1, "Demo requires one invoice line")
    item = invoice["items"][0]
    po = api.source("Purchase Order", item["purchase_order"])
    receipt = api.source("Purchase Receipt", item["purchase_receipt"])
    for doc in (invoice, po, receipt):
        require(doc["docstatus"] == 1 and len(doc["items"]) == 1,
                "Expected submitted single-line documents")
        for key in ("supplier", "company", "currency"):
            require(doc[key] and doc[key] == invoice[key], f"Mismatched {key}")
        row = doc["items"][0]
        for key in ("item_code", "qty", "uom", "conversion_factor"):
            require(row[key] and row[key] == item[key], f"Mismatched {key}")

    ordered, received = po["items"][0], receipt["items"][0]
    require(received["purchase_order"] == po["name"] == item["purchase_order"]
            and item["purchase_receipt"] == receipt["name"]
            and item["po_detail"] == ordered["name"]
            and item["pr_detail"] == received["name"], "Source links do not match")
    qty, price, billed = map(Decimal, (item["qty"], ordered["rate"], item["rate"]))
    require(qty > 0 and billed > price > 0, "No eligible price overcharge")
    require(invoice["grand_total"] == invoice["net_total"] == qty * billed
            and po["net_total"] == qty * price and not invoice.get("taxes")
            and not invoice.get("discount_amount"), "Expected untaxed, undiscounted demo")
    return dict(invoice=name, supplier=invoice["supplier"], company=invoice["company"],
                currency=invoice["currency"], po=po["name"], receipt=receipt["name"],
                item=item["item_code"], line=item["name"], uom=item["uom"],
                factor=item["conversion_factor"], qty=qty, price=price, billed=billed,
                amount=qty * (billed - price), modified=invoice["modified"])


def create_draft(api, case, *, approved=False):
    require(approved is True, "Explicit approval required")
    with _draft_lock:
        require(investigate(api, case["invoice"]) == case, "Details changed. Review again.")
        payload = {
            "doctype": "Purchase Invoice", "docstatus": 0, "is_return": 1,
            "return_against": case["invoice"], "update_stock": 0,
            "supplier": case["supplier"], "company": case["company"],
            "currency": case["currency"], "taxes_and_charges": "", "taxes": [],
            "remarks": f"Price correction against {case['po']}, no stock movement",
            "items": [{"item_code": case["item"], "purchase_invoice_item": case["line"],
                       "qty": str(-case["qty"]), "uom": case["uom"],
                       "conversion_factor": str(case["factor"]),
                       "rate": str(case["billed"] - case["price"])}],
        }
        name = None
        try:
            name = api.request("Purchase Invoice", json=payload)["name"]
            draft = api.invoice(name)
            require(draft["name"] == name and draft["docstatus"] == 0
                    and draft["is_return"] == 1 and draft["update_stock"] == 0
                    and draft["return_against"] == case["invoice"]
                    and draft["supplier"] == case["supplier"]
                    and draft["company"] == case["company"]
                    and draft["currency"] == case["currency"]
                    and draft["grand_total"] == draft["net_total"] == -case["amount"]
                    and len(draft["items"]) == 1
                    and draft["items"][0]["purchase_invoice_item"] == case["line"],
                    "Unexpected debit note")
        except Exception as exc:
            ref = api.link(name) if name else case["invoice"]
            raise RuntimeError(f"Draft unconfirmed. Check ERPNext for {ref} before retrying. "
                               f"({type(exc).__name__})") from exc
        return f"Verified draft {name} | {api.link(name)}"
