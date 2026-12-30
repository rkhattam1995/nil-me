from odoo import SUPERUSER_ID, api


def migrate(cr, version):
    """Recalculate open rows without the removed late-collection deduction."""
    if version:
        env = api.Environment(cr, SUPERUSER_ID, {})
        env['nil.sales.commission']._nil_refresh_settlement()
