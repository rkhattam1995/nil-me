"""Expose the same Invoiced calculation on existing ledger records.

Estimates are read-only and do not modify payable amounts, existing
commission records or the accounting entries behind paid commissions.
"""
from odoo import _, api, fields, models
from odoo.exceptions import UserError


class SalesCommission(models.Model):
    _inherit = 'nil.sales.commission'

    invoiced_policy_id = fields.Many2one(
        'nil.training.commission.policy', compute='_compute_invoiced_policy', string='Invoiced Policy')
    invoiced_currency_id = fields.Many2one(
        'res.currency', compute='_compute_invoiced_display', string='Calculation Currency')
    invoiced_basis = fields.Monetary(
        compute='_compute_invoiced_display', currency_field='invoiced_currency_id',
        string='Commission Basis')
    invoiced_rate = fields.Float(compute='_compute_invoiced_display', string='Commission %')
    invoiced_amount = fields.Monetary(
        compute='_compute_invoiced_display', currency_field='invoiced_currency_id',
        string='Commission / Estimate')
    invoiced_cumulative = fields.Monetary(
        compute='_compute_invoiced_display', currency_field='invoiced_currency_id',
        string='Cumulative Invoiced USD')
    invoiced_status = fields.Char(compute='_compute_invoiced_display', string='Calculation Status')
    invoiced_notes = fields.Char(compute='_compute_invoiced_display', string='Calculation Notes')

    @api.depends('invoice_id.invoice_date', 'invoice_id.company_id', 'salesperson_id', 'state')
    def _compute_invoiced_policy(self):
        policies = self.env['nil.training.commission.policy'].search([
            ('salesperson_id', 'in', self.mapped('salesperson_id').ids),
        ])
        for rec in self:
            date = rec.invoice_id.invoice_date
            matches = policies.filtered(lambda p:
                rec.invoice_id and date and p.salesperson_id == rec.salesperson_id
                and rec.invoice_id.company_id in p.company_ids
                and p.date_from <= date <= p.date_to)
            # Paid historical commission amounts are never replaced by estimates.
            rec.invoiced_policy_id = matches[:1] if rec.state != 'paid' else False

    @api.depends('invoiced_policy_id', 'invoice_id', 'invoice_id.state', 'state',
                 'training_value', 'commission_rate', 'commission_amount', 'currency_id')
    def _compute_invoiced_display(self):
        usd = self.env.ref('base.USD')
        Preview = self.env['nil.training.commission.preview']
        calculations = {}
        # One calculation per policy per ORM batch; no transient rows are written.
        for policy in self.mapped('invoiced_policy_id'):
            if policy.company_ids - self.env.user.company_ids:
                calculations[policy.id] = (None, {})
                continue
            wizard = Preview.new({'policy_id': policy.id})
            rows, totals = wizard._calculate_invoiced_values()
            invoices = self.env['account.move'].sudo().browse([row['invoice_id'] for row in rows])
            by_invoice = {inv.id: Preview._key(inv) for inv in invoices}
            rows_by_key = {by_invoice[row['invoice_id']]: row for row in rows}
            # Existing historical duplicates must not display an estimate twice.
            Ledger = self.sudo().with_context(allowed_company_ids=policy.company_ids.ids)
            ledger_rows = Ledger.search([
                ('active', '=', True), ('invoice_id', '!=', False),
                ('salesperson_id', '=', policy.salesperson_id.id),
                ('company_id', 'in', policy.company_ids.ids),
                ('invoice_id.invoice_date', '>=', policy.date_from),
                ('invoice_id.invoice_date', '<=', policy.date_to),
                ('state', 'not in', ['excluded', 'cancelled']),
            ], order='id')
            canonical = {}
            for ledger in ledger_rows:
                key = Preview._key(ledger.invoice_id)
                canonical.setdefault(key, ledger.id)
            calculations[policy.id] = (rows_by_key, canonical)

        statuses = {'eligible': _('Invoiced estimate'), 'below': _('Below minimum'),
                    'review': _('Needs review')}
        for rec in self:
            policy = rec.invoiced_policy_id
            rec.invoiced_cumulative = 0
            rec.invoiced_notes = False
            if not policy:
                rec.invoiced_currency_id = rec.currency_id
                rec.invoiced_basis = rec.training_value
                rec.invoiced_rate = rec.commission_rate
                rec.invoiced_amount = rec.commission_amount
                rec.invoiced_status = _('Paid (historical)') if rec.state == 'paid' else _('Legacy calculation')
                continue
            rec.invoiced_currency_id = usd
            rec.invoiced_basis = rec.invoiced_rate = rec.invoiced_amount = 0
            rec.invoiced_status = _('Outside Invoiced scope')
            if rec.state in ('excluded', 'cancelled'):
                rec.invoiced_status = _('Excluded or cancelled')
                continue
            rows, canonical = calculations[policy.id]
            if rows is None:
                rec.invoiced_status = _('Needs review')
                rec.invoiced_notes = _('Access to all policy companies is required.')
                continue
            key = Preview._key(rec.invoice_id)
            if canonical.get(key) != rec.id:
                rec.invoiced_status = _('Duplicate / inactive ledger entry')
                continue
            row = rows.get(key)
            if not row:
                rec.invoiced_notes = _('Not a posted eligible Training invoice in the Invoiced stage, or explicitly excluded.')
                continue
            rec.invoiced_basis = row['basis_usd']
            rec.invoiced_rate = row['commission_rate']
            rec.invoiced_amount = row['commission_usd']
            rec.invoiced_cumulative = row['cumulative_usd']
            rec.invoiced_status = statuses[row['status']]
            rec.invoiced_notes = row['notes']

    def _nil_guard_invoiced_settlement(self):
        if any(rec.invoiced_policy_id for rec in self):
            raise UserError(_('Invoiced estimates are not payable. The Completed settlement policy must be configured first.'))

    def action_approve(self):
        self._nil_guard_invoiced_settlement()
        return super().action_approve()

    def action_mark_paid(self):
        self._nil_guard_invoiced_settlement()
        return super().action_mark_paid()
