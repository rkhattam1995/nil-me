"""Expose the same Invoiced calculation on existing ledger records.

Estimates are loaded from the last successful explicit refresh, never
recalculated during reads. They do not modify payable amounts, existing
commission records or the accounting entries behind paid commissions.
"""
from odoo import _, api, fields, models
from odoo.exceptions import UserError


class SalesCommission(models.Model):
    _inherit = 'nil.sales.commission'

    # Native payment status and invoice amounts; never infer payment from Posted.
    invoice_payment_state = fields.Selection(
        related='invoice_id.payment_state', string='Invoice Payment Status', readonly=True)
    invoice_payment_currency_id = fields.Many2one(
        related='invoice_id.currency_id', string='Invoice Currency', readonly=True)
    invoice_net_amount = fields.Monetary(
        related='invoice_id.amount_untaxed', currency_field='invoice_payment_currency_id',
        string='Net Invoice Amount', readonly=True)
    invoice_total_amount = fields.Monetary(
        related='invoice_id.amount_total', currency_field='invoice_payment_currency_id',
        string='Invoice Total', readonly=True)
    invoice_outstanding_amount = fields.Monetary(
        related='invoice_id.amount_residual', currency_field='invoice_payment_currency_id',
        string='Outstanding Amount', readonly=True)
    invoice_due_date = fields.Date(
        related='invoice_id.invoice_date_due', string='Invoice Due Date', readonly=True)
    invoice_settled_amount = fields.Monetary(
        compute='_compute_invoice_settled_amount', currency_field='invoice_payment_currency_id',
        string='Settled Amount', help='Invoice total less outstanding balance; includes reconciled credits.')

    @api.depends('invoice_id.amount_total', 'invoice_id.amount_residual', 'invoice_id.state')
    def _compute_invoice_settled_amount(self):
        for rec in self:
            rec.invoice_settled_amount = (
                rec.invoice_id.amount_total - rec.invoice_id.amount_residual
                if rec.invoice_id.state == 'posted' else 0.0)

    invoiced_policy_id = fields.Many2one(
        'nil.training.commission.policy', compute='_compute_invoiced_policy', string='Invoiced Policy')
    invoiced_currency_id = fields.Many2one(
        'res.currency', compute='_compute_invoiced_display', string='Calculation Currency')
    invoiced_basis = fields.Monetary(
        compute='_compute_invoiced_display', currency_field='invoiced_currency_id',
        string='Total Rate Card (USD)')
    invoiced_rate = fields.Float(compute='_compute_invoiced_display', string='Commission %')
    invoiced_amount = fields.Monetary(
        compute='_compute_invoiced_display', currency_field='invoiced_currency_id',
        string='Calculated Commission')
    invoiced_cumulative = fields.Monetary(
        compute='_compute_invoiced_display', currency_field='invoiced_currency_id',
        string='Total Invoiced USD')
    invoiced_status = fields.Char(compute='_compute_invoiced_display', string='Calculation Status')
    invoiced_notes = fields.Char(compute='_compute_invoiced_display', string='Calculation Notes')
    invoiced_refreshed_at = fields.Datetime(
        compute='_compute_invoiced_display', string='Last Invoiced Calculation')
    invoiced_has_result = fields.Boolean(compute='_compute_invoiced_display')
    invoiced_threshold_status = fields.Char(
        compute='_compute_invoiced_display', string='Overall Eligibility')
    invoiced_minimum_usd = fields.Monetary(
        compute='_compute_invoiced_display', currency_field='invoiced_currency_id',
        string='Minimum Invoiced for Payment USD')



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

    @api.depends('invoiced_policy_id', 'invoice_id', 'invoice_id.state',
                 'invoice_id.exclude_from_commission', 'state', 'active',
                 'lead_id.stage_id', 'lead_id.tag_ids',
                 'training_value', 'commission_rate', 'commission_amount', 'currency_id')
    def _compute_invoiced_display(self):
        # This read path intentionally does not call _calculate_invoiced_values,
        # create a wizard, search accounting history, or write any record.
        usd = self.env.ref('base.USD')
        policies = self.mapped('invoiced_policy_id')
        accessible = {
            p.id: p for p in policies if not (p.company_ids - self.env.user.company_ids)
        }
        caches = {pid: (p.ledger_cache_json or {}) for pid, p in accessible.items()}
        default_stages = self.env['crm.stage'].sudo().browse()
        if any(not p.invoiced_stage_ids for p in accessible.values()):
            default_stages = self.env['crm.stage'].sudo().search([('name', '=ilike', 'Invoiced')])
        completed_stages = self.env['crm.stage'].sudo().search([
            ('name', '=ilike', 'Completed%')])
        statuses = {'eligible': _('Invoiced estimate'), 'below': _('Invoiced estimate'),
                    'review': _('Needs review')}
        for rec in self:
            policy = rec.invoiced_policy_id
            rec.invoiced_cumulative = 0
            rec.invoiced_notes = False
            rec.invoiced_refreshed_at = False
            rec.invoiced_has_result = False
            rec.invoiced_threshold_status = False
            rec.invoiced_minimum_usd = 0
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
            if rec.state in ('excluded', 'cancelled') or not rec.active:
                rec.invoiced_status = _('Excluded or cancelled')
                continue
            if policy.id not in accessible:
                rec.invoiced_status = _('Needs review')
                rec.invoiced_notes = _('Access to all policy companies is required.')
                continue
            rec.invoiced_refreshed_at = policy.ledger_cache_date
            rec.invoiced_minimum_usd = policy.threshold_usd
            # Cheap current-scope checks: never display a cached commission
            # for a cancelled/excluded invoice or a lead moved out of Invoiced.
            if (rec.invoice_id.state != 'posted' or rec.invoice_id.exclude_from_commission
                    or rec.invoice_id in policy.excluded_invoice_ids
                    or (rec.lead_id and (
                        rec.lead_id in policy.excluded_lead_ids
                        or rec.lead_id.tag_ids & policy.excluded_tag_ids
                        or rec.lead_id.stage_id not in (
                            (policy.invoiced_stage_ids or default_stages) | completed_stages)))):
                rec.invoiced_notes = _('Invoice or project is outside the current Invoiced scope. Refresh the policy to update cumulative results.')
                continue
            if (not policy.ledger_cache_date
                    or caches[policy.id].get('_formula') != 'lcp_rate_card_v2'):
                rec.invoiced_status = _('Refresh required')
                rec.invoiced_notes = _('Run Calculate Invoiced to generate results. No estimate has been calculated yet.')
                continue
            row = caches[policy.id].get(str(rec.id))
            if not row or row.get('invoice_id') != rec.invoice_id.id:
                rec.invoiced_status = _('Not in last calculation')
                rec.invoiced_notes = _('No unique eligible result was saved for this ledger record. Refresh the policy to verify.')
                continue
            rec.invoiced_has_result = True
            rec.invoiced_basis = row['basis_usd']
            rec.invoiced_rate = row['commission_rate']
            rec.invoiced_amount = row['commission_usd']
            rec.invoiced_cumulative = row['cumulative_usd']
            rec.invoiced_status = statuses[row['status']]
            rec.invoiced_threshold_status = (
                _('Eligible on total invoicing') if row.get('payment_threshold_met') else
                _('Calculated — overall eligibility pending'))
            if row['status'] == 'review':
                rec.invoiced_threshold_status = _('Review required')
            rec.invoiced_notes = row['notes']

    def action_refresh_invoiced_estimate(self):
        self.ensure_one()
        if not self.invoiced_policy_id:
            raise UserError(_('No Invoiced policy applies to this commission.'))
        return self.invoiced_policy_id.action_open_preview()

    def _nil_guard_invoiced_settlement(self):
        if any(rec.invoiced_policy_id for rec in self):
            raise UserError(_('Invoiced estimates are not payable. The Completed settlement policy must be configured first.'))

    def action_approve(self):
        self._nil_guard_invoiced_settlement()
        return super().action_approve()

    def action_mark_paid(self):
        self._nil_guard_invoiced_settlement()
        return super().action_mark_paid()

