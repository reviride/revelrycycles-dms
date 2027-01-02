# Copyright (c) 2027, Revelry Cycles
# License: GPLv3
"""The "Claude Agent" role for the API user that agents log in as.

Applied on every migrate, so this list is the single source of truth. The role can read the documents
below and, where listed in DRAFT, create and edit drafts. It never gets Submit, Cancel, Amend or Delete,
so whatever an agent does must be checked and submitted by a person. Permission level 0 only, so
managers-only fields (licence numbers, dates of birth) stay hidden."""

import frappe

ROLE = "Claude Agent"

READ = [
	# stock and items
	"Item", "Item Group", "Item Price", "Brand", "UOM", "Price List", "Warehouse", "Bin", "Stock Ledger Entry",
	"Stock Entry", "Stock Reconciliation",
	# parties
	"Supplier", "Customer", "Contact", "Address",
	# buying
	"Material Request", "Purchase Order", "Purchase Receipt", "Purchase Invoice",
	"Purchase Taxes and Charges Template", "Buying Settings",
	# selling
	"Sales Order", "Delivery Note", "Sales Invoice", "Payment Entry",
	# workshop
	"Workshop Job", "Workshop Job Template", "Motorcycle", "Workshop Settings",
	"Company",
]

# Drafts the receiving agent may create and edit. Empty until the agents are switched on.
DRAFT = []

NEVER = ("submit", "cancel", "amend", "delete")


def ensure_agent_role():
	from frappe.permissions import add_permission, update_permission_property

	if not frappe.db.exists("Role", ROLE):
		frappe.get_doc({"doctype": "Role", "role_name": ROLE, "desk_access": 1}).insert(ignore_permissions=True)
	for dt in READ + [d for d in DRAFT if d not in READ]:
		if not frappe.db.exists("DocType", dt):
			continue
		if not frappe.db.exists("Custom DocPerm", {"parent": dt, "role": ROLE, "permlevel": 0}):
			add_permission(dt, ROLE, 0)
		draft = dt in DRAFT
		wanted = {"read": 1, "report": 1, "export": 0, "print": 1, "email": 0, "share": 0,
			"create": int(draft), "write": int(draft), **{k: 0 for k in NEVER}}
		current = frappe.db.get_value("Custom DocPerm", {"parent": dt, "role": ROLE, "permlevel": 0}, list(wanted), as_dict=True)
		for prop, val in wanted.items():
			if current is None or int(current.get(prop) or 0) != val:
				update_permission_property(dt, ROLE, 0, prop, val)
	# Anything this role was given that is no longer listed loses it.
	for name, dt in frappe.get_all("Custom DocPerm", filters={"role": ROLE}, fields=["name", "parent"], as_list=True):
		if dt not in READ and dt not in DRAFT:
			frappe.delete_doc("Custom DocPerm", name, ignore_permissions=True)
			frappe.clear_cache(doctype=dt)
