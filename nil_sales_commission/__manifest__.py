{
    'name': 'NIL Sales Commission',
    'version': '17.0.2.2.5',
    'category': 'CRM',
    'summary': 'Invoice-based sales commission ledger',
    'description': """
NIL Sales Commission
====================
- Creates one commission record per posted customer invoice dated after 31-May-2026.
- Automatically backfills existing eligible invoices on module install/upgrade.
- Archives historical duplicate commission rows even when different invoice records have the same invoice number, company, customer, date and currency, without changing payments.
- Legacy commission amounts remain unchanged; configured Invoiced policies use original LCP Rate Card for both Cash and CLC.
- Completed CRM leads appear in the ledger: commission = (training price - PO) x rate.
- Automatic policies: payable course commissions from collected invoices only (CLC on Rate Card, Cash on invoiced amount), approved or rejected by a manager.
- Pending commissions have no accounting entry.
- Marking a commission as Paid creates and posts the accounting journal entry.
- Ruba commission is disabled and hidden from ledger and analysis.
- LCP cost and profit details are displayed read-only.
- Detailed commission ledger and pivot analysis.
- Live original-CRM LCP details and configurable Invoiced Training estimates (USD). Ledger estimates are loaded from the last explicit successful calculation, without rescanning invoices during reads.
- Access is restricted to the dedicated NIL Commission Manager group.
    """,
    'author': 'NIL ME',
    'license': 'LGPL-3',
    'depends': [
        'crm',
        'sale_crm',
        'account',
        'invoice_training_details',
    ],
    'data': [
        'security/commission_security.xml',
        'security/ir.model.access.csv',
        'data/commission_sequence.xml',
        'data/commission_backfill.xml',
        'views/sales_commission_views.xml',
        'views/crm_lead_views.xml',
        'views/training_invoiced_policy_views.xml',
        'data/completed_commission.xml',
        'data/policy_settlement.xml',
    ],
    'installable': True,
    'application': False,
    'auto_install': False,
}


