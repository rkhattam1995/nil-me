# -*- coding: utf-8 -*-
"""One authoritative source: the original CRM training's live LCP."""
from odoo import _, api, fields, models

from .training_invoiced_engine import explicit_rate_card, is_completed_stage


class TrainingCourse(models.Model):
    _inherit = 'training.course'

    def _nil_commission_lcp_rate_card(self):
        self.ensure_one()
        return explicit_rate_card(self.lcp_total_rate_card,
                                  self.lcp_rate_card_per_seat,
                                  self.no_of_student)

    def _nil_commission_crm_root(self):
        """Follow copies to their original CRM row, never use a document copy."""
        self.ensure_one()
        seen = set()
        course = self.sudo()
        while course and course.id not in seen:
            seen.add(course.id)
            if course.lead_id and course in course.lead_id.training_course_ids:
                return course
            course = course.source_training_course_id
        return self.browse().sudo()

    def _nil_commission_match_root(self, candidates):
        self.ensure_one()
        root = self._nil_commission_crm_root()
        if root:
            # An explicit source pointing to a different lead is a conflict.
            return root if root in candidates else candidates.browse()
        matches = candidates.filtered(lambda c: c.training_id == self.training_id)
        return matches if self.training_id and len(matches) == 1 else candidates.browse()


class CrmLead(models.Model):
    _inherit = 'crm.lead'

    def _nil_completed_order_cost(self, currency):
        """Amount deducted from the training price of a Completed lead.

        Linked training Purchase Orders first; if there is none, the
        confirmed Sales Orders. Confirmed POs win over draft RFQs.
        Returns (amount, 'po'|'so') or (None, reason).
        """
        self.ensure_one()
        lead = self.sudo()
        orders = self.env['purchase.order'].sudo().search([
            ('crm_lead_id', '=', lead.id), ('state', '!=', 'cancel'),
            ('is_training_order', '=', True)])
        source = 'po'
        orders = orders.filtered(
            lambda po: po.state in ('purchase', 'done')) or orders
        if not orders:
            source = 'so'
            orders = self.env['sale.order'].sudo().search([
                ('opportunity_id', '=', lead.id),
                ('state', 'in', ('sale', 'done'))])
        total = 0.0
        for order in orders:
            # Odoo silently converts at 1:1 when a rate is missing.
            if order.currency_id != currency:
                for needed in (order.currency_id | currency) - order.company_id.currency_id:
                    if not self.env['res.currency.rate'].sudo().search_count(
                            [('currency_id', '=', needed.id),
                             ('company_id', 'in', [order.company_id.id, False])], limit=1):
                        return None, _('Missing exchange rate for the order currency.')
            total += order.currency_id._convert(
                order.amount_untaxed, currency, order.company_id,
                fields.Date.to_date(order.date_order), round=False)
        if total <= 0:
            return None, _('No Purchase Order or Sales Order amount on Completed lead.')
        return total, source


class AccountMove(models.Model):
    _inherit = 'account.move'

    def _nil_commission_lcp_candidates(self):
        """Return original CRM courses belonging to this invoice's deal(s)."""
        self.ensure_one()
        invoice = self.sudo()
        orders = invoice._nil_get_commission_sale_orders()
        snapshots = invoice.training_course_ids | orders.mapped('training_course_ids')
        leads = orders.mapped('opportunity_id')
        for snapshot in snapshots:
            root = snapshot._nil_commission_crm_root()
            if root:
                leads |= root.lead_id
        if not leads:
            leads = invoice._nil_get_commission_lead().sudo()
        return orders, leads.mapped('training_course_ids').sudo(), leads

    def _nil_commission_single_snapshot_course(self, line, candidates):
        """Resolve a legacy generic product only using explicit LCP provenance.

        A single original CRM course, a single commercial invoice line and
        a single unambiguous linked invoice/order training snapshot must all
        agree. Never infer a training from a name or a monetary amount.
        """
        self.ensure_one()
        empty = candidates.browse()
        invoice = self.sudo()
        orders = invoice._nil_get_commission_sale_orders()
        if (len(candidates) != 1 or invoice.pro_service_ids
                or orders.mapped('pro_service_ids')):
            return empty
        commercial = invoice.invoice_line_ids.filtered(
            lambda row: row.display_type in (False, 'product')
            and abs(row.price_subtotal) > 1e-8)
        if commercial != line.sudo():
            return empty
        sale_lines = line.sudo().sale_line_ids
        if len(sale_lines) > 1 or sale_lines.filtered('is_downpayment'):
            return empty
        snapshots = invoice.training_course_ids or orders.mapped('training_course_ids')
        if len(snapshots) != 1:
            return empty
        root = snapshots._nil_commission_crm_root()
        return root if root and root == candidates else empty

    def _nil_commission_only_course(self, line, candidates):
        """The deal has a single CRM course, so its invoice is for that course.

        Covers invoices whose product differs from the CRM training. Not used
        with Professional Services, several deals, or a line that explicitly
        points to a training of another deal.
        """
        self.ensure_one()
        empty = candidates.browse()
        orders, _courses, leads = self._nil_commission_lcp_candidates()
        if (len(candidates) != 1 or len(leads) != 1 or self.sudo().pro_service_ids
                or orders.mapped('pro_service_ids')):
            return empty
        linked = line.sudo().nil_sync_training_id
        if 'sale_line_ids' in line._fields:
            linked |= line.sudo().sale_line_ids.nil_sync_training_id
        for course in linked:
            root = course._nil_commission_crm_root()
            if root and root != candidates:
                return empty
        return candidates

    def _nil_commission_lcp_line(self, line, candidates):
        """Resolve exactly one course for a commercial invoice line."""
        self.ensure_one()
        sale_lines = line.sudo().sale_line_ids
        if any(sale_lines.mapped('is_downpayment')):
            return candidates.browse()
        return (self._nil_commission_lcp_line_strict(line, candidates)
                or self._nil_commission_only_course(line, candidates))

    def _nil_commission_lcp_line_strict(self, line, candidates):
        self.ensure_one()
        empty = candidates.browse()
        sale_lines = line.sudo().sale_line_ids
        if sale_lines and all(sale_lines.mapped('is_downpayment')):
            return empty
        explicit = empty
        for sale_line in sale_lines:
            if sale_line.is_downpayment:
                return empty
            if sale_line.nil_sync_training_id:
                match = sale_line.nil_sync_training_id._nil_commission_match_root(candidates)
                if not match:
                    return empty
                explicit |= match
            else:
                matches = candidates.filtered(lambda c: c.training_id == sale_line.product_id)
                if len(matches) != 1:
                    matches = self._nil_commission_single_snapshot_course(line, candidates)
                    if not matches:
                        return empty
                explicit |= matches
        if sale_lines:
            return explicit if len(explicit) == 1 else empty
        matches = candidates.filtered(lambda c: c.training_id == line.product_id)
        if len(matches) == 1:
            return matches
        if len(matches) > 1:
            # Legacy invoice snapshot can disambiguate identical products.
            roots = empty
            for snapshot in self.sudo().training_course_ids.filtered(
                    lambda c: c.training_id == line.product_id):
                roots |= snapshot._nil_commission_match_root(candidates)
            return roots if len(roots) == 1 else empty
        return self._nil_commission_single_snapshot_course(line, candidates)

    def _nil_commission_lcp_courses(self):
        self.ensure_one()
        orders, candidates, leads = self._nil_commission_lcp_candidates()
        empty = candidates.browse()
        if self.sudo().pro_service_ids or orders.mapped('pro_service_ids'):
            return empty, _('Professional Services or mixed invoice; LCP not attributed.')
        if not candidates:
            return empty, _('No original CRM training LCP linked to this invoice.')
        lines = self.sudo().invoice_line_ids.filtered(
            lambda l: l.display_type in (False, 'product') and abs(l.price_subtotal) > 1e-8)
        courses = empty
        for line in lines:
            if line.sale_line_ids and all(line.sale_line_ids.mapped('is_downpayment')):
                if len(orders) != 1:
                    return empty, _('Down payment across multiple orders requires review.')
                # All courses actually contracted on this order, not every lead row.
                for sale_line in orders.order_line.filtered(
                        lambda l: l.display_type in (False, 'product') and not l.is_downpayment):
                    source = sale_line.nil_sync_training_id
                    matches = (source._nil_commission_match_root(candidates) if source else
                               candidates.filtered(lambda c: c.training_id == sale_line.product_id))
                    if len(matches) != 1:
                        return empty, _('Down payment training allocation requires review.')
                    courses |= matches
                continue
            match = self._nil_commission_lcp_line(line, candidates)
            if not match:
                return empty, _('Invoice line cannot be matched uniquely to its original CRM training.')
            courses |= match
        if not courses:
            return empty, _('No commercial invoice line matched to CRM training.')
        return courses, False


class SalesCommission(models.Model):
    _inherit = 'nil.sales.commission'

    profit_total_rate_card = fields.Float(string='Total Rate Card', compute='_compute_profit_margin_summary', compute_sudo=True)
    profit_training_value = fields.Float(string='LCP Training Value', compute='_compute_profit_margin_summary', compute_sudo=True)
    profit_partner_share = fields.Float(string='Partner Share', compute='_compute_profit_margin_summary', compute_sudo=True)
    profit_instructor_cost = fields.Float(string='Instructor Cost', compute='_compute_profit_margin_summary', compute_sudo=True)
    profit_logistics_cost = fields.Float(string='Logistics Cost', compute='_compute_profit_margin_summary', compute_sudo=True)
    profit_ticket_cost = fields.Float(string='Tickets', compute='_compute_profit_margin_summary', compute_sudo=True)
    profit_hotel_cost = fields.Float(string='Hotels', compute='_compute_profit_margin_summary', compute_sudo=True)
    profit_per_diem_cost = fields.Float(string='Per Diem', compute='_compute_profit_margin_summary', compute_sudo=True)
    profit_uber_cost = fields.Float(string='Uber', compute='_compute_profit_margin_summary', compute_sudo=True)
    profit_venue_cost = fields.Float(string='Venue', compute='_compute_profit_margin_summary', compute_sudo=True)
    profit_catering_cost = fields.Float(string='Catering', compute='_compute_profit_margin_summary', compute_sudo=True)
    profit_onsite_cost = fields.Float(string='All Onsite Expenses', compute='_compute_profit_margin_summary', compute_sudo=True)
    profit_lcp_currency_id = fields.Many2one('res.currency', string='LCP Currency', compute='_compute_profit_margin_summary', compute_sudo=True)
    profit_lcp_review = fields.Char(string='LCP Review', compute='_compute_profit_margin_summary', compute_sudo=True)
    profit_lcp_course_ids = fields.Many2many('training.course', string='Original CRM Training', compute='_compute_profit_margin_summary', compute_sudo=True)

    def _nil_completed_koenig_cost(self, lead):
        self.ensure_one()
        cost, source = lead._nil_completed_order_cost(
            (lead.company_id or self.env.company).currency_id)
        return (cost, False) if cost is not None else (None, source)

    @api.depends('settlement_policy_id', 'invoice_id', 'invoice_id.invoice_line_ids', 'lead_id',
                 'lead_id.training_course_ids', 'lead_id.training_course_ids.price',
                 'lead_id.training_course_ids.lcp_total_costs',
                 'lead_id.training_course_ids.lcp_nilme_profit',
                 'lead_id.training_course_ids.lcp_total_rate_card',
                 'lead_id.training_course_ids.lcp_all_onsite_expenses')
    def _compute_profit_margin_summary(self):
        mapping = {
            'profit_training_value': 'price',
            'profit_total_costs': 'lcp_total_costs',
            'profit_nilme_share': 'lcp_nilme_profit',
            'profit_partner_share': 'lcp_partner_share',
            'profit_instructor_cost': 'lcp_total_instructor_cost',
            'profit_logistics_cost': 'lcp_total_logistics',
            'profit_ticket_cost': 'lcp_ticket_total',
            'profit_hotel_cost': 'lcp_hotel_total',
            'profit_per_diem_cost': 'lcp_total_per_diem',
            'profit_uber_cost': 'lcp_total_uber_estimate',
            'profit_venue_cost': 'lcp_venue_cost',
            'profit_catering_cost': 'lcp_catering_cost',
            'profit_onsite_cost': 'lcp_all_onsite_expenses',
        }
        for rec in self:
            lead = rec.lead_id.sudo()
            # Automatic policies always show the original LCP they calculate on.
            completed = bool(
                lead and is_completed_stage(lead.stage_id.name)
                and not rec.settlement_policy_id)
            if completed:
                # Completed profitability is lead-based, not invoice-based.
                courses = lead.training_course_ids.sudo()
                reason = False if courses else _('No CRM training price on Completed lead.')
            elif rec.invoice_id:
                courses, reason = rec.invoice_id._nil_commission_lcp_courses()
                if reason and lead.training_course_ids:
                    # Never hide the profit details: show the whole deal.
                    courses, reason = lead.training_course_ids, False
            else:
                courses = lead.training_course_ids
                reason = False if courses else _('No original CRM training LCP.')
            currencies = courses.mapped('lcp_currency_id')
            if courses and (len(currencies) != 1 or any(not c.lcp_currency_id for c in courses)):
                reason = _('LCP currencies are missing or different; review required.')
            if courses and any(c.price <= 0 for c in courses):
                reason = _('Training value is missing in the original LCP.')
            rec.profit_lcp_course_ids = courses
            rec.profit_lcp_review = reason
            rec.profit_lcp_currency_id = currencies[:1] if len(currencies) == 1 else False
            valid = courses if (courses and len(currencies) == 1
                                and all(c.lcp_currency_id for c in courses)) else courses.browse()
            rec.profit_learning_partner = ', '.join(sorted(set(valid.mapped('lcp_cost_learning_partner')) - {False, ''}))
            for target, source in mapping.items():
                rows = valid
                if source in ('lcp_venue_cost', 'lcp_catering_cost'):
                    rows = valid.filtered(lambda c: c.location != 'Online')
                rec[target] = sum(rows.mapped(source))
            rec.profit_total_rate_card = sum(course._nil_commission_lcp_rate_card() for course in valid)
            # Completed uses the CRM training price, not invoice revenue.
            # Keep the original LCP breakdown for other stages.
            if completed and not reason:
                cost, cost_review = rec._nil_completed_koenig_cost(lead)
                if cost_review:
                    rec.profit_lcp_review = cost_review
                    rec.profit_total_costs = 0.0
                    rec.profit_nilme_share = 0.0
                    rec.profit_margin_pct = 0.0
                    continue
                # Convert the CRM training value to the lead company currency.
                training = sum(courses.mapped('price'))
                currency = currencies[:1]
                company = lead.company_id or self.env.company
                if currency and currency != company.currency_id:
                    training = currency._convert(
                        training, company.currency_id,
                        company, fields.Date.context_today(rec), round=False)
                rec.profit_training_value = training
                rec.profit_total_costs = cost
                rec.profit_nilme_share = training - cost
                rec.profit_margin_pct = (
                    (training - cost) / training if training else 0.0)
                continue
            rec.profit_margin_pct = (
                rec.profit_nilme_share / rec.profit_training_value
                if rec.profit_training_value and not reason else 0.0)
