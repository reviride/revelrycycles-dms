# Copyright (c) 2027, Revelry Cycles
# License: GPLv3
"""Receiving agent backend: turn a supplier's packing slip into a DRAFT Purchase Receipt.

An agent (or a person) reads the slip, then calls `draft_receipt` with the supplier and the lines as
printed. Each line is matched to an outstanding line on that supplier's submitted Purchase Orders,
oldest first, by supplier part number, then item code, then barcode. The receipt is only saved as a
draft: a person checks it and presses Submit, which is what moves stock (and fires the Request Parts
hooks in parts.py). Nothing here ever submits.

    POST /api/method/revelry_workshop.receiving.open_po_lines  {"supplier": "..."}
    POST /api/method/revelry_workshop.receiving.draft_receipt
         {"supplier": "...", "supplier_ref": "slip no", "lines": [{"part_no": "...", "qty": 2, "rate": 12.5}]}
"""

import json

import frappe
from frappe import _
from frappe.utils import flt, nowdate


def _lines(lines):
	if isinstance(lines, str):
		lines = json.loads(lines)
	return [frappe._dict(l) for l in lines or []]


def _outstanding(supplier):
	"""Open PO lines for a supplier, oldest PO first."""
	evo = "po.evopos_order_no" if frappe.get_meta("Purchase Order").has_field("evopos_order_no") else "null"
	rows = frappe.db.sql(
		f"""select po.name as purchase_order, po.transaction_date, {evo} as evopos_order_no, poi.name as po_item,
			poi.item_code, poi.item_name, poi.qty, poi.received_qty, poi.rate, poi.idx
		from `tabPurchase Order Item` poi join `tabPurchase Order` po on po.name = poi.parent
		where po.supplier = %s and po.docstatus = 1 and po.status not in ('Closed', 'On Hold', 'Completed')
			and poi.qty > poi.received_qty
		order by po.transaction_date, po.name, poi.idx""",
		supplier, as_dict=True,
	)
	for r in rows:
		r.outstanding = flt(r.qty) - flt(r.received_qty)
	return rows


def _resolve_item(supplier, line):
	"""Item code for a slip line, or None. Tries supplier part no, item code, then barcode."""
	for key in ("part_no", "supplier_part_no", "item_code", "barcode"):
		val = (line.get(key) or "").strip()
		if not val:
			continue
		code = frappe.db.get_value("Item Supplier", {"supplier": supplier, "supplier_part_no": val}, "parent")
		if code:
			return code
		if frappe.db.exists("Item", val):
			return frappe.db.get_value("Item", val, "name")
		code = frappe.db.get_value("Item Barcode", {"barcode": val}, "parent")
		if code:
			return code
	return None


@frappe.whitelist()
def open_po_lines(supplier):
	frappe.has_permission("Purchase Order", "read", throw=True)
	return _outstanding(supplier)


def match(supplier, lines):
	"""Allocate slip lines to open PO lines. Returns (allocations, report)."""
	open_rows = _outstanding(supplier)
	alloc = {}  # po_item -> qty
	report = {"matched": [], "unmatched": [], "not_on_po": [], "over_supplied": [], "price_changes": []}
	for line in _lines(lines):
		qty = flt(line.qty)
		if qty <= 0:
			continue
		label = line.get("part_no") or line.get("item_code") or line.get("barcode") or line.get("description")
		code = _resolve_item(supplier, line)
		if not code:
			report["unmatched"].append({"line": label, "qty": qty, "description": line.get("description")})
			continue
		candidates = [r for r in open_rows if r.item_code == code and r.outstanding - alloc.get(r.po_item, 0) > 0]
		if not candidates:
			report["not_on_po"].append({"line": label, "item_code": code, "qty": qty})
			continue
		left = qty
		for r in candidates:
			take = min(left, r.outstanding - alloc.get(r.po_item, 0))
			alloc[r.po_item] = alloc.get(r.po_item, 0) + take
			left -= take
			report["matched"].append({"line": label, "item_code": code, "qty": take, "purchase_order": r.purchase_order,
				"evopos_order_no": r.evopos_order_no})
			if line.get("rate") not in (None, "") and abs(flt(line.rate) - flt(r.rate)) > 0.005:
				report["price_changes"].append({"item_code": code, "purchase_order": r.purchase_order,
					"po_rate": flt(r.rate), "slip_rate": flt(line.rate)})
			if left <= 0:
				break
		if left > 0:
			report["over_supplied"].append({"line": label, "item_code": code, "extra_qty": left})
	report["still_outstanding"] = [
		{"purchase_order": r.purchase_order, "item_code": r.item_code, "qty": r.outstanding - alloc.get(r.po_item, 0)}
		for r in open_rows if r.outstanding - alloc.get(r.po_item, 0) > 0
		and r.purchase_order in {m["purchase_order"] for m in report["matched"]}
	]
	return alloc, report


@frappe.whitelist()
def draft_receipt(supplier, lines, supplier_ref=None, posting_date=None):
	"""Save a draft Purchase Receipt for what the slip says arrived. Never submits."""
	frappe.has_permission("Purchase Receipt", "create", throw=True)
	if not frappe.db.exists("Supplier", supplier):
		frappe.throw(_("Supplier {0} not found.").format(supplier))
	alloc, report = match(supplier, lines)
	if not alloc:
		return {"purchase_receipt": None, "report": report}

	from erpnext.buying.doctype.purchase_order.purchase_order import make_purchase_receipt

	pos = []
	for po in frappe.get_all("Purchase Order Item", filters={"name": ["in", list(alloc)]}, pluck="parent"):
		if po not in pos:
			pos.append(po)
	pos.sort(key=lambda p: (frappe.db.get_value("Purchase Order", p, "transaction_date"), p))
	pr = None
	for po in pos:
		pr = make_purchase_receipt(po, pr)

	keep = []
	for row in pr.items:
		qty = flt(alloc.get(row.purchase_order_item))
		if qty > 0:
			row.qty = qty
			row.received_qty = qty
			row.stock_qty = qty * flt(row.conversion_factor or 1)
			keep.append(row)
	pr.set("items", keep)
	for i, row in enumerate(pr.items, 1):
		row.idx = i
	if supplier_ref:
		pr.supplier_delivery_note = str(supplier_ref)[:140]
	pr.posting_date = posting_date or nowdate()
	pr.set_posting_time = 1 if posting_date else 0
	notes = []
	for k, label in (("unmatched", "Not recognised"), ("not_on_po", "Not on an open PO"),
			("over_supplied", "More than ordered"), ("price_changes", "Price differs from PO")):
		if report[k]:
			notes.append(f"{label}: " + "; ".join(json.dumps(x, default=str) for x in report[k]))
	if notes and pr.meta.has_field("remarks"):
		pr.remarks = "Drafted by receiving agent. CHECK BEFORE SUBMIT.\n" + "\n".join(notes)
	pr.run_method("set_missing_values")
	pr.run_method("calculate_taxes_and_totals")
	pr.insert()
	return {"purchase_receipt": pr.name, "report": report}
