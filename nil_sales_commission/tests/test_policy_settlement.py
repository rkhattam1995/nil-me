"""Automatic policy settlement. All bands and amounts here are fictitious."""
from datetime import date

from odoo import Command
from odoo.exceptions import UserError
from odoo.tests import tagged
from odoo.addons.account.tests.common import AccountTestInvoicingCommon

LOWER, UPPER = 40.0, 60.0
MIDDLE_RATE, UPPER_RATE = 3.0, 6.0
LATE = 10.0


@tagged('post_install', '-at_install')
class TestPolicySettlement(AccountTestInvoicingCommon):

    @classmethod
    def setUpClass(cls, chart_template_ref=None):
        super().setUpClass(chart_template_ref=chart_template_ref)
        cls.env.user.groups_id |= (
            cls.env.ref('nil_sales_commission.group_nil_commission_manager')
            | cls.env.ref('sales_team.group_sale_manager')
            | cls.env.ref('purchase.group_purchase_manager'))
        cls.usd = cls.env.ref('base.USD')
        cls.am = cls.env['res.users'].create({
            'name': 'Baraa Abo Saleh', 'login': 'am_test',
            'company_ids': [Command.set(cls.env.companies.ids)],
            'company_id': cls.env.company.id,
            'groups_id': [Command.link(cls.env.ref('base.group_user').id)]})
        cls.Ledger = cls.env['nil.sales.commission']

    def _policy(self, **vals):
        return self.env['nil.training.commission.policy'].create(dict({
            'name': 'P', 'salesperson_id': self.am.id, 'auto_ledger': True,
            'company_ids': [Command.set(self.env.company.ids)],
            'date_from': '2026-06-16', 'date_to': '2026-12-31', 'threshold_usd': 0,
            'lower_margin': LOWER, 'upper_margin': UPPER, 'lower_rate': 0,
            'middle_rate': MIDDLE_RATE, 'upper_rate': UPPER_RATE,
            'late_deduction_pct': LATE}, **vals))

    def _deal(self, method='cash', price=10000.0, margin=70.0, card=0.0, invoice=True, vat=0.0, other_product=False, extra=(), currency=None):
        product = self.env['product.product'].create({
            'name': 'Course', 'type': 'service', 'invoice_policy': 'order', 'taxes_id': False})
        lead = self.env['crm.lead'].create({
            'name': 'Deal', 'partner_id': self.partner_a.id, 'user_id': self.am.id,
            'currency_id': (currency or self.usd).id, 'type': 'opportunity'})
        vals = {
            'lead_id': lead.id, 'training_id': product.id, 'payment_method': method,
            'no_of_student': 10, 'location': 'Online', 'price': price,
            'lcp_cost_learning_partner': 'EnterOne', 'lcp_instructor_source': 'vendor'}
        if method == 'clc':
            vals.update(lcp_rate_card_per_seat=card / 10.0)
        course = self.env['training.course'].create(vals)
        cost = price * (1 - margin / 100.0)
        if method == 'clc':
            course.lcp_partner_share_pct = cost / card * 100.0
        else:
            course.write({'lcp_clcs_per_seat': cost / 10.0, 'lcp_vat_rate': vat})
        course.price = price * (1 + vat / 100.0)
        self.assertAlmostEqual(course.lcp_total_costs, cost, 4)
        if not vat:
            self.assertAlmostEqual(course.lcp_profit_margin * 100, margin, 4)
        # Legacy documents: invoiced product differs from the CRM training.
        if other_product:
            product = self.env['product.product'].create({
                'name': 'Generic', 'type': 'service', 'invoice_policy': 'order', 'taxes_id': False})
            course = self.env['training.course']
        for amount in extra:
            second = self.env['training.course'].create(dict(vals, lcp_clcs_per_seat=0))
            second.write({'lcp_clcs_per_seat': amount * (1 - margin / 100.0) / 10.0,
                          'lcp_vat_rate': 0})
            second.price = amount
        billed = price + sum(extra)
        order = self.env['sale.order'].create({
            'partner_id': self.partner_a.id, 'opportunity_id': lead.id, 'user_id': self.am.id,
            'pricelist_id': self.env['product.pricelist'].create(
                {'name': 'List', 'currency_id': (currency or self.usd).id}).id,
            'order_line': [Command.create({
                'product_id': product.id, 'product_uom_qty': 1, 'price_unit': billed,
                'tax_id': False, 'nil_sync_training_id': course.id})]})
        order.with_context(nil_skip=True).action_confirm()
        self.assertAlmostEqual(order.amount_untaxed, billed)
        move = self._invoice(order) if invoice else None
        return lead, order, move

    def _invoice(self, order, when='2026-07-01', due='2026-07-31'):
        move = order._create_invoices(final=True)
        move.write({'invoice_date': when, 'invoice_date_due': due,
                    'invoice_payment_term_id': False, 'invoice_user_id': self.am.id})
        move.invoice_date_due = due
        move.action_post()
        return move

    def _pay(self, move, when='2026-07-20', amount=None):
        vals = {'payment_date': when}
        if amount:
            vals['amount'] = amount
        self.env['account.payment.register'].with_context(
            active_model='account.move', active_ids=move.ids).create(vals)._create_payments()

    def _rows(self, move):
        self.Ledger._nil_refresh_settlement(self.am)
        return self.Ledger.search([
            ('invoice_id', '=', move.id), ('settlement_hidden', '=', False),
            ('state', '!=', 'cancelled')])

    def test_uncollected_and_partial_are_hidden(self):
        self._policy()
        move = self._deal()[2]
        self.assertFalse(self._rows(move))
        self._pay(move, amount=4000)
        self.assertEqual(move.payment_state, 'partial')
        self.assertFalse(self._rows(move))
        self._pay(move)
        row = self._rows(move)
        self.assertEqual((row.state, row.training_value), ('draft', 10000))
        self.assertAlmostEqual(row.commission_amount, 10000 * UPPER_RATE / 100)
        self.assertEqual(row.currency_id, self.usd)
        self.assertEqual(len(self._rows(move)), 1)

    def test_bands(self):
        self._policy()
        for margin, rate in ((LOWER - 1, 0), (LOWER, MIDDLE_RATE), (UPPER - 0.5, MIDDLE_RATE),
                             (UPPER, UPPER_RATE)):
            move = self._deal(margin=margin)[2]
            self._pay(move)
            row = self._rows(move)
            self.assertAlmostEqual(row.commission_rate, rate, 6)
            self.assertEqual(row.settlement_ready, bool(rate))
            if not rate:
                with self.assertRaises(UserError):
                    row.action_approve()

    def test_cash_basis_excludes_vat(self):
        self._policy()
        move = self._deal(margin=70, vat=20)[2]
        self._pay(move)
        self.assertEqual(self._rows(move).training_value, 10000)

    def test_profit_details_are_always_visible(self):
        self._policy()
        move = self._deal(other_product=True, extra=(5000,))[2]
        self._pay(move)
        row = self._rows(move)
        self.assertFalse(row.profit_lcp_review)
        self.assertAlmostEqual(row.profit_training_value, 15000)
        self.assertAlmostEqual(row.profit_margin_pct, 0.7)
        self.assertTrue(row.profit_total_costs and row.profit_nilme_share)

    def test_existing_policy_becomes_automatic(self):
        policy = self._policy(auto_ledger=False)
        move = self._deal()[2]
        self._pay(move)
        policy._nil_activate_automatic_ledger(self.am.name)
        self.assertTrue(policy.auto_ledger)
        self.assertTrue(self._rows(move).settlement_ready)

    def test_course_without_learning_partner(self):
        self._policy()
        lead, _order, move = self._deal()
        lead.training_course_ids.write({'lcp_cost_learning_partner': False, 'price': 10000})
        self._pay(move)
        self.assertTrue(self._rows(move).settlement_ready)

    def test_clc_uses_rate_card(self):
        self._policy()
        move = self._deal('clc', price=9000, margin=70, card=12000)[2]
        self._pay(move)
        row = self._rows(move)
        self.assertAlmostEqual(row.training_value, 12000)
        self.assertAlmostEqual(row.commission_amount, 12000 * UPPER_RATE / 100)

    def test_late_collection(self):
        self._policy()
        for paid, months in (('2026-08-30', 0), ('2026-09-29', 1), ('2026-09-30', 2)):
            move = self._deal()[2]
            self._pay(move, paid)
            row = self._rows(move)
            self.assertEqual(row.settlement_late_months, months)
            self.assertAlmostEqual(
                row.commission_amount, 10000 * UPPER_RATE / 100 * (1 - LATE / 100 * months))

    def test_minimum_counts_uncollected_and_low_margin(self):
        self._policy(threshold_usd=15000)
        move = self._deal()[2]
        self._pay(move)
        row = self._rows(move)
        self.assertFalse(row.settlement_ready)
        with self.assertRaises(UserError):
            row.action_approve()
        self._deal(margin=5)
        self.assertTrue(self._rows(move).settlement_ready)

    def test_reject_is_final_and_approval_follows_figures(self):
        policy = self._policy()
        move, other = self._deal()[2], self._deal()[2]
        self._pay(move)
        self._pay(other)
        rejected, approved = self._rows(move), self._rows(other)
        rejected.action_exclude()
        self.assertEqual(self._rows(move).state, 'excluded')
        approved.with_context(nil_auto_sync=True).write({'state': 'pending'})
        self.assertEqual(self._rows(other).state, 'pending')
        policy.upper_rate = UPPER_RATE + 1
        self.assertEqual(self._rows(other).state, 'draft')

    def test_paid_history_untouched_and_open_old_rows_replaced(self):
        old_paid, old_open = self._deal()[2], self._deal()[2]
        rows = self.Ledger.search([('invoice_id', 'in', (old_paid | old_open).ids)])
        paid = rows.filtered(lambda r: r.invoice_id == old_paid) or self.Ledger.create({
            'invoice_id': old_paid.id, 'salesperson_id': self.am.id, 'training_value': 5000})
        paid.with_context(nil_skip_paid_lock=True, nil_auto_sync=True).write(
            {'training_value': 5000, 'state': 'paid'})
        before = (paid.commission_rate, paid.commission_amount)
        self.assertEqual(before[0], 2.0)
        self._policy()
        self._pay(old_paid)
        self.Ledger._nil_refresh_settlement(self.am)
        paid.notes = 'edited'
        old_paid.write({'invoice_user_id': self.am.id})
        old_paid._nil_sync_sales_commission()
        self.assertEqual((paid.state, paid.commission_rate, paid.commission_amount),
                         ('paid',) + before)
        self.assertFalse(self._rows(old_open))

    def test_completed_lead_has_one_invoice_row(self):
        lead, order, move = self._deal()
        stage = self.env['crm.stage'].create({'name': 'Completed'})
        lead.write({'stage_id': stage.id, 'date_closed': '2026-07-05'})
        self.Ledger._nil_sync_completed_leads(lead)
        self.assertTrue(self.Ledger.search(
            [('lead_id', '=', lead.id), ('auto_key', '=', 'completed')]))
        self._policy()
        self._pay(move)
        row = self._rows(move)
        self.assertFalse(row.superseded_by_completed)
        self.assertTrue(row.settlement_ready)
        self.Ledger._nil_sync_completed_leads()
        self.assertFalse(self.Ledger.search([
            ('lead_id', '=', lead.id), ('auto_key', '=', 'completed'),
            ('state', '!=', 'cancelled')]))

    def test_advance_waits_for_the_final_invoice(self):
        self._policy()
        lead, order, _move = self._deal(invoice=False)
        wizard = self.env['sale.advance.payment.inv'].with_context(
            active_model='sale.order', active_ids=order.ids).create({
                'advance_payment_method': 'percentage', 'amount': 40})
        advance = wizard._create_invoices(order)
        advance.write({'invoice_date': '2026-07-01', 'invoice_user_id': self.am.id})
        advance.action_post()
        self._pay(advance)
        self.assertEqual(advance.payment_state, 'paid')
        self.assertFalse(self._rows(advance))
        final = self._invoice(order)
        self.assertFalse(self._rows(advance))
        self._pay(final)
        rows = self._rows(advance) | self._rows(final)
        self.assertEqual(len(rows), 2)
        self.assertAlmostEqual(sum(rows.mapped('commission_amount')), 10000 * UPPER_RATE / 100)

    def test_out_of_period_and_no_policy(self):
        move = self._deal()[2]
        self._policy(date_from='2026-07-02')
        self._pay(move)
        self.assertFalse(self._rows(move))

    def _payout_policy(self):
        sar = self.env.ref('base.SAR')
        sar.active = True
        self._policy(payout_currency_id=sar.id, payout_rate=3.75)
        return sar

    def test_payout_in_fixed_currency(self):
        sar = self._payout_policy()
        # A misleading Odoo rate must not affect a fixed-rate payout.
        self.env['res.currency.rate'].create({
            'currency_id': sar.id, 'name': '2026-01-01', 'rate': 9.0,
            'company_id': self.env.company.id})
        usd_move, sar_move = self._deal()[2], self._deal(currency=sar)[2]
        self.assertEqual((usd_move.currency_id, sar_move.currency_id), (self.usd, sar))
        self._pay(usd_move)
        self._pay(sar_move)
        full = 10000 * UPPER_RATE / 100
        row = self._rows(usd_move)
        self.assertEqual(row.payout_currency_id, sar)
        self.assertAlmostEqual(row.payout_amount, full * 3.75, 2)
        # Already SAR: paid on its original amount.
        self.assertAlmostEqual(self._rows(sar_move).payout_amount, full, 1)

    def test_payment_entry_in_payout_currency(self):
        sar = self._payout_policy()
        row = self._paid_row()
        lines = row.move_id.line_ids
        self.assertEqual(lines.currency_id, sar)
        self.assertAlmostEqual(max(lines.mapped('amount_currency')), row.payout_amount)
        self.assertAlmostEqual(max(lines.mapped('debit')), row.commission_amount)

    def test_payment_account_with_its_own_currency(self):
        sar = self._payout_policy()
        aed = self.env.ref('base.AED')
        aed.active = True
        row = self._paid_row(account_currency=aed)
        credit = row.move_id.line_ids.filtered('credit')
        self.assertEqual(credit.currency_id, aed)
        self.assertAlmostEqual(-credit.amount_currency, row.commission_amount * 3.6725, 2)
        self.assertEqual((row.move_id.line_ids - credit).currency_id, sar)

    def test_default_payout_stays_in_dirhams(self):
        self.env.ref('base.AED').active = True
        self._policy()
        row = self._paid_row()
        self.assertEqual(row.move_id.line_ids.currency_id, self.env.ref('base.AED'))
        self.assertAlmostEqual(
            max(row.move_id.line_ids.mapped('amount_currency')), row.commission_amount * 3.6725, 2)

    def _paid_row(self, account_currency=None):
        company = self.env.company
        move = self._deal()[2]
        self._pay(move)
        row = self._rows(move)
        self.env['account.journal'].create({
            'name': 'Incentive', 'code': 'INCT', 'type': 'general', 'company_id': company.id})
        for code, name, kind in (('82109', 'Incentive - Operation', 'expense'),
                                 ('512022', 'Bank Emirates', 'asset_current')):
            self.env['account.account'].create({
                'code': code, 'name': name, 'account_type': kind, 'company_id': company.id,
                'currency_id': account_currency.id if account_currency and code == '512022'
                else False})
        row.action_approve()
        self.assertEqual(row.state, 'pending')
        row.action_mark_paid()
        self.assertEqual(row.state, 'paid')
        amount = row.commission_amount
        self.Ledger._nil_refresh_settlement(self.am)
        self.assertEqual((row.state, row.commission_amount), ('paid', amount))
        return row

    def test_unlinked_product_uses_the_only_course(self):
        self._policy()
        for method, card, basis in (('cash', 0, 10000), ('clc', 12000, 12000)):
            move = self._deal(method, card=card, other_product=True)[2]
            self._pay(move)
            row = self._rows(move)
            self.assertAlmostEqual(row.training_value, basis)
            self.assertAlmostEqual(row.commission_rate, UPPER_RATE)

    def test_unlinked_product_with_several_courses(self):
        self._policy()
        whole = self._deal(other_product=True, extra=(5000,))[2]
        self._pay(whole)
        row = self._rows(whole)
        self.assertAlmostEqual(row.training_value, 15000)
        self.assertAlmostEqual(row.commission_amount, 15000 * UPPER_RATE / 100)
        # Another total: which course was billed is unknown, never estimated.
        lead, _order, move = self._deal(other_product=True, extra=(5000,))
        lead.training_course_ids[0].price += 100
        self._pay(move)
        row = self._rows(move)
        self.assertFalse(row.settlement_ready)
        self.assertEqual(row.commission_amount, 0)
        self.assertTrue(row.profit_training_value)
