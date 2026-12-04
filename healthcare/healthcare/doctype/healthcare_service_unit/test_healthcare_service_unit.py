# -*- coding: utf-8 -*-
# Copyright (c) 2018, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt
import frappe
from frappe.desk.treeview import get_all_nodes
from frappe.tests.utils import FrappeTestCase


class TestHealthcareServiceUnit(FrappeTestCase):
	def test_create_company_should_create_root_service_unit(self):
		company = frappe.get_doc(
			{
				"doctype": "Company",
				"company_name": "Test Hospital",
				"country": "India",
				"default_currency": "INR",
			}
		)
		try:
			company = company.insert()
		except frappe.exceptions.DuplicateEntryError:
			pass
		filters = {"company": company.name, "parent_healthcare_service_unit": None}
		root_service_unit = frappe.db.exists("Healthcare Service Unit", filters)
		self.assertTrue(root_service_unit)

	def test_get_all_nodes_for_service_unit_tree(self):
		company = _ensure_test_hospital()
		result = get_all_nodes(
			doctype="Healthcare Service Unit",
			label="All Healthcare Service Units",
			parent="All Healthcare Service Units",
			tree_method="healthcare.healthcare.utils.get_children",
			company=company.name,
			is_root=True,
		)

		self.assertTrue(result)
		self.assertEqual(result[0]["parent"], "All Healthcare Service Units")
		root_values = [node["value"] for node in result[0]["data"]]
		self.assertTrue(any(value.startswith("All Healthcare Service Units") for value in root_values))

	def test_get_all_nodes_without_company(self):
		_ensure_test_hospital()
		result = get_all_nodes(
			doctype="Healthcare Service Unit",
			label="All Healthcare Service Units",
			parent="All Healthcare Service Units",
			tree_method="healthcare.healthcare.utils.get_children",
			company=None,
			is_root=True,
		)

		self.assertTrue(result)
		self.assertEqual(result[0]["parent"], "All Healthcare Service Units")


def _ensure_test_hospital():
	if frappe.db.exists("Company", "Test Hospital"):
		return frappe.get_doc("Company", "Test Hospital")

	try:
		return frappe.get_doc(
			{
				"doctype": "Company",
				"company_name": "Test Hospital",
				"country": "India",
				"default_currency": "INR",
			}
		).insert()
	except frappe.exceptions.DuplicateEntryError:
		return frappe.get_doc("Company", "Test Hospital")
