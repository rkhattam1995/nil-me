"""Commission on Completed CRM leads, which have no invoices.

Read-only: CRM training price and linked Purchase Orders drive the margin,
the salesperson's Invoiced policy drives the rate bands. Nothing is posted.
"""
from odoo import _, api, fields, models

from .training_invoiced_engine import commission_rate


class CrmLead(models.Model):
    _inherit = 'crm.lead'

    nil_done_currency_id = fields.Many2one(
        'res.currency', compute='_compute_nil_done_commission', compute_sudo=True)
    nil_done_price = fields.Monetary(
        string='Training Price (USD)', currency_field='nil_done_currency_id',
        compute='_compute_nil_done_commission', compute_sudo=True)
    nil_done_cost = fields.Monetary(
        string='PO Amount (USD)', currency_field='nil_done_currency_id',
        compute='_compute_nil_done_commission', compute_sudo=True)
    nil_done_cost_source = fields.Char(
        string='Cost From', compute='_compute_nil_done_commission', compute_sudo=True)
    nil_done_margin = fields.Float(
        string='Margin (%)', compute='_compute_nil_done_commission', compute_sudo=True)
    nil_done_card = fields.Monetary(
        string='Rate Card (USD)', currency_field='nil_done_currency_id',
        compute='_compute_nil_done_commission', compute_sudo=True)
    nil_done_rate = fields.Float(
        string='Commission (%)', compute='_compute_nil_done_commission', compute_sudo=True)
    nil_done_amount = fields.Monetary(
        string='Commission (USD)', currency_field='nil_done_currency_id',
        compute='_compute_nil_done_commission', compute_sudo=True)
    nil_done_note = fields.Char(
        string='Notes', compute='_compute_nil_done_commission', compute_sudo=True)

    @api.depends('stage_id', 'user_id', 'company_id', 'tag_ids',
                 'training_course_ids.price', 'training_course_ids.lcp_currency_id',
                 'training_course_ids.lcp_total_rate_card')
    def _compute_nil_done_commission(self):
        usd = self.env.ref('base.USD')
        Preview = self.env['nil.training.commission.preview']
        Policy = self.env['nil.training.commission.policy'].sudo()
        for lead in self:
            lead.nil_done_currency_id = usd
            lead.nil_done_price = lead.nil_done_cost = lead.nil_done_card = 0.0
            lead.nil_done_margin = lead.nil_done_rate = lead.nil_done_amount = 0.0
            lead.nil_done_cost_source = lead.nil_done_note = False
            if not lead._nil_is_completed():
                continue
            company = lead.company_id or self.env.company
            when = fields.Date.to_date(lead.date_closed) or fields.Date.context_today(lead)
            courses = lead.sudo().training_course_ids
            if not courses or any(c.price <= 0 or not c.lcp_currency_id for c in courses):
                lead.nil_done_note = _('Training price or LCP currency is missing in CRM.')
                continue
            prices = [Preview._usd(c.price, c.lcp_currency_id, company, when) for c in courses]
            cards = [Preview._usd(c._nil_commission_lcp_rate_card(), c.lcp_currency_id,
                                  company, when) for c in courses]
            if None in prices or None in cards:
                lead.nil_done_note = _('Missing exchange rate to USD.')
                continue
            lead.nil_done_price = sum(prices)
            lead.nil_done_card = sum(cards)
            cost, source = lead._nil_completed_order_cost(usd)
            if cost is None:
                lead.nil_done_note = source
                continue
            lead.nil_done_cost = cost
            lead.nil_done_cost_source = 'PO' if source == 'po' else 'Sales Order'
            margin = (lead.nil_done_price - cost) / lead.nil_done_price * 100.0
            lead.nil_done_margin = margin
            policy = Policy.search([
                ('salesperson_id', '=', lead.user_id.id),
                ('company_ids', 'in', company.ids),
            ], order='date_from desc, id desc', limit=1)
            if not policy:
                lead.nil_done_note = _('No commission policy for this salesperson.')
                continue
            if lead in policy.excluded_lead_ids or lead.tag_ids & policy.excluded_tag_ids:
                lead.nil_done_note = _('Excluded by the commission policy.')
                continue
            if not lead.nil_done_card:
                lead.nil_done_note = _('LCP Rate Card is missing.')
                continue
            rate = commission_rate(
                margin, policy.lower_margin, policy.upper_margin,
                policy.lower_rate, policy.middle_rate, policy.upper_rate)
            lead.nil_done_rate = rate
            lead.nil_done_amount = lead.nil_done_card * rate / 100.0

    def _nil_is_completed(self):
        self.ensure_one()
        stage = self.sudo().stage_id.with_context(lang='en_US')
        return (stage.name or '').strip().lower() == 'completed'
