"""Completed CRM leads inside the Commission Ledger.

Completed deals have no invoice, so each lead gets its own ledger row:
profit = CRM training price - PO amount (USD), commission = profit x rate.
Saving a lead refreshes its row; a scheduled action catches PO changes.
"""
import logging

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from .account_move import COMMISSION_CUTOFF_DATE
from .sales_commission import RUBA_NAME
from .training_invoiced_engine import commission_rate, is_completed_stage

_logger = logging.getLogger(__name__)


class SalesCommission(models.Model):
    _inherit = 'nil.sales.commission'

    auto_key = fields.Selection(
        selection_add=[('completed', 'Completed Deal')],
        ondelete={'completed': 'set null'})
    training_value = fields.Monetary(string='Commission Basis')
    completed_price = fields.Monetary(
        string='Training Price (USD)', currency_field='currency_id', readonly=True, copy=False)
    completed_cost = fields.Monetary(
        string='PO Amount (USD)', currency_field='currency_id', readonly=True, copy=False)
    completed_profit = fields.Monetary(
        string='Profit (USD)', currency_field='currency_id', readonly=True, copy=False)
    completed_manual_cost = fields.Monetary(
        string='Manual Cost (USD)', currency_field='currency_id', copy=False,
        help='Used when the deal has no Purchase Order.')
    completed_cost_source = fields.Char(string='Cost From', readonly=True, copy=False)
    completed_note = fields.Char(string='Completed Notes', readonly=True, copy=False)
    # Unpaid invoice rows of a lead that is settled by its Completed row.
    superseded_by_completed = fields.Boolean(
        compute='_compute_superseded_by_completed',
        search='_search_superseded_by_completed', compute_sudo=True)

    def init(self):
        self.env.cr.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS
                nil_commission_one_completed_row_per_lead
            ON nil_sales_commission (lead_id)
            WHERE auto_key = 'completed' AND active IS TRUE
        """)

    def write(self, vals):
        manual = 'completed_manual_cost' in vals
        if manual:
            if (vals['completed_manual_cost'] or 0.0) < 0:
                raise UserError(_('The cost cannot be negative.'))
            if self.filtered(lambda r: r.state == 'paid'):
                raise UserError(_('Use Reset to Draft before editing a paid commission.'))
        result = super().write(vals)
        if manual:
            self._nil_refresh_completed_rows()
        return result

    def _nil_completed_lead_ids(self):
        return self.sudo().search([
            ('auto_key', '=', 'completed'), ('state', '!=', 'cancelled'),
        ]).lead_id.ids

    @api.depends('invoice_id', 'lead_id', 'state')
    def _compute_superseded_by_completed(self):
        lead_ids = set(self._nil_completed_lead_ids())
        for rec in self:
            rec.superseded_by_completed = bool(
                rec.invoice_id and rec.state != 'paid' and rec.lead_id.id in lead_ids)

    def _search_superseded_by_completed(self, operator, value):
        domain = ['&', '&', ('invoice_id', '!=', False), ('state', '!=', 'paid'),
                  ('lead_id', 'in', self._nil_completed_lead_ids())]
        return domain if (operator == '=') == bool(value) else ['!'] + domain

    # ------------------------------------------------------------------ sync

    @api.model
    def _nil_sync_completed_leads(self, leads=None):
        """Create or refresh the ledger row of Completed leads (all if None)."""
        companies = self.env['res.company'].sudo().search([]).ids
        Commission = self.sudo().with_context(
            allowed_company_ids=companies, lang='en_US', nil_auto_sync=True)
        Lead = Commission.env['crm.lead']
        if leads is None:
            leads = Lead.search([('stage_id.name', '=ilike', 'Completed%')])
            existing = Commission.search([('auto_key', '=', 'completed')])
            leads |= existing.lead_id
            existing.filtered(
                lambda r: not r.lead_id and r.state in ('draft', 'pending')
            ).write({'state': 'cancelled'})
        for lead in Lead.browse(leads.ids):
            # A commission problem must never block saving a lead or an upgrade.
            try:
                with self.env.cr.savepoint():
                    Commission._nil_sync_one_completed_lead(lead)
            except Exception:
                _logger.exception('Completed commission sync failed for lead %s', lead.id)
        return True

    @api.model
    def _nil_sync_one_completed_lead(self, lead):
        row = self.with_context(active_test=False).search([
            ('lead_id', '=', lead.id), ('auto_key', '=', 'completed'),
        ], order='active desc, id', limit=1)
        if row and (not row.active or row.state == 'paid'):
            return

        user = lead.user_id
        done_date = fields.Date.to_date(lead.date_closed or lead.date_last_stage_update)
        eligible = bool(
            lead.active
            and lead._nil_is_completed()
            and done_date and done_date > COMMISSION_CUTOFF_DATE
            and not (user and self._nil_normalize_name(user.name) == RUBA_NAME)
            # Never pay a deal twice.
            and not self.search_count([
                ('lead_id', '=', lead.id), ('invoice_id', '!=', False),
                ('state', '=', 'paid')])
        )
        if not eligible:
            if row and row.state in ('draft', 'pending'):
                row.write({'state': 'cancelled'})
            return

        values = self._nil_completed_values(lead, row, done_date)
        if not row:
            self.create(dict(
                values, auto_key='completed', state='draft', commission_date=done_date))
            return

        changed = {}
        for name, value in values.items():
            field = row._fields[name]
            current = row[name]
            if field.type == 'many2one':
                different = current.id != value
            elif field.type in ('float', 'monetary'):
                different = abs((current or 0.0) - (value or 0.0)) >= 0.005
            else:
                different = (current or False) != (value or False)
            if different:
                changed[name] = value
        # An approval is only valid for the figures that were approved.
        if row.state == 'cancelled' or (
                row.state == 'pending'
                and {'training_value', 'commission_rate', 'salesperson_id'} & set(changed)):
            changed['state'] = 'draft'
        if changed:
            row.write(changed)

    @api.model
    def _nil_completed_values(self, lead, row, when):
        Preview = self.env['nil.training.commission.preview']
        usd = self.env.ref('base.USD')
        company = lead.company_id or self.env.company
        user = lead.user_id
        price = cost = profit = 0.0
        source = note = False
        margin = None

        courses = lead.training_course_ids
        prices = [None]
        if courses and all(c.price > 0 and c.lcp_currency_id for c in courses):
            prices = [Preview._usd(c.price, c.lcp_currency_id, company, when) for c in courses]
        if None in prices:
            note = _('Training price, LCP currency or exchange rate is missing.')
        else:
            price = sum(prices)
            amount, result = lead._nil_completed_order_cost(usd)
            typed = row.completed_manual_cost if row else 0.0
            if typed > 0.0 and (amount is None or result != 'po'):
                amount, result = typed, 'manual'
            if amount is None:
                # A missing cost is never treated as zero cost.
                note = _('%s Enter Manual Cost on this line.', result)
            else:
                cost = amount
                profit = price - cost
                margin = profit / price * 100.0
                source = {'po': 'PO', 'so': 'Sales Order', 'manual': 'Manual'}[result]

        # Same rate method as the ledger: fixed rate, else the policy bands.
        rate = row.commission_rate if row and row.salesperson_id == user else 0.0
        fixed = self._nil_get_fixed_salesperson_rate(user) if user else 0.0
        policies = self.env['nil.training.commission.policy'].sudo()
        if user:
            policies = policies.search([
                ('salesperson_id', '=', user.id), ('company_ids', 'in', company.ids),
            ], order='date_from desc, id desc')
        policy = policies.filtered(
            lambda p: p.date_from <= when <= p.date_to)[:1] or policies[:1]
        if fixed > 0.0:
            rate = fixed
        elif policy and margin is not None:
            rate = commission_rate(
                margin, policy.lower_margin, policy.upper_margin,
                policy.lower_rate, policy.middle_rate, policy.upper_rate)
        elif not policy and not note:
            note = _('No commission policy for this salesperson: enter Comm % manually.')
        if policy and (lead in policy.excluded_lead_ids
                       or lead.tag_ids & policy.excluded_tag_ids):
            profit, note = 0.0, _('Excluded by the commission policy.')
        if source == 'Sales Order' and not note:
            note = _('No PO: cost taken from the Sales Order. Enter Manual Cost to replace it.')

        return {
            'lead_id': lead.id,
            'salesperson_id': user.id,
            'customer_id': lead.partner_id.id,
            'company_id': company.id,
            'currency_id': usd.id,
            'training_value': usd.round(max(profit, 0.0)),
            'commission_rate': rate,
            'completed_price': usd.round(price),
            'completed_cost': usd.round(cost),
            'completed_profit': usd.round(price - cost) if source else 0.0,
            'completed_cost_source': source,
            'completed_note': note,
        }

    # ------------------------------------------------------------ settlement

    def _nil_guard_completed(self):
        for rec in self:
            if rec.auto_key == 'completed':
                lead = rec.lead_id.sudo()
                if rec.state == 'cancelled' or not lead or not lead._nil_is_completed():
                    raise UserError(_('This deal is not eligible for a Completed commission.'))
                if not rec.completed_cost_source:
                    raise UserError(_('No PO amount was found for this Completed deal.'))
            elif rec.superseded_by_completed:
                raise UserError(_('This deal is settled through its Completed commission row.'))

    def _nil_refresh_completed_rows(self):
        leads = self.filtered(lambda r: r.auto_key == 'completed').lead_id
        self._nil_sync_completed_leads(leads)

    def action_approve(self):
        self._nil_refresh_completed_rows()
        self._nil_guard_completed()
        return super().action_approve()

    def action_mark_paid(self):
        self._nil_refresh_completed_rows()
        if self.filtered(lambda r: r.auto_key == 'completed' and r.state == 'draft'):
            raise UserError(_(
                'The PO or training price changed. Reset to Draft and approve again.'))
        self._nil_guard_completed()
        return super().action_mark_paid()

    # --------------------------------------------------------------- display

    @api.depends('auto_key', 'completed_note')
    def _compute_invoiced_display(self):
        super()._compute_invoiced_display()
        for rec in self:
            if rec.auto_key == 'completed' and rec.state != 'paid':
                rec.invoiced_status = (
                    _('Completed - needs review') if rec.completed_note else _('Completed'))
                rec.invoiced_notes = rec.completed_note


class CrmLead(models.Model):
    _inherit = 'crm.lead'

    def _nil_is_completed(self):
        self.ensure_one()
        stage = self.sudo().stage_id.with_context(lang='en_US')
        return is_completed_stage(stage.name)

    def _nil_sync_invoice_commissions_from_lead(self):
        result = super()._nil_sync_invoice_commissions_from_lead()
        if self:
            self.env['nil.sales.commission']._nil_sync_completed_leads(self)
        return result
