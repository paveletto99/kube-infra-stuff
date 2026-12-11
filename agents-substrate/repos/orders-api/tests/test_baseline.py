"""Baseline smoke tests verifying package layout stays importable on main."""

import importlib
import unittest

import orders_api


class BaselinePackageTests(unittest.TestCase):
    def test_all_ten_task_modules_are_importable(self):
        self.assertEqual(len(orders_api.__all__), 10)
        for mod_name in orders_api.__all__:
            mod = importlib.import_module(f"orders_api.{mod_name}")
            self.assertIsNotNone(mod)


if __name__ == "__main__":
    unittest.main()
