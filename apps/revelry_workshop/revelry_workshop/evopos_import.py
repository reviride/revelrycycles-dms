# Copyright (c) 2026, Revelry Cycles
# License: GPLv3
"""One-off import of the EvoPOS export (the numbered CSVs from deploy/evopos-queries) into ERPNext.

Run on a TEST COPY first:
    bench --site <site> execute revelry_workshop.evopos_import.run --kwargs "{'data_dir': '/data'}"

The CSVs hold customer data: keep them on the server, never in this repository.
Every stage skips records it has already imported (matched on the EvoPOS id), so a run can be repeated.
Rules agreed with the shop are noted beside the code that applies them.
"""

import csv
import glob
import os
import re
from collections import Counter, defaultdict
from datetime import datetime

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
from frappe.utils import flt, getdate, nowdate

GST = 1.10
LIVE_JOB_STATUSES = {"IN PROGRESS": "In Progress", "AVAILABLE": "Available"}
KEEP_OPEN_BOOKED = {"204213"}  # Big Bore: a real booking for Jan 2027 (decided 29 Dec 2026)
JOB_TYPES = {"NORMAL": "Normal", "WARRANTY": "Warranty", "TRADE": "Trade", "DELIVERY\\COLLECTION": "Delivery/Collection"}
PARTS_STATUS = {"OK": "OK", "CHECK": "Check", "REQUESTED": "Requested", "TOORDER": "To Order", "ONORDER": "On Order"}
OPEN_PO_RANGE = (203846, 203873)  # open purchase orders confirmed by the shop
NON_CUSTOMER_CATEGORIES = {"SUPPLIER", "PERSONA NON GRATA"}
MISC_ITEM = "EVOPOS-MISC"

report = Counter()
warnings = []


# ---------------------------------------------------------------- helpers
def _rows(data_dir, number):
	matches = glob.glob(os.path.join(data_dir, f"{number:02d}_*.csv"))
	if not matches:
		frappe.throw(f"Missing export file {number:02d}_*.csv in {data_dir}")
	with open(matches[0], encoding="utf-8-sig", newline="") as f:
		return [r for r in csv.DictReader(f) if r.get("ID")]


def _text(value):
	return (value or "").replace("~", "\n").replace("''", "'").strip()


def _date(value):
	value = (value or "").strip()
	if not value:
		return None
	try:
		d = datetime.strptime(value, "%d/%m/%Y %I:%M:%S %p")
	except ValueError:
		try:
			d = datetime.strptime(value.split(" ")[0], "%d/%m/%Y")
		except ValueError:
			return None
	return None if d.year < 1990 else d


def _bool(value):
	return (value or "").strip().lower() == "true"


def _commit(every=200):
	report["_ops"] += 1
	if report["_ops"] % every == 0:
		frappe.db.commit()


class _record:
	"""Import one record; on failure roll back just that record, note it, and carry on."""

	def __init__(self, label):
		self.label = label

	def __enter__(self):
		frappe.db.savepoint("evopos_rec")
		return self

	def __exit__(self, exc_type, exc, tb):
		if exc_type is None:
			return False
		frappe.db.rollback(save_point="evopos_rec")
		frappe.clear_messages()
		report["failed_records"] += 1
		warnings.append(f"FAILED {self.label}: {exc_type.__name__}: {str(exc)[:200]}")
		return True


def _phone(value):
	num = re.sub(r"[^\d+]", "", value or "")
	return num if 6 <= len(num) <= 15 else ""


def _evopos_map(doctype, field):
	return {str(k): v for v, k in frappe.get_all(doctype, fields=["name", field], filters={field: ["is", "set"]}, as_list=1)}


# ---------------------------------------------------------------- setup
def ensure_custom_fields():
	create_custom_fields(
		{
			"Customer": [
				dict(fieldname="evopos_contact_id", label="EvoPOS Contact ID", fieldtype="Data", read_only=1,
					insert_after="customer_group", search_index=1, no_copy=1),
				dict(fieldname="persona_non_grata", label="Persona non grata", fieldtype="Check", bold=1,
					insert_after="evopos_contact_id", in_standard_filter=1,
					description="Flagged in EvoPOS. Check with the manager before serving."),
			],
			"Supplier": [
				dict(fieldname="evopos_contact_id", label="EvoPOS Contact ID", fieldtype="Data", read_only=1,
					insert_after="supplier_group", search_index=1, no_copy=1),
			],
			"Contact": [
				dict(fieldname="evopos_person_id", label="EvoPOS Person ID", fieldtype="Data", read_only=1,
					insert_after="company_name", search_index=1, no_copy=1),
				# Licence and date of birth: managers only (decided 24 Dec 2026)
				dict(fieldname="licence_section", label="Licence", fieldtype="Section Break", permlevel=1,
					insert_after="evopos_person_id", collapsible=1),
				dict(fieldname="licence_no", label="Licence number", fieldtype="Data", permlevel=1,
					insert_after="licence_section"),
				dict(fieldname="date_of_birth", label="Date of birth", fieldtype="Date", permlevel=1,
					insert_after="licence_no"),
			],
			"Item": [
				dict(fieldname="evopos_part_id", label="EvoPOS Part ID", fieldtype="Data", read_only=1,
					insert_after="item_group", search_index=1, no_copy=1),
				dict(fieldname="evopos_location", label="Bin location", fieldtype="Data",
					insert_after="evopos_part_id"),
			],
			"Purchase Order": [
				dict(fieldname="evopos_order_no", label="EvoPOS Order No", fieldtype="Data", read_only=1,
					insert_after="supplier", search_index=1, no_copy=1),
			],
		},
		update=True,
	)
	for role in ("System Manager", "Workshop Manager"):
		if not frappe.db.exists("Custom DocPerm", {"parent": "Contact", "role": role, "permlevel": 1}):
			frappe.get_doc({"doctype": "Custom DocPerm", "parent": "Contact", "parenttype": "DocType",
				"parentfield": "permissions", "role": role, "permlevel": 1, "read": 1, "write": 1}).insert()
	frappe.clear_cache(doctype="Contact")
	frappe.db.commit()


def ensure_misc_item(company):
	# EvoPOS sells parts "Each" and some stock is held in part packs (e.g. 0.5), so the unit allows fractions.
	if not frappe.db.exists("UOM", "Each"):
		frappe.get_doc({"doctype": "UOM", "uom_name": "Each", "must_be_whole_number": 0}).insert()
	if not frappe.db.exists("Item", MISC_ITEM):
		frappe.get_doc({"doctype": "Item", "item_code": MISC_ITEM, "item_name": "Part not in the EvoPOS stock file",
			"item_group": frappe.db.get_value("Item Group", {"is_group": 0}, order_by="name"), "stock_uom": "Nos", "is_stock_item": 0,
			"is_purchase_item": 1, "is_sales_item": 1}).insert()


# ---------------------------------------------------------------- contacts
def import_parties(data_dir):
	contacts = _rows(data_dir, 1)
	categories = {c["ID"]: c["Name"].strip().upper() for c in _rows(data_dir, 4)}
	links = defaultdict(list)
	for link in _rows(data_dir, 5):
		if link["Category_ID"] in categories:
			links[link["Contact_ID"]].append(categories[link["Category_ID"]])
	supplier_ids = {r["Contact_ID"] for r in _rows(data_dir, 7)} | {r["Supplier_ID"] for r in _rows(data_dir, 24)}

	for name in sorted({c for cats in links.values() for c in cats} - NON_CUSTOMER_CATEGORIES):
		group = name.title()
		if not frappe.db.exists("Customer Group", group):
			frappe.get_doc({"doctype": "Customer Group", "customer_group_name": group,
				"parent_customer_group": "All Customer Groups"}).insert()

	default_cg = "Retail" if frappe.db.exists("Customer Group", "Retail") else frappe.db.get_value("Customer Group", {"is_group": 0})
	default_sg = frappe.db.get_value("Supplier Group", {"is_group": 0}, order_by="name")
	have_c = _evopos_map("Customer", "evopos_contact_id")
	have_s = _evopos_map("Supplier", "evopos_contact_id")
	for c in contacts:
		cid = c["ID"]
		if cid in ("0", "-9"):
			continue
		with _record(f"contact {cid}"):
			_import_party(c, cid, links, supplier_ids, have_c, have_s, default_cg, default_sg)
		with _record(f"address of contact {cid}"):
			_address(c, cid, have_c.get(cid), have_s.get(cid))
		_commit()
	frappe.db.commit()
	for a in _rows(data_dir, 3):
		with _record(f"address {a['ID']}"):
			_extra_address(a, have_c.get(a["Contact_ID"]), have_s.get(a["Contact_ID"]))
	frappe.db.commit()
	return have_c, have_s


def _import_party(c, cid, links, supplier_ids, have_c, have_s, default_cg, default_sg):
	if True:
		cats = links.get(cid, [])
		name = _text(c["Name"]) or f"EvoPOS contact {cid}"
		is_supplier = "SUPPLIER" in cats or cid in supplier_ids
		customer_cats = [x for x in cats if x not in NON_CUSTOMER_CATEGORIES]
		if cid not in have_s and is_supplier:
			s = frappe.get_doc({"doctype": "Supplier", "supplier_name": name, "supplier_group": default_sg, "supplier_type": "Company",
				"evopos_contact_id": cid, "disabled": 0 if _bool(c["Active"]) else 1})
			s.insert(set_name=f"{name} ({cid})" if frappe.db.exists("Supplier", name) else None)
			have_s[cid] = s.name
			report["suppliers"] += 1
		if cid not in have_c and (customer_cats or not is_supplier or "PERSONA NON GRATA" in cats):
			cu = frappe.get_doc({"doctype": "Customer", "customer_name": name, "customer_type": "Individual" if "," in name else "Company",
				"customer_group": customer_cats[0].title() if customer_cats else default_cg,
				"evopos_contact_id": cid, "persona_non_grata": 1 if "PERSONA NON GRATA" in cats else 0,
				"tax_id": _text(c["Tax_Number"])[:140] or None, "disabled": 0 if _bool(c["Active"]) else 1})
			cu.flags.ignore_mandatory = True
			cu.insert(set_name=f"{name} ({cid})" if frappe.db.exists("Customer", name) else None)
			if _date(c["Date_Created"]):
				frappe.db.set_value("Customer", cu.name, "creation", _date(c["Date_Created"]), update_modified=False)
			have_c[cid] = cu.name
			report["customers"] += 1
			if cu.persona_non_grata:
				report["persona_non_grata"] += 1


def _links(customer, supplier):
	out = []
	if customer:
		out.append({"link_doctype": "Customer", "link_name": customer})
	if supplier:
		out.append({"link_doctype": "Supplier", "link_name": supplier})
	return out


def _address(c, cid, customer, supplier):
	line1 = _text(c["Address_1"])
	if not line1 or not (customer or supplier):
		return
	title = f"EVO{cid}"
	if frappe.db.exists("Address", {"address_title": title}):
		return
	frappe.get_doc({"doctype": "Address", "address_title": title, "address_type": "Billing",
		"address_line1": line1[:240], "address_line2": _text(c["Address_2"])[:240] or None,
		"city": _text(c["Town"]) or "-", "state": _text(c["State"]) or None, "pincode": _text(c["Code"]) or None,
		"country": _country(c.get("Country")), "is_primary_address": 1, "links": _links(customer, supplier)}).insert()
	report["addresses"] += 1


def _extra_address(a, customer, supplier):
	title = f"EVOA{a['ID']}"
	if not (customer or supplier) or frappe.db.exists("Address", {"address_title": title}):
		return
	frappe.get_doc({"doctype": "Address", "address_title": title,
		"address_type": "Shipping" if a.get("Ad_Type") == "DELIVERY" else "Postal",
		"address_line1": _text(a["Address_1"]) or _text(a["Name"]), "address_line2": _text(a["Address_2"]) or None,
		"city": _text(a["Town"]) or "-", "state": _text(a["State"]) or None, "pincode": _text(a["Postcode"]) or None,
		"phone": _phone(a.get("PhoneNumber")) or None, "country": _country(a.get("Country")),
		"links": _links(customer, supplier)}).insert()
	report["addresses"] += 1


def _country(value):
	value = (value or "").strip().title()
	return value if value and frappe.db.exists("Country", value) else "Australia"


EMAIL_RE = re.compile(r"[^@\s,;]+@[^@\s,;]+\.[^@\s,;]+")


def import_persons(data_dir, customers, suppliers):
	have = _evopos_map("Contact", "evopos_person_id")
	for p in _rows(data_dir, 2):
		with _record(f"person {p['ID']}"):
			_import_person(p, have, customers, suppliers)
		_commit()
	frappe.db.commit()


def _import_person(p, have, customers, suppliers):
	if True:
		pid, cid = p["ID"], p["Contact_ID"]
		if pid in have or cid == "0":
			return
		customer, supplier = customers.get(cid), suppliers.get(cid)
		if not (customer or supplier):
			report["persons_skipped_no_party"] += 1
			return
		first = _text(p["FirstName"]) or _text(p["Name"]) or "Unknown"
		doc = frappe.get_doc({"doctype": "Contact", "first_name": first[:140], "last_name": _text(p["SurName"])[:140] or None,
			"designation": _text(p["Position"])[:140] or None, "evopos_person_id": pid,
			"is_primary_contact": 1 if _bool(p["Primary_Person"]) else 0, "links": _links(customer, supplier),
			"licence_no": _text(p["Licence"])[:140] or None,
			"date_of_birth": (_date(p["Date_Of_Birth"]) or None) and _date(p["Date_Of_Birth"]).date()})
		raw_email = _text(p["Email"])
		emails = EMAIL_RE.findall(raw_email)
		if raw_email and not emails:
			warnings.append(f"Malformed email for EvoPOS contact {cid}: {raw_email!r}")
			report["emails_malformed"] += 1
		if len(emails) > 1:
			report["emails_split"] += 1
		for i, e in enumerate(dict.fromkeys(emails)):
			doc.append("email_ids", {"email_id": e.lower(), "is_primary": 1 if i == 0 else 0})
		seen = set()
		for field, kind in (("Mobile_Phone", "mobile"), ("Work_Phone", "phone"), ("Home_Phone", "phone")):
			num = _phone(p.get(field))
			if not num or num in seen:
				continue
			seen.add(num)
			is_mobile = num.startswith(("04", "+614", "614"))  # landlines saved in the Mobile column go under phone
			doc.append("phone_nos", {"phone": num, "is_primary_mobile_no": 1 if is_mobile and not any(r.is_primary_mobile_no for r in doc.phone_nos) else 0,
				"is_primary_phone": 1 if not is_mobile and not any(r.is_primary_phone for r in doc.phone_nos) else 0})
		doc.flags.ignore_mandatory = True
		doc.insert()
		have[pid] = doc.name
		report["contacts"] += 1
		if doc.licence_no or doc.date_of_birth:
			report["contacts_with_licence_or_dob"] += 1


# ---------------------------------------------------------------- items and stock
def import_item_groups(data_dir):
	mains = {r["ID"]: _text(r["Name"]).title() for r in _rows(data_dir, 10)}
	subs = {r["ID"]: _text(r["Name"]).title() for r in _rows(data_dir, 11)}
	cats = _rows(data_dir, 12)
	cat_count = Counter(_text(c["Name"]).title() for c in cats)
	group_of = {}

	def ensure(name, parent, is_group):
		if not frappe.db.exists("Item Group", name):
			frappe.get_doc({"doctype": "Item Group", "item_group_name": name, "parent_item_group": parent,
				"is_group": is_group}).insert()
		return name

	for c in cats:
		main = mains.get(c["Product_Main_Group_ID"], "Other")
		sub = subs.get(c["Product_Sub_Group_ID"], "Other")
		m = ensure(main if main not in subs.values() else f"{main} (group)", "All Item Groups", 1)
		s = ensure(f"{main} - {sub}" if sub != main else f"{main} - general", m, 1)
		name = _text(c["Name"]).title()
		leaf = name if cat_count[name] == 1 and not frappe.db.exists("Item Group", {"name": name, "is_group": 1}) else f"{sub} - {name}"
		group_of[c["ID"]] = ensure(leaf, s, 0)
	return group_of


def import_brands(data_dir):
	out = {}
	for b in _rows(data_dir, 9):
		name = _text(b["Name"])[:140]
		if not name:
			continue
		if not frappe.db.exists("Brand", name):
			frappe.get_doc({"doctype": "Brand", "brand": name}).insert()
		out[b["ID"]] = name
	return out


def _is_bike(part):
	# Bikes held as "units" become Motorcycles. A bike kept as a standard stock item (e.g. ".NCLASSIC 500")
	# stays an item, because EvoPOS's own stock report counts it.
	return part["Item_Type"].upper().startswith("UNITS")


def import_items(data_dir, suppliers, group_of, brands):
	parts = _rows(data_dir, 6)
	sup_rows = defaultdict(list)
	for s in _rows(data_dir, 7):
		sup_rows[s["Part_ID"]].append(s)
	have = _evopos_map("Item", "evopos_part_id")
	codes = {c.upper() for c in frappe.get_all("Item", pluck="name")}
	barcodes = {b.upper() for b in frappe.get_all("Item Barcode", pluck="barcode")}
	item_of = dict(have)
	fallback_group = "Products" if frappe.db.exists("Item Group", "Products") else frappe.db.get_value("Item Group", {"is_group": 0})

	# Merge duplicate part numbers onto the copy that holds stock (or the newer one); drop the junk header row.
	by_code = defaultdict(list)
	for p in parts:
		code = _text(p["Part_No"]).upper()
		if not code or code == "PART NUMBER" or _is_bike(p):
			report["parts_skipped"] += 1
			continue
		by_code[code].append(p)
	for code, group in by_code.items():
		with _record(f"part {code}"):
			_import_item(code, group, have, item_of, codes, barcodes, sup_rows, suppliers, group_of, brands, fallback_group)
		_commit()
	frappe.db.commit()
	return item_of, parts


def _import_item(code, group, have, item_of, codes, barcodes, sup_rows, suppliers, group_of, brands, fallback_group):
	if True:
		group.sort(key=lambda p: (flt(p["Qty_In_Stores"]) > 0, int(p["ID"])), reverse=True)
		keep = group[0]
		if len(group) > 1:
			report["parts_merged"] += len(group) - 1
		if keep["ID"] in have:
			for dup in group[1:]:
				item_of[dup["ID"]] = have[keep["ID"]]
			return
		item_code = _text(keep["Part_No"])[:140]
		if item_code.upper() in codes:
			item_code = f"{item_code[:130]}-{keep['ID']}"
		stock = keep["Item_Type"].upper() == "STANDARD"
		zero_rated = keep["Tax_ID"] == "2"
		doc = frappe.get_doc({"doctype": "Item", "item_code": item_code, "item_name": (_text(keep["Description"]) or item_code)[:140],
			"description": _text(keep["Description"]) or item_code, "item_group": group_of.get(keep["Categorie_ID"]) or fallback_group,
			"brand": brands.get(keep["Brand_ID"]), "stock_uom": "Each", "is_stock_item": 1 if stock else 0,
			"include_item_in_manufacturing": 0, "is_purchase_item": 1, "is_sales_item": 1, "valuation_rate": flt(keep["Cost_Net"]), "standard_rate": 0,
			"disabled": 0 if (_bool(keep["Active"]) or flt(keep["Qty_Total"]) > 0) else 1, "evopos_part_id": keep["ID"],
			"evopos_location": _text(keep["Location"])[:140] or None, "safety_stock": flt(keep["Qty_Minimum"])})
		bc = _text(keep["Barcode_No"]).upper()
		if bc and bc != item_code.upper() and bc not in barcodes and len(bc) <= 140:
			doc.append("barcodes", {"barcode": bc})
			barcodes.add(bc)
		default_supplier = None
		for s in sorted(sup_rows.get(keep["ID"], []), key=lambda s: not _bool(s["Primary"])):
			sup = suppliers.get(s["Contact_ID"])
			if sup and sup not in [r.supplier for r in doc.supplier_items]:
				doc.append("supplier_items", {"supplier": sup, "supplier_part_no": _text(s["Supplier_Part_No"])[:140] or None})
				default_supplier = default_supplier or sup
		if default_supplier:
			doc.append("item_defaults", {"company": frappe.defaults.get_global_default("company"), "default_supplier": default_supplier})
		doc.flags.ignore_mandatory = True
		doc.insert()
		codes.add(doc.name.upper())
		for p in group:
			item_of[p["ID"]] = doc.name
		# Selling prices go in GST-inclusive, as the shelf price and the workshop invoices are.
		retail = flt(keep["Retail_Net"]) * (1 if zero_rated else GST)
		if retail > 0:
			frappe.get_doc({"doctype": "Item Price", "item_code": doc.name, "price_list": "Standard Selling",
				"price_list_rate": round(retail, 2)}).insert()
		if flt(keep["Cost_Net"]) > 0:
			frappe.get_doc({"doctype": "Item Price", "item_code": doc.name, "price_list": "Standard Buying",
				"price_list_rate": round(flt(keep["Cost_Net"]), 4)}).insert()
		report["items"] += 1


def opening_stock(parts, item_of, live_job_qty, company):
	"""Opening stock as EvoPOS's own stock report values it: on-shelf quantity (negatives as zero) at Cost_Net.
	Parts already on the live jobs are added to the shelf here; importing those jobs then moves them to WIP."""
	if frappe.db.exists("Stock Reconciliation", {"purpose": "Opening Stock", "docstatus": 1, "remarks": ["like", "EvoPOS%"]}):
		return
	abbr = frappe.db.get_value("Company", company, "abbr")
	wh = frappe.db.get_single_value("Workshop Settings", "shop_warehouse") or f"Stores - {abbr}"
	qty = defaultdict(float)
	rate = {}
	for p in parts:
		code = item_of.get(p["ID"])
		if not code or p["Item_Type"].upper() != "STANDARD":
			continue
		qty[code] += max(flt(p["Qty_In_Stores"]), 0)
		rate[code] = rate.get(code) or flt(p["Cost_Net"])
		report["shelf_value_report_method"] += max(flt(p["Qty_In_Stores"]), 0) * flt(p["Cost_Net"])
	for code, q in live_job_qty.items():
		qty[code] += q
		report["live_job_parts_value"] += q * rate.get(code, 0)
	sr = frappe.get_doc({"doctype": "Stock Reconciliation", "company": company, "purpose": "Opening Stock",
		"posting_date": nowdate(), "posting_time": "00:00:01", "set_posting_time": 1, "remarks": "EvoPOS opening stock",
		"expense_account": frappe.db.get_value("Account", {"company": company, "account_type": "Temporary", "is_group": 0})})
	for code, q in sorted(qty.items()):
		if q <= 0:
			continue
		r = rate.get(code) or 0
		if r <= 0:
			report["stock_lines_zero_cost"] += 1
			r = 0.01  # ERPNext needs a valuation rate; these are flagged for the stocktake
			warnings.append(f"Zero cost in EvoPOS, opened at $0.01: {code}")
		sr.append("items", {"item_code": code, "warehouse": wh, "qty": q, "valuation_rate": r})
	sr.insert()
	sr._submit()  # submit() queues a background job above 100 lines; run it here instead
	report["stock_lines"] = len(sr.items)
	frappe.db.commit()


# ---------------------------------------------------------------- bikes, templates, jobs
def import_motorcycles(data_dir, customers):
	sales = defaultdict(list)
	for s in _rows(data_dir, 14):
		sales[s["Main_Details_ID"]].append(s)
	have = _evopos_map("Motorcycle", "evopos_unit_id")
	for u in _rows(data_dir, 13):
		if u["ID"] in have:
			continue
		with _record(f"unit {u['ID']}"):
			_import_bike(u, sales, have, customers)
		_commit()
	frappe.db.commit()
	return have


def _import_bike(u, sales, have, customers):
	if True:
		last = sorted(sales.get(u["ID"], []), key=lambda s: _date(s["Received_Date"]) or datetime(1990, 1, 1))
		sale = last[-1] if last else {}
		in_stock = bool(sale) and _bool(sale.get("Is_Stock")) and not _date(sale.get("Sales_Date"))
		year = (u["Manf_Year"] or u["Manufactured_Year"] or "")[:4]
		vin = _text(u["VIN"]).upper()[:140]
		notes = _text(u["Notes"])
		# VINs must be unique. Part-typed VINs (under 17 characters) and repeats are kept in the notes instead.
		if vin and (len(vin) < 17 or frappe.db.exists("Motorcycle", {"vin": vin})):
			notes = f"VIN as recorded in EvoPOS: {vin}\n{notes}".strip()
			report["vins_moved_to_notes"] += 1
			vin = None
		doc = frappe.get_doc({"doctype": "Motorcycle", "evopos_unit_id": u["ID"], "vin": vin or None,
			"engine_no": _text(u["Engine_No"])[:140] or None, "rego": _text(u["Registration_No"])[:140] or None,
			"make": _text(u["Make"]).title()[:140] or None, "model": _text(u["Model"])[:140] or None,
			"variant": _text(u["Variant"])[:140] or None, "year": int(year) if year.isdigit() else None,
			"colour": _text(u["Colour"]).title()[:140] or None, "customer": customers.get(u["Contacts_ID"]),
			"odometer": int(flt(u["Last_Odometer"])) or None, "is_stock_bike": 1 if in_stock else 0,
			"rego_expiry": (_date(u["Registration_Expiry"]) or None) and _date(u["Registration_Expiry"]).date(),
			"next_service_date": (_date(u["Next_Service_Date"]) or None) and _date(u["Next_Service_Date"]).date(),
			"bought_date": (_date(sale.get("Purchase_Date") or sale.get("Received_Date")) or None) and _date(sale.get("Purchase_Date") or sale.get("Received_Date")).date(),
			"buy_price": flt(sale.get("Buy_Net")) or None, "asking_price": flt(sale.get("Sell_Net")) * GST if in_stock else None,
			"sold_date": (_date(sale.get("Sales_Date")) or None) and _date(sale.get("Sales_Date")).date(),
			"sold_price": flt(sale.get("Sell_Net")) * GST if _date(sale.get("Sales_Date")) else None,
			"notes": notes[:1000] or None})
		doc.flags.ignore_mandatory = True
		doc.insert()
		have[u["ID"]] = doc.name
		report["motorcycles"] += 1
		report["stock_bikes"] += 1 if in_stock else 0


CHECK_RE = re.compile(r"^-\s*(.+?)\s*(?:\(([A-Z&/ ]{1,10})\))?\s*$")


def _checklist(details):
	items = []
	for line in (details or "").split("~"):
		m = CHECK_RE.match(line.strip())
		if m:
			items.append({"item_text": m.group(1)[:140], "code": m.group(2)})
	return items


def import_templates(data_dir):
	for t in _rows(data_dir, 15):
		code = _text(t["Job_Code"])[:140]
		if not code or frappe.db.exists("Workshop Job Template", code):
			continue
		pricing = "Fixed Price Including Parts" if _bool(t["FixedPrice_InclParts"]) else ("Hourly" if _bool(t["Hourly"]) else "Fixed Price")
		frappe.get_doc({"doctype": "Workshop Job Template", "template_code": code, "description": _text(t["Description"])[:140],
			"details": _text(t["Details"]), "estimated_hours": flt(t["Estimated_Hours"]),
			"labour_rate": round(flt(t["Labour"]) * GST, 2), "pricing": pricing, "tax_inclusive": 1,
			"skill_level": int(flt(t["Skill_Level"])), "show_hours": 1 if _bool(t["Show_Hours"]) else 0,
			"show_description": 1 if _bool(t["Show_Description"]) else 0, "show_details": 1 if _bool(t["Show_Details"]) else 0,
			"checklist": _checklist(t["Details"])}).insert()
		report["templates"] += 1
	frappe.db.commit()


def job_status(j):
	"""Rules agreed with the shop: Available and In Progress import open; Booked is cancelled except 204213;
	every other never-invoiced job (Hold, Completed, Ready, Approved) is closed history, kept as Cancelled
	with its EvoPOS status in evopos_status so real ones can be reopened."""
	s = j["Status"].strip().upper()
	if s == "INVOICED":
		return "Invoiced"
	if s in LIVE_JOB_STATUSES:
		return LIVE_JOB_STATUSES[s]
	if s == "BOOKED" and j["Job_No"] in KEEP_OPEN_BOOKED:
		return "Booked"
	return "Cancelled"


def _live_job_parts(data_dir, jobs, item_of):
	orders = {o["ID"]: o["Status"] for o in _rows(data_dir, 23)}
	live = {j["Job_No"] for j in jobs if job_status(j) not in ("Invoiced", "Cancelled")}
	lines = defaultdict(list)
	shelf_qty = defaultdict(float)
	for line in _rows(data_dir, 18):
		if line["Job_No"] not in live:
			continue
		code = item_of.get(line["Part_ID"])
		stocked = bool(code) and line["Line_Code"] == "P-STOCK" and frappe.db.get_value("Item", code, "is_stock_item")
		order_status = orders.get(line["Customer_Order_ID"], "")
		if order_status in ("PROVISIONAL",):
			part_status, source = "Requested", "Special Order"
		elif order_status in ("ORDERED",):
			part_status, source = "On Order", "Special Order"
		elif order_status == "CANCELLED":
			part_status, source = "Booked", "Stock" if stocked else "No"
		elif stocked:
			part_status, source = "Fitted", "Stock"  # already off the shelf in EvoPOS (allocated to the job)
			shelf_qty[code] += flt(line["Qty"])
		else:
			part_status, source = "Booked", "No"
		lines[line["Job_No"]].append({"item_code": code or MISC_ITEM, "item_name": _text(line["Description"])[:140],
			"qty": flt(line["Qty"]), "rate": round(flt(line["Unit_Inc"]), 2), "source": source, "part_status": part_status})
	return lines, shelf_qty


def import_jobs(data_dir, jobs, customers, bikes, job_parts, staff):
	have = _evopos_map("Workshop Job", "evopos_job_no")
	by_id = {j["ID"]: j["Job_No"] for j in jobs}
	parents = []
	for j in sorted(jobs, key=lambda j: int(j["Job_No"] or 0)):
		if j["Job_No"] in have:
			continue
		with _record(f"job {j['Job_No']}"):
			_import_job(j, have, by_id, parents, customers, bikes, job_parts, staff)
		_commit(100)
	frappe.db.commit()
	for child, parent_no in parents:
		if parent_no in have:
			frappe.db.set_value("Workshop Job", child, "parent_job", have[parent_no], update_modified=False)
			report["sub_jobs_linked"] += 1
	frappe.db.commit()


def _import_job(j, have, by_id, parents, customers, bikes, job_parts, staff):
	if True:
		status = job_status(j)
		live = status not in ("Invoiced", "Cancelled")
		jt = j["Job_Type"].strip().upper()
		hours = flt(j["Invoice_Hours"]) or flt(j["Estimated_Hours"])
		labour_inc = flt(j["Labour_Total"])
		rate_inc = round(flt(j["Labour_Rate"]) * GST, 2)
		notes = [f"EvoPOS job {j['Job_No']}, status {j['Status']}"]
		if staff.get(j["Staff_ID"]):
			notes.append(f"Technician: {staff[j['Staff_ID']]}")
		if j["Sales_Transaction_No"] and j["Sales_Transaction_No"] != "0":
			notes.append(f"EvoPOS invoice {j['Sales_Transaction_No']}")
		if _text(j["Notes"]):
			notes.append(_text(j["Notes"]))
		doc = frappe.get_doc({"doctype": "Workshop Job", "status": status, "evopos_job_no": j["Job_No"],
			"evopos_status": j["Status"], "job_type": JOB_TYPES.get(jt, "Internal" if jt.startswith("INT") or jt == "REWORK" else "Normal"),
			"parts_status": PARTS_STATUS.get(j["Parts_Status"].strip().upper(), "OK"),
			"customer": customers.get(j["Contact_ID"]), "motorcycle": bikes.get(j["Unit_ID"]),
			"customer_reference": _text(j["Reference"])[:140] or None, "description": (_text(j["Description"]) or "(no description)")[:140],
			"details": _text(j["Details"]), "estimated_hours": flt(j["Estimated_Hours"]), "skill_level": int(flt(j["Skill_Level"])),
			"pricing": "Hourly" if _bool(j["Hourly"]) else "Fixed Price", "labour_rate": rate_inc, "tax_inclusive": 1,
			"odometer_in": int(flt(j["Odometer"])) or None, "scheduled_start": _date(j["Date_Todo"]),
			"required_by": _date(j["Required_By"]) or _date(j["Date_Estimated"]),
			"new_parts_location": _text(j["Parts_Location_New"])[:140] or None,
			"stripped_parts_location": _text(j["Parts_Location_Stripped"])[:140] or None,
			"show_hours": 1 if _bool(j["Show_Hours"]) else 0, "show_description": 1 if _bool(j["Show_Description"]) else 0,
			"show_details": 1 if _bool(j["Show_Details"]) else 0, "internal_notes": "\n".join(notes)})
		if hours or labour_inc:
			doc.append("labour", {"description": "Labour", "estimated_hours": flt(j["Estimated_Hours"]), "hours": hours,
				"rate": round(labour_inc / hours, 4) if (hours and not live) else rate_inc})
		if live:
			for row in job_parts.get(j["Job_No"], []):
				doc.append("parts", row)
			doc.insert()
			if doc.status != status:
				# Parts already allocated in EvoPOS go on as Fitted, which would start a Booked job; keep its status.
				frappe.db.set_value("Workshop Job", doc.name, "status", status, update_modified=False)
		else:
			# History: keep EvoPOS's own totals. The invoice itself stays in EvoPOS/Xero, so skip the
			# "use the Invoice button" check and the stock moves that a live job would make.
			doc.flags.ignore_validate = True
			doc.set_bike_label()
			doc.calculate_totals()
			doc.labour_total = labour_inc
			doc.parts_total = flt(j["Items_Total"])
			doc.grand_total = doc.labour_total + doc.parts_total
			if status == "Invoiced":
				doc.invoiced_on = (_date(j["Date_Invoiced"]) or _date(j["Date_Entered"]) or datetime.now()).date()
			doc.insert()
		if _date(j["Date_Entered"]):
			frappe.db.set_value("Workshop Job", doc.name, "creation", _date(j["Date_Entered"]), update_modified=False)
		have[j["Job_No"]] = doc.name
		report[f"jobs_{status}"] += 1
		if j.get("Master_Job_ID") not in ("", "0", None) and j["Master_Job_ID"] in by_id:
			parents.append((doc.name, by_id[j["Master_Job_ID"]]))


def import_open_purchase_orders(data_dir, suppliers, item_of, company):
	headers = [h for h in _rows(data_dir, 24) if h["Order_No"].isdigit() and OPEN_PO_RANGE[0] <= int(h["Order_No"]) <= OPEN_PO_RANGE[1]
		and h["Status"].upper() in ("ORDERED", "PARTIALRECEIVED", "HELD")]
	lines = defaultdict(list)
	for line in _rows(data_dir, 25):
		if line["Header_ID"]:
			lines[line["Header_ID"]].append(line)
	abbr = frappe.db.get_value("Company", company, "abbr")
	wh = frappe.db.get_single_value("Workshop Settings", "shop_warehouse") or f"Stores - {abbr}"
	for h in headers:
		with _record(f"purchase order {h['Order_No']}"):
			_import_po(h, lines, suppliers, item_of, company, wh)
	frappe.db.commit()


def _import_po(h, lines, suppliers, item_of, company, wh):
	if True:
		if frappe.db.exists("Purchase Order", {"evopos_order_no": h["Order_No"], "docstatus": ["<", 2]}):
			return
		supplier = suppliers.get(h["Supplier_ID"])
		todo = [l for l in lines.get(h["ID"], []) if flt(l["Qty"]) - flt(l["Received_Qty"]) > 0 and l["Status"].upper() not in ("CANCELLED", "RECEIVED", "COMPLETED")]
		if not supplier or not todo:
			warnings.append(f"Open PO {h['Order_No']} ({_text(h['Supplier_Name'])}, {h['Status']}) has no outstanding lines; not imported")
			report["open_pos_skipped"] += 1
			return
		eta = _date(h["ETA_Date"])
		sched = max(getdate(eta) if eta else getdate(), getdate())
		po = frappe.get_doc({"doctype": "Purchase Order", "supplier": supplier, "company": company, "evopos_order_no": h["Order_No"],
			"transaction_date": (_date(h["Order_Date"]) or datetime.now()).date(), "schedule_date": sched, "set_warehouse": wh,
			"taxes_and_charges": frappe.db.get_value("Purchase Taxes and Charges Template", {"company": company, "is_default": 1})
				or frappe.db.get_value("Purchase Taxes and Charges Template", {"company": company, "name": ["like", "AU Non Capital Purchase - GST%"]})})
		for l in todo:
			code = item_of.get(l["Part_ID"]) or MISC_ITEM
			po.append("items", {"item_code": code, "description": _text(l["Description"]) or code,
				"qty": flt(l["Qty"]) - flt(l["Received_Qty"]), "rate": flt(l["Cost"]), "schedule_date": sched, "warehouse": wh})
		po.flags.ignore_mandatory = True
		po.set_missing_values()
		po.calculate_taxes_and_totals()
		po.insert()
		if h["Status"].upper() != "HELD":
			po.submit()
		report["open_pos"] += 1


# ---------------------------------------------------------------- entry point
def _staff(data_dir):
	"""Staff names, kept out of the repo: staff.csv (columns ID,Name) in the data folder, if present."""
	path = os.path.join(data_dir, "staff.csv")
	if not os.path.exists(path):
		return {}
	with open(path, encoding="utf-8-sig", newline="") as f:
		return {r["ID"]: _text(r["Name"]) for r in csv.DictReader(f)}


def run(data_dir="/data", company=None):
	frappe.set_user("Administrator")
	frappe.flags.in_import = True
	frappe.flags.mute_emails = True
	company = company or frappe.defaults.get_global_default("company") or frappe.db.get_value("Company", {}, "name")
	report.clear()
	warnings.clear()
	ensure_custom_fields()
	ensure_misc_item(company)
	customers, suppliers = import_parties(data_dir)
	import_persons(data_dir, customers, suppliers)
	group_of = import_item_groups(data_dir)
	brands = import_brands(data_dir)
	item_of, parts = import_items(data_dir, suppliers, group_of, brands)
	jobs = _rows(data_dir, 17)
	job_parts, live_qty = _live_job_parts(data_dir, jobs, item_of)
	opening_stock(parts, item_of, live_qty, company)
	bikes = import_motorcycles(data_dir, customers)
	import_templates(data_dir)
	import_jobs(data_dir, jobs, customers, bikes, job_parts, _staff(data_dir))
	import_open_purchase_orders(data_dir, suppliers, item_of, company)
	frappe.db.commit()
	report.pop("_ops", None)
	out = os.path.join(data_dir, "import-report.txt")
	with open(out, "w") as f:
		for k in sorted(report):
			f.write(f"{k}: {round(report[k], 2) if isinstance(report[k], float) else report[k]}\n")
		f.write("\nWARNINGS\n" + "\n".join(warnings) + "\n")
	print(open(out).read()[:4000])
	return dict(report)
