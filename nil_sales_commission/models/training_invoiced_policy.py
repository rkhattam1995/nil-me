"""Read-only invoiced-training commission preview, separate from settlement.

The policy belongs to the private Odoo database. This module never creates
commission ledger rows, posts accounting entries, or changes source invoices.
"""
from collections import defaultdict

from odoo import Command, _, api, fields, models
from odoo.exceptions import AccessError, ValidationError

from .training_invoiced_engine import (
    allocate_rate_card,
    invoiced_estimate,
    is_completed_stage,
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
    invoiced_stage_ids = fields.Many2many(
        'crm.stage', string='Invoiced Stages',
        default=lambda self: self.env['crm.stage'].search([('name', '=ilike', 'Invoiced')]),
        help='Only leads in these CRM stages enter the Invoiced calculation.',
    )
    excluded_tag_ids = fields.Many2many(
        'crm.tag', string='Excluded CRM Tags',
        help='Exclude special-project tags from ordinary training.',
    )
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
        required=True, string='Threshold Application', default='retroactive',
    )
    lower_margin = fields.Float(required=True, string='Middle Band Starts at (%)')
    upper_margin = fields.Float(required=True, string='Upper Band Starts at (%)')
    lower_rate = fields.Float(required=True, string='Below Middle Band Commission (%)')
    middle_rate = fields.Float(required=True, string='Middle Band Commission (%)')
    upper_rate = fields.Float(required=True, string='Upper Band Commission (%)')

    # Persist only estimates from an explicit successful calculation.
    # Ledger/list/form/export reads never trigger the full-period scan.
    ledger_cache_json = fields.Json(readonly=True, copy=False)
    ledger_cache_date = fields.Datetime(
        string='Last Invoiced Calculation', readonly=True, copy=False)

    def write(self, vals):
        inputs = {
            'active', 'salesperson_id', 'company_ids', 'date_from', 'date_to',
            'currency_id', 'invoiced_stage_ids', 'excluded_tag_ids',
            'excluded_lead_ids', 'excluded_invoice_ids', 'target_usd',
            'threshold_usd', 'threshold_mode', 'lower_margin', 'upper_margin',
            'lower_rate', 'middle_rate', 'upper_rate',
        }
        # A policy edit invalidates the old result, rather than presenting
        # values computed under different rules.
        if inputs.intersection(vals):
            vals = dict(vals, ledger_cache_json=False, ledger_cache_date=False)
        return super().write(vals)

    def _store_invoiced_ledger_cache(self, rows):
        """Map results onto exactly one existing active ledger row per invoice."""
        self.ensure_one()
        if not self.env.user.has_group('nil_sales_commission.group_nil_commission_manager'):
            raise AccessError(_('Commission Manager access is required.'))
        if self.company_ids - self.env.user.company_ids:
            raise AccessError(_('Access to all policy companies is required.'))
        Preview = self.env['nil.training.commission.preview']
        invoices = self.env['account.move'].sudo().browse([row['invoice_id'] for row in rows])
        by_invoice = {inv.id: Preview._key(inv) for inv in invoices}
        rows_by_key = {by_invoice[row['invoice_id']]: row for row in rows}
        Ledger = self.env['nil.sales.commission'].sudo().with_context(
            allowed_company_ids=self.company_ids.ids)
        ledger_rows = Ledger.search([
            ('active', '=', True), ('invoice_id', '!=', False),
            ('salesperson_id', '=', self.salesperson_id.id),
            ('company_id', 'in', self.company_ids.ids),
            ('invoice_id.invoice_date', '>=', self.date_from),
            ('invoice_id.invoice_date', '<=', self.date_to),
            ('state', 'not in', ['excluded', 'cancelled']),
        ], order='id')
        canonical = set()
        cache = {'_formula': 'lcp_rate_card_v2'}
        for ledger in ledger_rows:
            key = Preview._key(ledger.invoice_id)
            if key in canonical:
                continue
            canonical.add(key)
            # A historical paid record remains authoritative; never put
            # the same invoice's calculation onto another pending record.
            row = rows_by_key.get(key)
            if not row or ledger.state == 'paid':
                continue
            cache[str(ledger.id)] = {
                'invoice_id': ledger.invoice_id.id,
                'basis_usd': row['basis_usd'],
                'cumulative_usd': row['cumulative_usd'],
                'commission_rate': row['commission_rate'],
                'commission_usd': row['commission_usd'],
                'status': row['status'],
                'payment_threshold_met': row['payment_threshold_met'],
                'notes': str(row['notes'] or ''),
            }
        self.write({
            'ledger_cache_json': cache,
            'ledger_cache_date': fields.Datetime.now(),
        })

    @api.constrains('date_from', 'date_to', 'threshold_usd', 'target_usd', 'salesperson_id', 'active',
                    'lower_margin', 'upper_margin', 'lower_rate', 'middle_rate',
                    'upper_rate', 'currency_id', 'company_ids')
    def _check_policy(self):
        usd = self.env.ref('base.USD')
        for policy in self:
            if not policy.company_ids or policy.currency_id != usd:
                raise ValidationError(_('Select companies and use USD for this policy.'))
            if policy.active and self.search_count([
                ('id', '!=', policy.id), ('active', '=', True),
                ('salesperson_id', '=', policy.salesperson_id.id),
                ('company_ids', 'in', policy.company_ids.ids),
                ('date_from', '<=', policy.date_to), ('date_to', '>=', policy.date_from),
            ]):
                raise ValidationError(_('Overlapping active policies for this salesperson and companies are not allowed.'))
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
    total_basis_usd = fields.Monetary(string='Total Invoiced Rate Card (USD)', currency_field='currency_id', readonly=True)
    annual_basis_usd = fields.Monetary(string='Accumulated Posted Training USD', currency_field='currency_id', readonly=True)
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
        return course._nil_commission_crm_root()

    @api.model
    def _sale_course(self, line, courses):
        if line.is_downpayment:
            return courses.browse()
        if line.nil_sync_training_id:
            return line.nil_sync_training_id._nil_commission_match_root(courses)
        matches = courses.filtered(lambda course: course.training_id == line.product_id)
        return matches if len(matches) == 1 else courses.browse()

    @api.model
    def _commercial_lines(self, move):
        return move.invoice_line_ids.filtered(
            lambda line: line.display_type in (False, 'product') and abs(line.price_subtotal) > 1e-8
        )

    def _course_data(self, inv, orders, candidates, course):
        """Use live, original CRM LCP exclusively; never stale snapshots."""
        currency = course.lcp_currency_id
        revenue = course.price
        margin = course.lcp_profit_margin * 100.0 if revenue > 0 else None
        # Automatic policies use the margin exactly as shown in the LCP.
        lcp_margin = margin
        lcp_note = False
        if course.lcp_unassigned_logistics_count:
            lcp_note = _('Check the LCP: some flights/hotels are not assigned to a course.')
        # Completed deals: margin is the CRM training price minus the
        # PO (or Sales Order) amount, for the lead as a whole.
        lead = course.lead_id
        info = False
        if lead and is_completed_stage(lead.stage_id.name):
            margin = None
            courses = lead.training_course_ids
            price = sum(courses.mapped('price'))
            if (currency and price > 0
                    and len(courses.mapped('lcp_currency_id')) == 1
                    and all(c.price > 0 and c.lcp_currency_id for c in courses)):
                cost, source = lead._nil_completed_order_cost(currency)
                if cost is not None:
                    margin = (price - cost) / price * 100.0
                    if source == 'so':
                        info = _('No PO found: margin calculated from the Sales Order amount.')
        # Unassigned costs mean the per-training LCP is not complete.
        if (not lead or not is_completed_stage(lead.stage_id.name)):
            if course.lcp_unassigned_logistics_count:
                margin = None
            if not course.lcp_cost_learning_partner:
                margin = None
        card = course._nil_commission_lcp_rate_card()
        planned_usd = 0.0
        terms = self.env['sale.order.line'].sudo()
        for order in orders:
            for line in order.order_line.filtered(
                lambda row: row.display_type in (False, 'product') and not row.is_downpayment
            ):
                matched = self._sale_course(line, candidates)
                if not matched and not line.nil_sync_training_id:
                    billed = self._commercial_lines(inv).filtered(
                        lambda invoice_line: invoice_line.sale_line_ids == line)
                    if len(billed) == 1:
                        matched = inv._nil_commission_single_snapshot_course(billed, candidates)
                matched = matched or inv._nil_commission_only_course(line, candidates)
                if matched == course:
                    terms |= line
                    val = self._usd(line.price_subtotal, order.currency_id, inv.company_id, inv.invoice_date)
                    if val is None:
                        return None
                    planned_usd += val
        if not terms:
            planned_usd = self._usd(revenue, currency, inv.company_id, inv.invoice_date)
        # For a single undisputed, full-quantity contract line, use the
        # full card even when the posted invoice is rounded differently.
        full_quantity = False
        if len(terms) == 1 and len(orders) == 1 and not orders.order_line.filtered('is_downpayment'):
            line = terms[0]
            billed = self._commercial_lines(inv).filtered(lambda l: l.sale_line_ids == line)
            if (billed and line.product_uom_qty > 0
                    and all(l.product_uom_id == line.product_uom for l in billed)):
                full_quantity = abs(sum(billed.mapped('quantity')) - line.product_uom_qty) < 1e-8
        return {
            'method': course.payment_method,
            'margin': margin,
            'lcp_margin': lcp_margin,
            'lcp_note': lcp_note,
            'info': info,
            'card_usd': self._usd(card, currency, inv.company_id, inv.invoice_date),
            'contract_usd': planned_usd,
            'full_quantity': full_quantity,
        }

    @api.model
    def _identified_courses(self, inv):
        orders, candidates, leads = inv._nil_commission_lcp_candidates()
        return orders, candidates

    def _invoice_allocations(self, inv):
        orders, candidates, leads = inv._nil_commission_lcp_candidates()
        if inv.pro_service_ids or orders.mapped('pro_service_ids'):
            return ((None, _('Mixed Training / Professional Services invoice.'))
                    if candidates else (None, None))
        courses, reason = inv._nil_commission_lcp_courses()
        if reason:
            return self._whole_deal_allocations(inv, orders, candidates, leads) or (None, reason)
        course_data = {}
        for course in courses:
            data = self._course_data(inv, orders, candidates, course)
            if data is None:
                return None, _('Missing contract currency information.')
            course_data[course.id] = data

        amounts = defaultdict(float)
        for line in self._commercial_lines(inv):
            amount = self._usd(line.price_subtotal, inv.currency_id, inv.company_id, inv.invoice_date)
            if amount is None:
                return None, _('Missing invoice currency.')
            linked = inv._nil_commission_lcp_line(line, candidates)
            if linked and linked.id in course_data:
                amounts[linked.id] += amount
                continue
            sale_lines = line.sale_line_ids
            if sale_lines and all(sale_lines.mapped('is_downpayment')) and len(orders) == 1:
                weights = {key: max(data['contract_usd'] or 0.0, 0.0)
                           for key, data in course_data.items()}
                total = sum(weights.values())
                if not total:
                    return None, _('Down payment cannot be allocated to the training contract.')
                for key, weight in weights.items():
                    amounts[key] += amount * weight / total
                continue
            return None, _('Invoice line cannot be attributed to exactly one training.')

        invoiced = self._usd(inv.amount_untaxed, inv.currency_id, inv.company_id, inv.invoice_date)
        if invoiced is None or abs(sum(amounts.values()) - invoiced) > 0.05:
            return None, _('Training allocation does not reconcile with untaxed invoice total.')
        if any(amount < -0.01 for amount in amounts.values()):
            return None, _('Negative portion requires review (down payment or adjustment).')
        return [(key, max(amount, 0.0), course_data[key]) for key, amount in amounts.items()], None

    def _whole_deal_allocations(self, inv, orders, candidates, leads):
        """Invoice lines without a course link: spread the invoice over all
        courses of its deal, in proportion to their prices.
        """
        if not self.policy_id.auto_ledger or len(leads) != 1 or not candidates:
            return None
        prices = {}
        for course in candidates:
            value = self._usd(course._nil_commission_net_price(), course.lcp_currency_id,
                              inv.company_id, inv.invoice_date)
            if not value or value <= 0:
                return None
            prices[course] = value
        deal = sum(prices.values())
        invoiced = self._usd(inv.amount_untaxed, inv.currency_id, inv.company_id, inv.invoice_date)
        # The order total is the contract; it may differ from the course
        # prices, e.g. when only the company's share is billed.
        ordered = [self._usd(order.amount_untaxed, order.currency_id, inv.company_id,
                             inv.invoice_date) for order in orders]
        if invoiced is None or invoiced < 0 or None in ordered:
            return None
        contract = sum(ordered) or deal
        note = (_('Invoice shared over all courses of the deal.') if len(candidates) > 1 else False)
        result = []
        for course, price in prices.items():
            data = self._course_data(inv, orders, candidates, course)
            if data is None:
                return None
            weight = price / deal
            data.update(contract_usd=contract * weight, full_quantity=False,
                        lcp_note=' '.join(filter(None, [note, data['lcp_note']])) or False)
            result.append((course.id, invoiced * weight, data))
        return result, None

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

    def _calculate_invoiced_values(self, check_access=True):
        self.ensure_one()
        if check_access and not self.env.user.has_group('nil_sales_commission.group_nil_commission_manager'):
            raise AccessError(_('Commission Manager access is required.'))
        policy = self.policy_id
        policy._check_policy()
        if check_access and policy.company_ids - self.env.user.company_ids:
            raise AccessError(_('You must have access to all companies selected in the policy.'))
        usd = self.env.ref('base.USD')
        automatic = policy.auto_ledger
        Move = self.env['account.move'].sudo().with_context(allowed_company_ids=policy.company_ids.ids)
        internal_partners = policy.company_ids.sudo().mapped('partner_id.commercial_partner_id').ids
        invoices = Move.search([
            ('move_type', '=', 'out_invoice'), ('state', '=', 'posted'),
            ('company_id', 'in', policy.company_ids.ids),
            ('invoice_date', '<=', policy.date_to),
            ('partner_id.commercial_partner_id', 'not in', internal_partners),
        ], order='invoice_date, id')

        # Earlier invoices, other salespeople and excluded invoices still
        # consume their invoiced share of a Rate Card. Only the selected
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
        # Completed is always commission-eligible alongside configured Invoiced stages.
        # CRM stage progression must never remove an otherwise eligible invoice.
        stages = (policy.invoiced_stage_ids.sudo() or self.env['crm.stage'].sudo().search([
            ('name', '=ilike', 'Invoiced')]))
        stages |= self.env['crm.stage'].sudo().search([
            ('name', '=ilike', 'Completed%')])
        for group in groups.values():
            selected = group.filtered(lambda move: (
                (move.invoice_user_id if automatic else move._nil_get_deal_salesperson())
                == policy.salesperson_id
                and not move.exclude_from_commission
                and move.id not in policy.excluded_invoice_ids.ids
            ))
            invoice = selected[:1] or group[0]
            orders, candidates, leads = invoice._nil_commission_lcp_candidates()
            excluded_project = bool(
                leads & policy.excluded_lead_ids.sudo()
                or leads.mapped('tag_ids') & policy.excluded_tag_ids.sudo()
            )
            # Include both Invoiced and Completed CRM leads in commission rows.
            # Moving a lead to Completed must not remove earlier invoicing.
            # Automatic policies depend on collection, not on the CRM stage.
            stage_eligible = bool(leads and (
                automatic or all(lead.stage_id in stages for lead in leads)))
            period_scope = bool(selected and not excluded_project
                                and invoice.invoice_date >= policy.date_from)
            in_period = period_scope and (stage_eligible or not leads)
            counts_for_target = period_scope and bool(leads)
            allocations, reason = self._invoice_allocations(invoice)
            if allocations is None and not reason:
                continue
            if in_period and not leads:
                reason = _('No CRM lead or Invoiced stage could be verified.')
            if in_period:
                duplicate_count += len(group) - 1
            # Legacy duplicate accounting documents with conflicting totals
            # cannot be silently treated as a reliable invoice.
            if any(abs(other.amount_untaxed - invoice.amount_untaxed) > 0.01
                   or other._nil_get_deal_salesperson() != invoice._nil_get_deal_salesperson()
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
            info = False
            # An unresolved historical allocation may already have consumed
            # this card. Block later automatic Rate Card estimates for that source.
            candidate_cards = {
                course.id for course in candidates if course.payment_method in ('cash', 'clc')
            }
            if not reason and allocations:
                for key, amount, data in allocations:
                    net_amount = amount * factor
                    if automatic and data['method'] == 'cash':
                        # Cash: what was invoiced, before tax and net of credits.
                        portion = net_amount
                    elif data['method'] in ('cash', 'clc'):
                        if key in blocked_card:
                            reason = _('An earlier invoice sharing this Rate Card requires review.')
                            break
                        contract = data['contract_usd'] or 0.0
                        card = data['card_usd'] or 0.0
                        portion = allocate_rate_card(
                            net_amount, contract, card, used_card[key],
                            full_quantity=data['full_quantity'], refund_factor=factor)
                        if portion is None:
                            reason = _('LCP Rate Card or invoiced contract information is missing.')
                            break
                    else:
                        reason = _('Training payment method is missing.')
                        break
                    details.append((key, portion, data))
                if reason:
                    blocked_card.update(candidate_cards)
                if not reason:
                    for key, portion, data in details:
                        used_card[key] += portion
                        basis += portion
                        if portion <= 0.0:
                            continue
                        margin = data['lcp_margin'] if automatic else data['margin']
                        rate = commission_rate(margin, policy.lower_margin,
                            policy.upper_margin, policy.lower_rate,
                            policy.middle_rate, policy.upper_rate)
                        if rate is None:
                            reason = (
                                _('Enter the training price in the LCP.')
                                if automatic else
                                _('Training margin is unavailable; basis is identified only.'))
                            continue
                        info = info or (data['lcp_note'] if automatic else data['info'])
                        margins.append((portion, margin))
                        potential += portion * rate / 100.0
            elif reason:
                blocked_card.update(candidate_cards)
            if not in_period and not counts_for_target:
                continue
            prepared.append({
                'invoice': invoice, 'basis': usd.round(basis),
                'show': in_period, 'counts_for_target': counts_for_target,
                'potential': potential, 'margin': (
                    sum(amount * margin for amount, margin in margins) / basis
                    if basis > 0 and not reason else 0.0),
                'reason': reason, 'info': info,
            })

        total_basis = sum(row['basis'] for row in prepared if row['show'])
        annual_basis = sum(row['basis'] for row in prepared if row['counts_for_target'])
        running_basis = 0.0
        total_commission = 0.0
        rows = []
        review = 0
        for row in prepared:
            invoice = row['invoice']
            basis = row['basis']
            if row['counts_for_target']:
                running_basis += basis
            if not row['show']:
                continue
            eligible = threshold_eligible(running_basis, annual_basis, policy.threshold_usd,
                                           policy.threshold_mode == 'retroactive')
            reason = row['reason']
            # Always display the margin-based Invoiced estimate. The minimum
            # is a separate settlement condition, never a zero commission rate.
            rate, raw_estimate = invoiced_estimate(basis, row['potential'], bool(reason))
            commission = usd.round(raw_estimate)
            if reason:
                review += 1
            total_commission += commission
            rows.append({
                'invoice_id': invoice.id, 'company_id': invoice.company_id.id,
                'invoice_date': invoice.invoice_date,
                'basis_usd': basis, 'cumulative_usd': (
                    annual_basis if policy.threshold_mode == 'retroactive' else running_basis),
                'margin_pct': row['margin'],
                'commission_rate': rate,
                'payment_threshold_met': eligible,
                'commission_usd': commission,
                'status': ('review' if reason else 'eligible' if eligible else 'below'),
                'notes': reason or row['info'] or '',
            })
        return rows, {
            'total_basis_usd': total_basis,
            'annual_basis_usd': annual_basis,
            'total_commission_usd': total_commission,
            'threshold_reached': threshold_eligible(annual_basis, annual_basis, policy.threshold_usd),
            'review_count': review, 'duplicate_count': duplicate_count,
            'unlinked_credit_count': unmatched_credits,
        }

    def action_refresh(self):
        self.ensure_one()
        rows, totals = self._calculate_invoiced_values()
        self.write(dict(totals, line_ids=[Command.clear()] + [Command.create(row) for row in rows]))
        policy = self.policy_id
        policy._store_invoiced_ledger_cache(rows)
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
    basis_usd = fields.Monetary(currency_field='currency_id', readonly=True, string='Rate Card (USD)')
    cumulative_usd = fields.Monetary(currency_field='currency_id', readonly=True, string='Total Invoiced USD')
    margin_pct = fields.Float(readonly=True, string='Weighted Margin (%)')
    commission_rate = fields.Float(readonly=True, string='Effective Commission (%)')
    commission_usd = fields.Monetary(currency_field='currency_id', readonly=True, string='Estimated Commission USD')
    payment_threshold_met = fields.Boolean(string='Eligibility Met', readonly=True)
    status = fields.Selection([('review', 'Review'), ('eligible', 'Calculated'), ('below', 'Calculated')], readonly=True)
    notes = fields.Char(readonly=True, string='Review Reason')

    _sql_constraints = [
        ('unique_preview_invoice', 'unique(preview_id, invoice_id)',
         'The same invoice cannot appear twice in a preview.'),
    ]

