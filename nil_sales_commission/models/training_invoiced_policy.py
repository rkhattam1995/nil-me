"""Read-only invoiced-training commission preview, separate from settlement.

The policy belongs to the private Odoo database. This module never creates
commission ledger rows, posts accounting entries, or changes source invoices.
"""
from collections import defaultdict

from odoo import Command, _, api, fields, models
from odoo.exceptions import AccessError, ValidationError

from .training_invoiced_engine import (
    allocate_rate_card,
    commission_rate,
    net_refund_factor,
    threshold_eligible,
)


class TrainingCommissionPolicy(models.Model):
    _name = 'nil.training.commission.policy'
    _description = 'Invoiced Training Commission Policy'
    _order = 'date_from desc, id desc'

    name = fields.Char(required=True)
    active = fields.Boolean(default=True)
    salesperson_id = fields.Many2one('res.users', required=True)
    company_ids = fields.Many2many('res.company', required=True, string='Companies')
    excluded_lead_ids = fields.Many2many(
        'crm.lead', 'nil_training_commission_policy_excluded_lead_rel',
        'policy_id', 'lead_id', string='Excluded Projects',
        help='Exclude special programs or projects that are not part of ordinary training.',
    )
    excluded_invoice_ids = fields.Many2many(
        'account.move', 'nil_training_commission_policy_excluded_invoice_rel',
        'policy_id', 'invoice_id', string='Excluded Invoices',
        domain="[('move_type', '=', 'out_invoice')]",
    )
    date_from = fields.Date(required=True)
    date_to = fields.Date(required=True)
    currency_id = fields.Many2one(
        'res.currency', required=True, readonly=True,
        default=lambda self: self.env.ref('base.USD'),
    )
    target_usd = fields.Monetary(string='Period Target (USD)', currency_field='currency_id')
    threshold_usd = fields.Monetary(
        string='Minimum Invoiced (USD)', required=True, currency_field='currency_id',
    )
    threshold_mode = fields.Selection(
        [('crossing', 'From the invoice reaching the minimum'),
         ('retroactive', 'All period invoices after the minimum is reached')],
        required=True, string='Threshold Application', default='crossing',
    )
    lower_margin = fields.Float(required=True, string='Middle Band Starts at (%)')
    upper_margin = fields.Float(required=True, string='Upper Band Starts at (%)')
    lower_rate = fields.Float(required=True, string='Below Middle Band Commission (%)')
    middle_rate = fields.Float(required=True, string='Middle Band Commission (%)')
    upper_rate = fields.Float(required=True, string='Upper Band Commission (%)')

    @api.constrains('date_from', 'date_to', 'threshold_usd', 'target_usd',
                    'lower_margin', 'upper_margin', 'lower_rate', 'middle_rate',
                    'upper_rate', 'currency_id', 'company_ids')
    def _check_policy(self):
        usd = self.env.ref('base.USD')
        for policy in self:
            if not policy.company_ids or policy.currency_id != usd:
                raise ValidationError(_('Select companies and use USD for this policy.'))
            if policy.date_to < policy.date_from:
                raise ValidationError(_('The end date must not precede the start date.'))
            if policy.threshold_usd < 0 or policy.target_usd < 0:
                raise ValidationError(_('The minimum and target cannot be negative.'))
            if not (0 <= policy.lower_margin < policy.upper_margin <= 100):
                raise ValidationError(_('Margin band limits must be increasing percentages.'))
            if any(not 0 <= rate <= 100 for rate in
                   (policy.lower_rate, policy.middle_rate, policy.upper_rate)):
                raise ValidationError(_('Commission rates must be between 0 and 100.'))

    def action_open_preview(self):
        self.ensure_one()
        if not self.env.user.has_group('nil_sales_commission.group_nil_commission_manager'):
            raise AccessError(_('Commission Manager access is required.'))
        wizard = self.env['nil.training.commission.preview'].create({'policy_id': self.id})
        return wizard.action_refresh()


class TrainingCommissionPreview(models.TransientModel):
    _name = 'nil.training.commission.preview'
    _description = 'Invoiced Training Commission Preview'

    policy_id = fields.Many2one('nil.training.commission.policy', required=True, readonly=True)
    currency_id = fields.Many2one('res.currency', related='policy_id.currency_id', readonly=True)
    line_ids = fields.One2many('nil.training.commission.preview.line', 'preview_id', readonly=True)
    total_basis_usd = fields.Monetary(string='Total Identified Basis', currency_field='currency_id', readonly=True)
    total_commission_usd = fields.Monetary(string='Invoiced Commission (Estimate)', currency_field='currency_id', readonly=True)
    threshold_reached = fields.Boolean(readonly=True)
    review_count = fields.Integer(string='Invoices Requiring Review', readonly=True)
    duplicate_count = fields.Integer(string='Duplicate Invoice Records Skipped', readonly=True)
    unlinked_credit_count = fields.Integer(string='Unlinked Credit Notes for Review', readonly=True)

    @api.model
    def _key(self, invoice):
        # Keep invoice numbers in different companies separate. Reuse the
        # existing module's exact invoice identity rule, not invoice origin.
        return self.env['nil.sales.commission']._nil_invoice_business_key(invoice)

    @api.model
    def _usd(self, amount, currency, company, when):
        if not currency:
            return None
        usd = self.env.ref('base.USD')
        if currency == usd:
            return float(amount or 0.0)
        # Odoo can otherwise fall back to a rate of 1 when rates are absent.
        # Do not infer a USD amount with a missing applicable FX rate.
        Rate = self.env['res.currency.rate'].sudo()
        for needed in (currency | usd) - company.currency_id:
            applicable = Rate.search([
                ('currency_id', '=', needed.id),
                ('name', '<=', when),
                ('company_id', 'in', [company.id, False]),
            ], limit=1)
            if not applicable:
                return None
        return currency._convert(float(amount or 0.0), usd, company, when, round=False)

    @api.model
    def _root(self, course):
        return course.source_training_course_id or course

    @api.model
    def _sale_course(self, line, courses):
        if line.is_downpayment:
            return self.env['training.course'].sudo()
        if line.nil_sync_training_id:
            return self._root(line.nil_sync_training_id)
        matches = courses.filtered(lambda course: course.training_id == line.product_id)
        roots = self.env['training.course'].sudo()
        for course in matches:
            roots |= self._root(course)
        return roots if len(roots) == 1 else self.env['training.course'].sudo()

    @api.model
    def _commercial_lines(self, move):
        return move.invoice_line_ids.filtered(
            lambda line: line.display_type in (False, 'product') and abs(line.price_subtotal) > 1e-8
        )

    def _course_data(self, inv, orders, snapshots, course):
        """Use the posted snapshot when present; fall back to original LCP."""
        root = self._root(course)
        snapshot = snapshots.filtered(lambda c: self._root(c) == root)[:1]
        course = snapshot or course
        lead = root.lead_id or course.lead_id
        if not lead and len(orders) == 1:
            lead = orders.opportunity_id
        currency = lead.currency_id if lead else root.lcp_currency_id

        known_snapshot = bool(
            snapshot and snapshot.snapshot_lcp_revenue > 0.0
            and (snapshot.snapshot_lcp_total_costs or snapshot.snapshot_lcp_profit)
        )
        revenue = (snapshot.snapshot_lcp_revenue if known_snapshot else root.price)
        cost = (snapshot.snapshot_lcp_total_costs if known_snapshot else root.lcp_total_costs)
        profit = (snapshot.snapshot_lcp_profit if known_snapshot else root.lcp_nilme_profit)
        margin = (profit / revenue * 100.0) if revenue > 0.0 and (cost or profit) else None
        card = (
            (snapshot.snapshot_lcp_rate_card if snapshot else 0.0)
            or root.lcp_total_rate_card
            or (root.lcp_rate_card_per_seat * max(root.no_of_student, 0))
        )
        planned_usd = 0.0
        found_terms = False
        for order in orders:
            for line in order.order_line.filtered(
                lambda row: row.display_type in (False, 'product') and not row.is_downpayment
            ):
                if self._sale_course(line, order.training_course_ids) == root:
                    found_terms = True
                    val = self._usd(line.price_subtotal, order.currency_id, inv.company_id, inv.invoice_date)
                    if val is None:
                        return None
                    planned_usd += val
        if not found_terms:
            planned_usd = self._usd(
                (snapshot.snapshot_lcp_revenue if snapshot and snapshot.snapshot_lcp_revenue else root.price),
                currency, inv.company_id, inv.invoice_date,
            )
        return {
            'method': course.payment_method or root.payment_method,
            'margin': margin,
            'card_usd': self._usd(card, currency, inv.company_id, inv.invoice_date),
            'contract_usd': planned_usd,
        }

    @api.model
    def _identified_courses(self, inv):
        orders = inv._nil_get_commission_sale_orders()
        courses = inv.training_course_ids or orders.mapped('training_course_ids')
        if not courses and len(orders) == 1 and orders.opportunity_id:
            courses = orders.opportunity_id.training_course_ids
        return orders, courses

    def _invoice_allocations(self, inv):
        """Return identified training amounts, or a reason requiring manual review.

        Exact sale-line links take priority. Down payments are distributed
        by contract share only for an unambiguous pure-training order.
        Mixed PS/training and unresolved multi-course invoices are reported
        for review rather than counting non-training revenue.
        """
        orders, courses = self._identified_courses(inv)
        snapshots = inv.training_course_ids
        if not courses:
            if inv.pro_service_ids or orders.mapped('pro_service_ids'):
                return None, None  # identified non-training invoice
            return None, _('No linked training details; invoice classification requires review.')
        if inv.pro_service_ids or orders.mapped('pro_service_ids'):
            return None, _('Mixed Training / Professional Services invoice.')
        roots = self.env['training.course'].sudo()
        for course in courses:
            roots |= self._root(course)
        course_data = {}
        for root in roots:
            found = courses.filtered(lambda c: self._root(c) == root)[:1]
            if (found.payment_method == 'clc' and not orders
                    and not root.lead_id and not found.source_training_course_id):
                return None, _('CLC invoice has no original training or sales-order link.')
            data = self._course_data(inv, orders, snapshots, found)
            if data is None:
                return None, _('Missing contract currency information.')
            course_data[root.id] = data

        amounts = defaultdict(float)
        lines = self._commercial_lines(inv)
        for line in lines:
            amount = self._usd(line.price_subtotal, inv.currency_id, inv.company_id, inv.invoice_date)
            if amount is None:
                return None, _('Missing invoice currency.')
            sale_lines = line.sale_line_ids
            linked = self.env['training.course'].sudo()
            for sale_line in sale_lines:
                linked |= self._sale_course(sale_line, sale_line.order_id.training_course_ids)
            if len(linked) == 1 and linked.id in course_data:
                amounts[linked.id] += amount
                continue
            if linked:
                return None, _('Invoice line is linked to multiple or unmatched training records.')
            if sale_lines and all(sale_lines.mapped('is_downpayment')) and len(orders) == 1:
                weights = {key: max(data['contract_usd'] or 0.0, 0.0)
                           for key, data in course_data.items()}
                total = sum(weights.values())
                if not total:
                    return None, _('Down payment cannot be allocated to the training contract.')
                for key, weight in weights.items():
                    amounts[key] += amount * weight / total
                continue
            # Legacy links: only a unique product match, or a single
            # pure-training contract with no conflicting sale line.
            candidates = courses.filtered(lambda c: c.training_id == line.product_id)
            product_roots = self.env['training.course'].sudo()
            for candidate in candidates:
                product_roots |= self._root(candidate)
            if len(product_roots) == 1:
                amounts[product_roots.id] += amount
            elif not sale_lines and len(roots) == 1 and len(lines) == 1:
                amounts[roots.id] += amount
            else:
                return None, _('Invoice line cannot be attributed to exactly one training.')

        invoiced = self._usd(inv.amount_untaxed, inv.currency_id, inv.company_id, inv.invoice_date)
        if invoiced is None or abs(sum(amounts.values()) - invoiced) > 0.05:
            return None, _('Training allocation does not reconcile with untaxed invoice total.')
        if any(amount < -0.01 for amount in amounts.values()):
            return None, _('Negative portion requires review (down payment or adjustment).')

        return [(key, max(amount, 0.0), course_data[key]) for key, amount in amounts.items()], None

    def _refund_factor(self, invoice, duplicate_ids, as_of):
        Move = self.env['account.move'].sudo().with_context(
            allowed_company_ids=self.policy_id.company_ids.ids)
        refunds = Move.search([
            ('move_type', '=', 'out_refund'), ('state', '=', 'posted'),
            ('company_id', '=', invoice.company_id.id),
            ('reversed_entry_id', 'in', duplicate_ids),
            ('invoice_date', '<=', as_of),
        ], order='invoice_date, id')
        seen, credited = set(), 0.0
        for refund in refunds:
            key = self._key(refund)
            if key in seen:
                continue
            seen.add(key)
            value = self._usd(abs(refund.amount_untaxed), refund.currency_id,
                              invoice.company_id, invoice.invoice_date)
            if value is None:
                return None
            credited += value
        invoiced = self._usd(invoice.amount_untaxed, invoice.currency_id,
                             invoice.company_id, invoice.invoice_date)
        if invoiced is None:
            return None
        return net_refund_factor(invoiced, credited)

    def action_refresh(self):
        self.ensure_one()
        if not self.env.user.has_group('nil_sales_commission.group_nil_commission_manager'):
            raise AccessError(_('Commission Manager access is required.'))
        policy = self.policy_id
        policy._check_policy()
        if policy.company_ids - self.env.user.company_ids:
            raise AccessError(_('You must have access to all companies selected in the policy.'))
        usd = self.env.ref('base.USD')
        Move = self.env['account.move'].sudo().with_context(allowed_company_ids=policy.company_ids.ids)
        internal_partners = policy.company_ids.sudo().mapped('partner_id.commercial_partner_id').ids
        invoices = Move.search([
            ('move_type', '=', 'out_invoice'), ('state', '=', 'posted'),
            ('company_id', 'in', policy.company_ids.ids),
            ('invoice_date', '<=', policy.date_to),
            ('partner_id.commercial_partner_id', 'not in', internal_partners),
        ], order='invoice_date, id')

        # Earlier invoices, other salespeople and excluded invoices still
        # consume their invoiced share of a CLC card. Only the selected
        # salesperson's eligible period invoices enter the report.
        unmatched_credits = Move.search_count([
            ('move_type', '=', 'out_refund'), ('state', '=', 'posted'),
            ('company_id', 'in', policy.company_ids.ids),
            ('invoice_user_id', '=', policy.salesperson_id.id),
            ('invoice_date', '>=', policy.date_from),
            ('invoice_date', '<=', policy.date_to),
            ('reversed_entry_id', '=', False),
            ('partner_id.commercial_partner_id', 'not in', internal_partners),
        ])
        groups = {}
        for invoice in invoices:
            groups.setdefault(self._key(invoice), Move)
            groups[self._key(invoice)] |= invoice

        used_card = defaultdict(float)
        blocked_card = set()
        prepared = []
        duplicate_count = 0
        for group in groups.values():
            selected = group.filtered(lambda move: (
                move.invoice_user_id == policy.salesperson_id
                and not move.exclude_from_commission
                and move.id not in policy.excluded_invoice_ids.ids
            ))
            invoice = selected[:1] or group[0]
            orders, candidates = self._identified_courses(invoice)
            leads = orders.mapped('opportunity_id') | candidates.mapped('lead_id')
            leads |= candidates.mapped('source_training_course_id.lead_id')
            excluded_project = bool(leads & policy.excluded_lead_ids.sudo())
            in_period = bool(selected and not excluded_project
                             and invoice.invoice_date >= policy.date_from)
            allocations, reason = self._invoice_allocations(invoice)
            if allocations is None and not reason:
                continue
            if in_period:
                duplicate_count += len(group) - 1
            # Legacy duplicate accounting documents with conflicting totals
            # cannot be silently treated as a reliable invoice.
            if any(abs(other.amount_untaxed - invoice.amount_untaxed) > 0.01
                   or other.invoice_user_id != invoice.invoice_user_id
                   or other.exclude_from_commission != invoice.exclude_from_commission
                   for other in group):
                reason = _('Duplicate invoice identity with conflicting amounts, owner or exclusion.')
            factor = self._refund_factor(invoice, group.ids, policy.date_to)
            if factor is None:
                reason = _('Credit note amount cannot be converted to USD.')
            if factor is not None and 0.0 < factor < 1.0 and allocations and len(allocations) > 1:
                reason = _('Partial credit note on a multi-course invoice requires allocation review.')

            basis, potential, margins = 0.0, 0.0, []
            details = []
            # An unresolved historical allocation may already have consumed
            # this card. Block later automatic CLC estimates for that source.
            candidate_cards = {
                self._root(course).id for course in candidates
                if (course.payment_method or self._root(course).payment_method) == 'clc'
            }
            if not reason and allocations:
                for key, amount, data in allocations:
                    net_amount = amount * factor
                    if data['method'] == 'cash':
                        portion = net_amount
                    elif data['method'] == 'clc':
                        if key in blocked_card:
                            reason = _('An earlier invoice sharing this CLC card requires review.')
                            break
                        portion = allocate_rate_card(net_amount,
                            data['contract_usd'] or 0.0, data['card_usd'] or 0.0,
                            used_card[key])
                        if portion is None:
                            reason = _('CLC Rate Card or invoiced contract basis is missing.')
                            break
                    else:
                        reason = _('Training payment method is missing.')
                        break
                    details.append((key, portion, data))
                if reason:
                    blocked_card.update(candidate_cards)
                if not reason:
                    for key, portion, data in details:
                        if data['method'] == 'clc':
                            used_card[key] += portion
                        basis += portion
                        if portion <= 0.0:
                            continue
                        rate = commission_rate(data['margin'], policy.lower_margin,
                            policy.upper_margin, policy.lower_rate,
                            policy.middle_rate, policy.upper_rate)
                        if rate is None:
                            reason = _('Training margin is unavailable; basis is identified only.')
                            continue
                        margins.append((portion, data['margin']))
                        potential += portion * rate / 100.0
            elif reason:
                blocked_card.update(candidate_cards)
            if not in_period:
                continue
            prepared.append({
                'invoice': invoice, 'basis': usd.round(basis),
                'potential': potential, 'margin': (
                    sum(amount * margin for amount, margin in margins) / basis
                    if basis > 0 and not reason else 0.0),
                'reason': reason,
            })

        total_basis = sum(row['basis'] for row in prepared)
        running_basis = 0.0
        total_commission = 0.0
        commands = [Command.clear()]
        review = 0
        for row in prepared:
            invoice = row['invoice']
            basis = row['basis']
            running_basis += basis
            eligible = threshold_eligible(running_basis, total_basis, policy.threshold_usd,
                                           policy.threshold_mode == 'retroactive')
            reason = row['reason']
            # A review invoice can contribute positively identified basis,
            # but cannot generate a payable or estimated commission amount.
            commission = usd.round(row['potential']) if eligible and not reason else 0.0
            if reason:
                review += 1
            total_commission += commission
            commands.append(Command.create({
                'invoice_id': invoice.id, 'company_id': invoice.company_id.id,
                'invoice_date': invoice.invoice_date,
                'basis_usd': basis, 'cumulative_usd': running_basis,
                'margin_pct': row['margin'],
                'commission_rate': commission / basis * 100.0 if basis else 0.0,
                'commission_usd': commission,
                'status': ('review' if reason else 'eligible' if eligible else 'below'),
                'notes': reason or '',
            }))
        self.write({
            'line_ids': commands, 'total_basis_usd': total_basis,
            'total_commission_usd': total_commission,
            'threshold_reached': threshold_eligible(total_basis, total_basis, policy.threshold_usd),
            'review_count': review, 'duplicate_count': duplicate_count,
            'unlinked_credit_count': unmatched_credits,
        })
        return {
            'type': 'ir.actions.act_window',
            'name': _('Invoiced Training Commission'),
            'res_model': self._name, 'view_mode': 'form',
            'res_id': self.id, 'target': 'current',
            'context': dict(self.env.context, allowed_company_ids=policy.company_ids.ids),
        }


class TrainingCommissionPreviewLine(models.TransientModel):
    _name = 'nil.training.commission.preview.line'
    _description = 'Invoiced Training Preview Entry'
    _order = 'invoice_date, invoice_id, id'

    preview_id = fields.Many2one('nil.training.commission.preview', required=True, ondelete='cascade')
    invoice_id = fields.Many2one('account.move', required=True, readonly=True)
    company_id = fields.Many2one('res.company', required=True, readonly=True)
    invoice_date = fields.Date(readonly=True)
    currency_id = fields.Many2one('res.currency', related='preview_id.currency_id', readonly=True)
    basis_usd = fields.Monetary(currency_field='currency_id', readonly=True, string='Invoiced Basis USD')
    cumulative_usd = fields.Monetary(currency_field='currency_id', readonly=True, string='Accumulated USD')
    margin_pct = fields.Float(readonly=True, string='Weighted Margin (%)')
    commission_rate = fields.Float(readonly=True, string='Effective Commission (%)')
    commission_usd = fields.Monetary(currency_field='currency_id', readonly=True, string='Estimated Commission USD')
    status = fields.Selection([('review', 'Review'), ('eligible', 'Minimum Reached'), ('below', 'Below Minimum')], readonly=True)
    notes = fields.Char(readonly=True, string='Review Reason')

    _sql_constraints = [
        ('unique_preview_invoice', 'unique(preview_id, invoice_id)',
         'The same invoice cannot appear twice in a preview.'),
    ]
