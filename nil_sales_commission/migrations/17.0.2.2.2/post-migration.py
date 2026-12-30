from odoo import SUPERUSER_ID, api


def migrate(cr, version):
    """Use the policy already saved in Odoo; nothing to switch on by hand."""
    if not version:
        return
    env = api.Environment(cr, SUPERUSER_ID, {})
    env['nil.training.commission.policy']._nil_activate_automatic_ledger('Baraa Abo Saleh')
