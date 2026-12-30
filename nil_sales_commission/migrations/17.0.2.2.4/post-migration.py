from odoo import SUPERUSER_ID, api


def migrate(cr, version):
    """This salesperson is paid in SAR at the fixed 3.75 rate."""
    if version:
        env = api.Environment(cr, SUPERUSER_ID, {})
        env['nil.training.commission.policy']._nil_set_payout(
            'Baraa Abo Saleh', env.ref('base.SAR'), 3.75)
