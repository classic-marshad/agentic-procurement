class Sample:
    """Offline demo. No network or ERPNext credentials."""

    def __init__(self):
        line = dict(item_code="DEMO-ITEM", qty=1000, uom="Nos", conversion_factor=1)
        base = dict(company="Demo", supplier="Demo Supplier", currency="INR", docstatus=1)
        self.po = dict(base, name="PO-1", net_total=100000,
                       items=[dict(line, name="POL", rate=100)])
        self.receipt = dict(base, name="GR-1",
                            items=[dict(line, name="GRL", purchase_order="PO-1")])
        self.original = dict(base, name="INV-1", modified="demo", is_return=0,
                             net_total=110000, grand_total=110000,
                             items=[dict(line, name="IL", rate=110, purchase_order="PO-1",
                                         purchase_receipt="GR-1", po_detail="POL", pr_detail="GRL")])

    def invoice(self, name):
        return self.original

    def source(self, kind, name):
        return self.po if kind == "Purchase Order" else self.receipt

    def adjustments(self, name):
        return []
