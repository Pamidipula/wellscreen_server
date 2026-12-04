import frappe
from frappe.tests.utils import FrappeTestCase

from healthcare.healthcare.hospital import (
	assign_user_to_hospital,
	create_hospital,
	get_user_hospitals,
	is_hospital_super_admin,
)


class TestHospital(FrappeTestCase):
	def test_administrator_is_super_admin(self):
		self.assertTrue(is_hospital_super_admin("Administrator"))

	def test_create_hospital_and_assign_user(self):
		hospital_name = "_Test Multi Hospital"
		if frappe.db.exists("Company", hospital_name):
			hospital = hospital_name
		else:
			hospital = create_hospital(hospital_name, "TMH", country="India", default_currency="INR")

		self.assertTrue(frappe.db.exists("Company", hospital))
		self.assertTrue(
			frappe.db.exists("Healthcare Service Unit", {"company": hospital, "is_group": 1})
		)

		user = "_test_hospital_user@example.com"
		if not frappe.db.exists("User", user):
			frappe.get_doc(
				{
					"doctype": "User",
					"email": user,
					"first_name": "Hospital",
					"last_name": "User",
					"send_welcome_email": 0,
				}
			).insert(ignore_permissions=True)

		assign_user_to_hospital(user, hospital)
		self.assertIn(hospital, get_user_hospitals(user))
		self.assertTrue(is_hospital_super_admin("Administrator"))
		self.assertGreaterEqual(len(get_user_hospitals("Administrator")), 1)
