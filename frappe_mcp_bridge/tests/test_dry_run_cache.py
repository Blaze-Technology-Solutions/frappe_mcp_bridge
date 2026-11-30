# Copyright (c) 2026, Blaze Technology Solutions and contributors
# For license information, please see license.txt

"""A dry run leaves the cache as it found it — `mcp/dry_run_cache`.

Redis is not part of the transaction a dry run rolls back. A handler that sets a
default and reads it again refilled the cache with the value the rollback then
discarded, and the site went on reading it (doxira.frappe.cloud, 2026-11-30).
"""

from types import SimpleNamespace

import frappe

from frappe_mcp_bridge.api import mcp as api
from frappe_mcp_bridge.mcp import dry_run_cache
from frappe_mcp_bridge.tests.utils import IntegrationTestCase

KEY = "mcp_bridge_test_dry_run_cache"


def _setting_handler(value):
	def handler(dry_run=None):
		frappe.db.set_default(KEY, value)
		# Read it back inside the dry run: this is what fills the cache.
		return frappe.db.get_default(KEY)

	return SimpleNamespace(handler=handler)


class TestDryRunCache(IntegrationTestCase):
	def setUp(self):
		frappe.db.set_default(KEY, "0")

	def tearDown(self):
		frappe.db.sql("delete from `tabDefaultValue` where defkey = %s", KEY)
		frappe.clear_cache()

	def test_a_default_set_in_a_dry_run_is_not_served_afterwards(self):
		inside = api._run(_setting_handler("1"), {"dry_run": True}, True)

		self.assertEqual(inside, "1")
		self.assertEqual(frappe.db.get_value("DefaultValue", {"defkey": KEY}, "defvalue"), "0")
		self.assertEqual(frappe.db.get_default(KEY), "0")

	def test_a_live_run_keeps_its_value(self):
		api._run(_setting_handler("1"), {}, False)

		self.assertEqual(frappe.db.get_default(KEY), "1")

	def test_the_cache_is_restored_when_the_handler_raises(self):
		def handler(dry_run=None):
			frappe.db.set_default(KEY, "1")
			frappe.db.get_default(KEY)
			raise frappe.ValidationError("refused")

		with self.assertRaises(frappe.ValidationError):
			api._run(SimpleNamespace(handler=handler), {"dry_run": True}, True)

		self.assertEqual(frappe.db.get_default(KEY), "0")

	def test_the_recorders_come_off_after_the_dry_run(self):
		api._run(_setting_handler("1"), {"dry_run": True}, True)

		for cache in dry_run_cache._caches():
			for method in dry_run_cache._WRITERS:
				self.assertNotIn(method, cache.__dict__, method)

	def test_writes_outside_a_dry_run_are_not_recorded(self):
		with dry_run_cache.journal() as keys:
			pass
		frappe.cache.set_value(KEY, "x")

		self.assertEqual(keys, set())
		frappe.cache.delete_value(KEY)

	def test_a_nested_journal_hands_its_keys_to_the_outer_one(self):
		with dry_run_cache.journal() as outer:
			with dry_run_cache.journal() as inner:
				frappe.cache.set_value(KEY, "x")

		self.assertTrue(inner)
		self.assertTrue(inner <= outer)
		frappe.cache.delete_value(KEY)
