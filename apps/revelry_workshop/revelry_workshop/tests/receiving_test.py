"""Receiving agent test on a throwaway site, after smoke.run:
    bench --site test.local execute revelry_workshop.tests.receiving_test.run
Never run this on the live site: it creates test suppliers, items, POs and receipts."""

import frappe
from frappe.utils import add_days, nowdate

from revelry_workshop.receiving import draft_invoice, draft_receipt


def _item(code, sup_part, sup):
	if frappe.db.exists("Item", code):
		doc = frappe.get_doc("Item", code)
		doc.append("supplier_items", {"supplier": sup, "supplier_part_no": sup_part})
		doc.save()
	else:
		frappe.get_doc({"doctype": "Item", "item_code": code, "item_name": code, "item_group": "Products",
			"stock_uom": "Nos", "is_stock_item": 1, "is_purchase_item": 1,
			"supplier_items": [{"supplier": sup, "supplier_part_no": sup_part}]}).insert()


def _po(sup, company, wh, rows, days_ago):
	po = frappe.get_doc({"doctype": "Purchase Order", "supplier": sup, "company": company,
		"transaction_date": add_days(nowdate(), -days_ago), "schedule_date": nowdate(), "set_warehouse": wh,
		"items": [{"item_code": c, "qty": q, "rate": r, "schedule_date": nowdate(), "warehouse": wh} for c, q, r in rows]})
	po.insert(); po.submit()
	return po.name


def run():
	frappe.set_user("Administrator")
	company = frappe.db.get_value("Company", {}, "name")
	abbr = frappe.db.get_value("Company", company, "abbr")
	wh = f"Stores - {abbr}"
	sup = "RCV Test Supplier " + frappe.generate_hash(length=6)  # fresh each run: leftovers would be matched
	if not frappe.db.exists("Supplier", sup):
		frappe.get_doc({"doctype": "Supplier", "supplier_name": sup, "supplier_group": "All Supplier Groups"}).insert(set_name=sup)
	_item("RCV-PAD", "SP-100", sup)
	_item("RCV-CHAIN", "SP-200", sup)
	_item("RCV-NOTORDERED", "SP-300", sup)
	old = _po(sup, company, wh, [("RCV-PAD", 2, 40), ("RCV-CHAIN", 1, 150)], 10)
	new = _po(sup, company, wh, [("RCV-PAD", 3, 40)], 2)

	res = draft_receipt(sup, [
		{"part_no": "SP-100", "qty": 4, "rate": 42},      # 2 from old PO, 2 from new; price up
		{"part_no": "SP-200", "qty": 2},                  # ordered 1: over-supplied by 1
		{"part_no": "SP-300", "qty": 1},                  # real item, not on a PO
		{"part_no": "ZZZ-999", "qty": 1, "description": "mystery"},  # unknown
	], supplier_ref="PS-12345")
	r = res["report"]
	pr = frappe.get_doc("Purchase Receipt", res["purchase_receipt"])
	assert pr.docstatus == 0, "must stay draft"
	got = sorted((i.purchase_order, i.item_code, i.qty) for i in pr.items)
	assert got == sorted([(old, "RCV-PAD", 2), (new, "RCV-PAD", 2), (old, "RCV-CHAIN", 1)]), got
	assert pr.supplier_delivery_note == "PS-12345"
	assert [u["line"] for u in r["unmatched"]] == ["ZZZ-999"], r
	assert [u["item_code"] for u in r["not_on_po"]] == ["RCV-NOTORDERED"], r
	assert r["over_supplied"][0]["extra_qty"] == 1, r
	assert len(r["price_changes"]) == 2, r
	assert {(s["purchase_order"], s["qty"]) for s in r["still_outstanding"]} == {(new, 1)}, r
	assert "CHECK BEFORE SUBMIT" in (pr.remarks or "")

	# What submitting posts to the ledger (the draft itself posts nothing).
	assert not frappe.get_all("GL Entry", filters={"voucher_no": pr.name})
	pr.submit()
	gl = frappe.get_all("GL Entry", filters={"voucher_no": pr.name, "is_cancelled": 0},
		fields=["account", "debit", "credit"])
	print("GL on submit:", gl)
	po_old = frappe.get_doc("Purchase Order", old)
	print("old PO", po_old.status, po_old.per_received)

	# Bill: one line billed at a higher rate; check totals and the GRNI clearing on submit.
	inv = draft_invoice(sup, "INV-777", lines=[{"part_no": "SP-100", "qty": 4, "rate": 42}], invoice_total=358.6)
	ir = inv["report"]
	pi = frappe.get_doc("Purchase Invoice", inv["purchase_invoice"])
	assert pi.docstatus == 0 and pi.bill_no == "INV-777"
	assert len(ir["rate_changes"]) == 2, ir
	assert ir["total_difference"] == round(358.6 - pi.grand_total, 2), ir
	print("PI totals", pi.net_total, pi.total_taxes_and_charges, pi.grand_total, ir)
	assert draft_invoice(sup, "INV-777")["report"]["duplicate"]
	pi.submit()
	gl = frappe.get_all("GL Entry", filters={"voucher_no": pi.name, "is_cancelled": 0}, fields=["account", "debit", "credit"])
	print("GL on bill submit:", gl)
	print("RECEIVING OK", pr.name, pi.name)
