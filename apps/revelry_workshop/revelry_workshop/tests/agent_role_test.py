"""Throwaway site only: checks the Claude Agent role can read but never submit/delete.
    bench --site test.local execute revelry_workshop.tests.agent_role_test.run"""

import frappe

from revelry_workshop.agent_role import ROLE, ensure_agent_role


def run():
	frappe.set_user("Administrator")
	ensure_agent_role()
	ensure_agent_role()  # idempotent
	email = "agent-test@example.com"
	if not frappe.db.exists("User", email):
		u = frappe.get_doc({"doctype": "User", "email": email, "first_name": "Agent", "send_welcome_email": 0})
		u.insert()
		u.add_roles(ROLE)
	frappe.set_user(email)
	for dt in ("Item", "Purchase Order", "Purchase Receipt", "Workshop Job", "Customer"):
		assert frappe.has_permission(dt, "read"), dt
		for p in ("create", "write", "submit", "cancel", "delete"):
			assert not frappe.has_permission(dt, p), (dt, p)
	assert not frappe.has_permission("Journal Entry", "read")
	assert frappe.get_list("Item", limit=1) is not None
	frappe.set_user("Administrator")
	print("AGENT ROLE OK", frappe.db.count("Custom DocPerm", {"role": ROLE}))
