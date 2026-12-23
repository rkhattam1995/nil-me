"""Pure unit tests runnable without an Odoo registry."""
import importlib.util
import pathlib
import unittest

file = pathlib.Path(__file__).resolve().parents[1] / 'models' / 'training_invoiced_engine.py'
spec = importlib.util.spec_from_file_location('training_invoiced_engine', file)
engine = importlib.util.module_from_spec(spec)
spec.loader.exec_module(engine)


class TestTrainingInvoicedEngine(unittest.TestCase):
    def test_split_rate_card_is_not_repeated(self):
        first = engine.allocate_rate_card(600, 1500, 1200, 0)
        second = engine.allocate_rate_card(900, 1500, 1200, first)
        self.assertAlmostEqual(first, 480)
        self.assertAlmostEqual(second, 720)
        self.assertAlmostEqual(first + second, 1200)
        self.assertEqual(engine.allocate_rate_card(1500, 1500, 1200, first + second), 0)

    def test_full_quantity_rounding_does_not_reduce_card(self):
        self.assertEqual(engine.allocate_rate_card(999.97, 1000, 1200, 0,
                                                   full_quantity=True), 1200)
        self.assertEqual(engine.allocate_rate_card(999.97, 1000, 1200, 400,
                                                   full_quantity=True), 800)
        self.assertEqual(engine.allocate_rate_card(499.985, 1000, 1200, 0,
                                                   full_quantity=True, refund_factor=.5), 600)

    def test_partial_credit(self):
        self.assertAlmostEqual(engine.net_refund_factor(2000, 500), .75)
        self.assertEqual(engine.net_refund_factor(2000, 2500), 0)

    def test_missing_card_or_contract_requires_review(self):
        self.assertIsNone(engine.allocate_rate_card(100, 0, 100, 0))
        self.assertIsNone(engine.allocate_rate_card(100, 100, 0, 0))

    def test_tiers(self):
        args = (20, 50, 1, 3, 4)
        self.assertEqual(engine.commission_rate(19.99, *args), 1)
        self.assertEqual(engine.commission_rate(20, *args), 3)
        self.assertEqual(engine.commission_rate(49.99, *args), 3)
        self.assertEqual(engine.commission_rate(50, *args), 4)
        self.assertIsNone(engine.commission_rate(None, *args))

    def test_threshold_modes(self):
        self.assertFalse(engine.threshold_eligible(200, 600, 500))
        self.assertTrue(engine.threshold_eligible(500, 600, 500))
        self.assertTrue(engine.threshold_eligible(200, 600, 500, True))


if __name__ == '__main__':
    unittest.main()
