"""Automatic, collected-only course commissions driven by a private policy.

A policy with "Automatic Ledger" enabled becomes the only commission rule of
its salesperson. Rates, margins and minimums stay in the Odoo database; none
of them, nor any employee name, belongs in this file.

  * CLC training : basis = LCP Rate Card (share that was invoiced)
  * Cash training: basis = untaxed amount invoiced to the customer
  * The LCP profit margin selects the rate.
  * Only fully collected projects reach the ledger, as Draft, for a manager
    to approve or reject. Paid rows are never changed.
"""
import logging

from dateutil.relativedelta import relativedelta

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError

from .training_invoiced_engine import late_factor

_logger = logging.getLogger(__name__)

CRON_XMLID = 'nil_sales_commission.ir_cron_policy_settlement'


class TrainingCommissionPolicy(models.Model):
    _inherit = 'nil.training.commission.policy'

    auto_ledger = fields.Boolean(
        string='Automatic Ledger',
        help='Calculate payable commissions of fully collected course invoices '
             'automatically. Replaces every other commission rule of this salesperson.')
    late_deduction_pct = fields.Float(
        string='Late Collection Deduction (% per month)', default=20.0,
        help='Deducted from the commission for every full month between the '
             'invoice due date and the date it was fully collected.')

    payout_currency_id = fields.Many2one(
        'res.currency', string='Paid In',
        help='Currency the salesperson is paid in. Empty: AED at 3.6725.')
    payout_rate = fields.Float(
        string='Fixed Rate per USD', digits=(12, 6),
        help='The commission is multiplied by this rate. Invoices already in '
             'this currency are not converted at any other rate.')

    @api.constrains('payout_currency_id', 'payout_rate')
    def _check_payout(self):
        if any(p.payout_currency_id and p.payout_rate <= 0 for p in self):
            raise ValidationError(_('Enter the fixed rate of the payout currency.'))

    @api.constrains('late_deduction_pct')
    def _check_late_deduction(self):
        if any(not 0 <= p.late_deduction_pct <= 100 for p in self):
            raise ValidationError(_('The late deduction must be between 0 and 100.'))

    @api.model_create_multi
    def create(self, vals_list):
        policies = super().create(vals_list)
        if any(policies.mapped('auto_ledger')):
            self._nil_trigger_settlement()
        return policies

    def write(self, vals):
        result = super().write(vals)
        if any(self.mapped('auto_ledger')) and set(vals) - {
                'ledger_cache_json', 'ledger_cache_date'}:
            self._nil_trigger_settlement()
        return result

    @api.model
    def _nil_activate_automatic_ledger(self, salesperson_name):
        """Switch the saved policies of one salesperson to automatic."""
        normalize = self.env['nil.sales.commission']._nil_normalize_name
        policies = self.sudo().search([('auto_ledger', '=', False)]).filtered(
            lambda p: normalize(p.salesperson_id.name) == normalize(salesperson_name))
        late = self.default_get(['late_deduction_pct'])['late_deduction_pct']
        for policy in policies:
            policy.write({
                'auto_ledger': True,
                'late_deduction_pct': policy.late_deduction_pct or late,
            })
        self.env['nil.sales.commission']._nil_refresh_settlement()
        return policies

    @api.model
    def _nil_set_payout(self, salesperson_name, currency, rate):
        normalize = self.env['nil.sales.commission']._nil_normalize_name
        policies = self.sudo().search([('payout_currency_id', '=', False)]).filtered(
            lambda p: normalize(p.salesperson_id.name) == normalize(salesperson_name))
        if policies:
            if not currency.active:
                currency.sudo().active = True
            policies.write({'payout_currency_id': currency.id, 'payout_rate': rate})
        self.env['nil.sales.commission']._nil_refresh_settlement()

    @api.model
    def _nil_trigger_settlement(self):
        cron = self.env.ref(CRON_XMLID, raise_if_not_found=False)
        if cron:
            cron.sudo()._trigger()

    def action_refresh_ledger(self):
        self.ensure_one()
        self.check_access_rights('write')
        self.env['nil.sales.commission']._nil_refresh_settlement(self.salesperson_id)
        return self.env['ir.actions.actions']._for_xml_id(
            'nil_sales_commission.action_sales_commission')


class SalesCommission(models.Model):
    _inherit = 'nil.sales.commission'

    settlement_policy_id = fields.Many2one(
        'nil.training.commission.policy', string='Commission Policy',
        readonly=True, copy=False, index=True, ondelete='set null')
    settlement_hidden = fields.Boolean(
        string='Not Collected or Out of Policy', readonly=True, copy=False, index=True)
    settlement_ready = fields.Boolean(readonly=True, copy=False)
    settlement_margin = fields.Float(
        string='Policy Margin (%)', readonly=True, copy=False)
    settlement_collected_date = fields.Date(
        string='Collected On', readonly=True, copy=False)
    settlement_late_months = fields.Integer(
        string='Months Late', readonly=True, copy=False)
    # Copied from the policy, so a later policy change never alters history.
    payout_policy_currency_id = fields.Many2one(
        'res.currency', readonly=True, copy=False)
    payout_policy_rate = fields.Float(digits=(12, 6), readonly=True, copy=False)
    payout_currency_id = fields.Many2one(
        'res.currency', string='Paid In', compute='_compute_payout', compute_sudo=True)
    payout_rate = fields.Float(
        string='Exchange Rate', digits=(12, 4), compute='_compute_payout', compute_sudo=True)
    payout_amount = fields.Monetary(
        string='Amount to Pay', currency_field='payout_currency_id',
        compute='_compute_payout', compute_sudo=True)
    settlement_note = fields.Char(string='Policy Notes', readonly=True, copy=False)

    def _nil_payout_terms(self):
        self.ensure_one()
        if self.payout_policy_currency_id and self.payout_policy_rate:
            return self.payout_policy_currency_id, self.payout_policy_rate
        return super()._nil_payout_terms()

    @api.depends('commission_amount', 'payout_policy_currency_id', 'payout_policy_rate')
    def _compute_payout(self):
        for rec in self:
            currency, rate = rec._nil_payout_terms()
            rec.payout_currency_id = currency
            rec.payout_rate = rate
            rec.payout_amount = (rec.commission_amount or 0.0) * rate

    # ---------------------------------------------------------------- rules

    @api.model
    def _nil_settlement_policies(self, users=None):
        domain = [('auto_ledger', '=', True)]
        if users is not None:
            domain.append(('salesperson_id', 'in', users.ids))
        return self.env['nil.training.commission.policy'].sudo().search(domain)

    @api.model
    def _nil_uses_settlement_policy(self, user):
        return bool(user and self._nil_settlement_policies(user))

    @api.model
    def _nil_get_fixed_salesperson_rate(self, salesperson):
        if self._nil_uses_settlement_policy(salesperson):
            return 0.0
        return super()._nil_get_fixed_salesperson_rate(salesperson)

    @api.depends('settlement_policy_id')
    def _compute_invoiced_policy(self):
        super()._compute_invoiced_policy()
        for rec in self:
            # The ledger row itself holds the payable figures.
            if rec.invoiced_policy_id.auto_ledger:
                rec.invoiced_policy_id = False

    # -------------------------------------------------------------- refresh

    @api.model
    def _nil_refresh_settlement(self, users=None):
        """Recalculate the ledger of every salesperson on an automatic policy."""
        policies = self._nil_settlement_policies(users)
        for user in policies.salesperson_id:
            # One salesperson's data problem must not stop the others.
            try:
                with self.env.cr.savepoint():
                    self._nil_refresh_settlement_user(
                        user, policies.filtered(lambda p: p.salesperson_id == user))
            except Exception:
                if users is not None:
                    raise
                _logger.exception('Commission policy refresh failed for user %s', user.id)
        return True

    @api.model
    def _nil_refresh_settlement_user(self, user, policies):
        companies = self.env['res.company'].sudo().search([]).ids
        Commission = self.sudo().with_context(
            allowed_company_ids=companies, nil_auto_sync=True)
        kept = Commission.browse()
        for policy in policies:
            preview = self.env['nil.training.commission.preview'].sudo().new(
                {'policy_id': policy.id})
            for line in preview._calculate_invoiced_values(check_access=False)[0]:
                invoice = Commission.env['account.move'].browse(line['invoice_id'])
                kept |= Commission._nil_settle_invoice(policy, invoice, line)

        # Everything else still open for this salesperson is not payable now.
        # Kept as hidden records: collected later, they come back as Draft.
        stale = Commission.search([
            ('salesperson_id', '=', user.id), ('state', 'in', ('draft', 'pending')),
            '|', ('invoice_id', '!=', False), ('auto_key', '=', 'completed'),
        ]) - kept
        if stale:
            stale.write({
                'state': 'cancelled', 'settlement_hidden': True, 'settlement_ready': False})

    @api.model
    def _nil_settle_invoice(self, policy, invoice, line):
        """Create or refresh one row; returns it when it belongs in the ledger."""
        Commission = self.with_context(active_test=False)
        row = self._nil_existing_invoice_commission(invoice) or Commission.search([
            ('invoice_id', '=', invoice.id), ('auto_key', '=', 'salesperson')], limit=1)

        if row and not row.active and row.state == 'paid':
            return self.browse()
        if row.state == 'paid':
            self._nil_flag_paid_difference(row, invoice, line)
            return row
        if row.state == 'excluded' and not row.excluded_by_invoice:
            return row  # Rejected by management: stays rejected.
        if (row and row.salesperson_id != policy.salesperson_id
                and not row.auto_key):
            return self.browse()  # Manual decision in favour of someone else.
        if not invoice._nil_project_collected():
            return self.browse()

        collected = invoice._nil_collection_date()
        due = invoice.invoice_date_due or invoice.invoice_date
        months = 0
        if collected > due:
            delta = relativedelta(collected, due)
            months = delta.years * 12 + delta.months
        rate = line['commission_rate'] * late_factor(months, policy.late_deduction_pct)

        notes = [str(line['notes'])] if line['notes'] else []
        if line['status'] == 'review':
            notes.insert(0, _('Needs review:'))
        else:
            if months and policy.late_deduction_pct and line['commission_rate']:
                notes.append(_('%(rate)g%% reduced: collected %(months)s month(s) late.',
                               rate=line['commission_rate'], months=months))
            if not line['commission_rate']:
                notes.append(_('Margin is below the commission range.'))
            if not line['payment_threshold_met']:
                notes.append(_('Minimum invoicing not reached yet.'))

        values = {
            'invoice_id': invoice.id,
            'lead_id': invoice._nil_get_commission_lead().id,
            'salesperson_id': policy.salesperson_id.id,
            'customer_id': invoice.partner_id.id,
            'company_id': invoice.company_id.id,
            'currency_id': policy.currency_id.id,
            'commission_date': invoice.invoice_date,
            'training_value': line['basis_usd'],
            'commission_rate': rate,
            'auto_key': 'salesperson',
            'settlement_policy_id': policy.id,
            'payout_policy_currency_id': policy.payout_currency_id.id,
            'payout_policy_rate': policy.payout_rate,
            'settlement_hidden': False,
            'settlement_ready': bool(
                line['status'] != 'review' and line['payment_threshold_met'] and rate > 0),
            'settlement_margin': line['margin_pct'],
            'settlement_collected_date': collected,
            'settlement_late_months': months,
            'settlement_note': ' '.join(notes) or False,
        }
        if not row:
            return self.create(dict(values, state='draft'))

        # An approval only covers the figures that were approved.
        changed = (
            row.settlement_policy_id != policy
            or row.salesperson_id != policy.salesperson_id
            or row.currency_id != policy.currency_id
            or abs(row.training_value - values['training_value']) >= 0.005
            or abs(row.commission_rate - rate) >= 1e-6
            or not values['settlement_ready'])
        if row.state != 'pending' or changed:
            values['state'] = 'draft'
        values.update(active=True, excluded_by_invoice=False)
        row.write(values)
        return row

    @api.model
    def _nil_flag_paid_difference(self, row, invoice, line):
        """Paid commissions are history. Only tell the manager about credits."""
        if row.settlement_policy_id and invoice._nil_commission_credit_notes() \
                and line['basis_usd'] < row.training_value - 0.01:
            note = _('Credit note after payment: review this paid commission.')
            if row.settlement_note != note:
                row.write({'settlement_note': note})

    # ------------------------------------------------------------- approval

    def _nil_guard_settlement(self):
        for rec in self:
            if not rec._nil_uses_settlement_policy(rec.salesperson_id):
                continue
            if rec.auto_key == 'completed':
                raise UserError(_('This salesperson is paid on collected invoices only.'))
            if rec.invoice_id and not rec.settlement_ready:
                raise UserError(
                    rec.settlement_note
                    or _('This invoice is not collected or not covered by the policy.'))

    def _nil_refresh_before_decision(self):
        users = self.salesperson_id.filtered(self._nil_uses_settlement_policy)
        if users:
            self._nil_refresh_settlement(users)

    def action_approve(self):
        self._nil_refresh_before_decision()
        self._nil_guard_settlement()
        return super().action_approve()

    def action_mark_paid(self):
        self._nil_refresh_before_decision()
        self._nil_guard_settlement()
        if self.filtered(lambda r: r.settlement_policy_id and r.state == 'draft'):
            raise UserError(_('The calculation changed after approval. Approve it again.'))
        return super().action_mark_paid()

    # ------------------------------------------------------------ old rules

    @api.model
    def _nil_sync_one_completed_lead(self, lead):
        """No profit-based Completed commission next to an automatic policy."""
        if not self._nil_uses_settlement_policy(lead.user_id):
            return super()._nil_sync_one_completed_lead(lead)
        self.search([
            ('lead_id', '=', lead.id), ('auto_key', '=', 'completed'),
            ('state', 'in', ('draft', 'pending')),
        ]).write({'state': 'cancelled', 'settlement_hidden': True})

    @api.depends('settlement_policy_id', 'settlement_note', 'settlement_ready')
    def _compute_invoiced_display(self):
        super()._compute_invoiced_display()
        for rec in self:
            if rec.settlement_policy_id and rec.state != 'paid':
                rec.invoiced_status = (
                    _('Ready for approval') if rec.settlement_ready else _('Not payable'))
                rec.invoiced_notes = rec.settlement_note


class TrainingCourse(models.Model):
    _inherit = 'training.course'

    def _nil_commission_net_price(self):
        self.ensure_one()
        price = self.price or 0.0
        if self.payment_method == 'cash':
            price /= 1.0 + (self.lcp_vat_rate or 0.0) / 100.0
        return price


class AccountPartialReconcile(models.Model):
    _inherit = 'account.partial.reconcile'

    @api.model_create_multi
    def create(self, vals_list):
        """A collected invoice updates the ledger right away."""
        partials = super().create(vals_list)
        moves = (partials.debit_move_id | partials.credit_move_id).move_id
        users = self.env['nil.sales.commission']._nil_settlement_policies().salesperson_id
        if any(m.move_type == 'out_invoice' and m.sudo().invoice_user_id in users for m in moves):
            self.env['nil.training.commission.policy']._nil_trigger_settlement()
        return partials


class AccountMove(models.Model):
    _inherit = 'account.move'

    def _nil_sync_sales_commission(self):
        """Invoices of a policy salesperson never use the fixed-rate rules."""
        Commission = self.env['nil.sales.commission'].sudo()
        users = Commission._nil_settlement_policies().salesperson_id
        automatic = self.filtered(
            lambda m: m.move_type == 'out_invoice' and m.invoice_user_id in users)
        others = self - automatic
        if others:
            # Reassigned to a salesperson without a policy: old rules again.
            Commission.search([
                ('invoice_id', 'in', others.ids), ('state', '!=', 'paid'),
                ('settlement_policy_id', '!=', False),
            ]).with_context(nil_auto_sync=True).write({
                'settlement_policy_id': False, 'settlement_hidden': False,
                'settlement_ready': False, 'settlement_note': False,
                'settlement_margin': 0.0, 'settlement_collected_date': False,
                'settlement_late_months': 0,
                'payout_policy_currency_id': False, 'payout_policy_rate': 0.0,
            })
            super(AccountMove, others)._nil_sync_sales_commission()
        if automatic:
            self.env['nil.training.commission.policy']._nil_trigger_settlement()
        return True

    def _nil_is_advance_only(self):
        self.ensure_one()
        lines = self.invoice_line_ids.filtered(
            lambda l: l.display_type in (False, 'product') and l.price_subtotal)
        return bool(lines) and all(
            l.sale_line_ids and all(l.sale_line_ids.mapped('is_downpayment')) for l in lines)

    def _nil_project_collected(self):
        """The invoice and every other invoice of its order are fully paid.

        An advance alone is a partial collection until its final invoice is
        issued and paid. "In payment" is not collected: the bank has not
        confirmed it yet.
        """
        self.ensure_one()
        if self.state != 'posted' or self.payment_state != 'paid':
            return False
        orders = self._nil_get_commission_sale_orders()
        project = (orders.invoice_ids | self).filtered(
            lambda m: m.move_type == 'out_invoice' and m.state == 'posted')
        if any(m.payment_state not in ('paid', 'reversed') for m in project):
            return False
        return not all(m._nil_is_advance_only() for m in project)

    def _nil_collection_date(self):
        self.ensure_one()
        partials = self.line_ids.filtered(
            lambda l: l.account_id.account_type == 'asset_receivable').matched_credit_ids
        dates = [d for d in partials.mapped('max_date') if d]
        return max(dates) if dates else self.invoice_date
