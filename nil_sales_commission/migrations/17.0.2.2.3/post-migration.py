from odoo import SUPERUSER_ID, api


def migrate(cr, version):
    """Recalculate open rows: invoices are no longer split over courses."""
    if version:
        env = api.Environment(cr, SUPERUSER_ID, {})
        env['nil.sales.commission']._nil_refresh_settlement()
