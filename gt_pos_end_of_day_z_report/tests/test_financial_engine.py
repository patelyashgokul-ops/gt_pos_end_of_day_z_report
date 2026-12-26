from datetime import timedelta

from odoo.tests import tagged

from .common import ZCommon


@tagged('post_install', '-at_install')
class TestFinance(ZCommon):
    def test_13_sessions(self):
        self.order()
        self.close(100)
        self.open(100)
        self.order(state='done')
        report = self.generate()
        self.assertEqual((report.source_session_count, report.source_order_count, report.net_sales_included),
                         (2, 2, 200))

    def test_14_exclusions(self):
        self.order(state='draft')
        self.order(state='cancel')
        self.assertFalse(self.generate().source_order_count)

    def test_15_empty(self):
        report = self.generate()
        self.assertEqual((report.net_sales_included, report.payment_total, report.tax_amount), (0, 0, 0))

    def test_16_excluded(self):
        self.order(self.line(tax=self.taxes['tax7']))
        report = self.generate()
        self.assertEqual((report.net_sales_excluded, report.tax_line_ids.tax_amount,
                          report.net_sales_included), (100, 7, 107))

    def test_17_included(self):
        self.order(self.line(110, tax=self.taxes['tax10']))
        report = self.generate()
        self.assertEqual((report.net_sales_excluded, report.tax_amount, report.tax_line_ids.taxable_base),
                         (100, 10, 100))

    def test_18_full(self):
        self.refund(self.order(self.line(tax=self.taxes['tax7'])))
        report = self.generate()
        self.assertEqual((report.refund_amount_included, report.tax_line_ids.tax_amount,
                          report.payment_total, report.net_sales_included), (107, 0, 0, 0))

    def test_19_partial(self):
        self.refund(self.order(self.line(qty=10)))
        r = self.generate()
        self.assertEqual((r.sales_amount_included, r.refund_amount_included, r.net_sales_included),
                         (1000, 100, 900))

    def test_20_later(self):
        sale = self.order(when=self.noon - timedelta(days=1))
        yesterday = self.generate(self.day - timedelta(days=1))
        self.refund(sale)
        self.assertEqual((yesterday.net_sales_included, self.generate().net_sales_included), (100, -100))

    def test_21_mixed(self):
        self.order(self.line(), self.line(40, -1))
        r = self.generate()
        self.assertEqual((r.sales_amount_included, r.refund_amount_included, r.net_sales_included,
                          r.unlinked_negative_count), (100, 40, 60, 1))

    def test_22_discount(self):
        self.order(self.line(110, tax=self.taxes['tax10'], discount=10))
        self.assertEqual(self.generate().discount_amount, 11)

    def test_23_mixed_payments(self):
        self.order(payments=[(self.cash_pm1, 40, False), (self.bank_pm1, 60, False)])
        r = self.generate()
        self.assertEqual(sorted(r.payment_line_ids.mapped('net_amount')), [40, 60])
        self.assertEqual(r.payment_total, 100)

    def test_24_change(self):
        self.order(payments=[(self.cash_pm1, 120, False), (self.cash_pm1, -20, True)])
        r = self.generate()
        self.assertEqual((r.payment_total, r.payment_line_ids.outgoing_amount), (100, 20))

    def test_25_rounding(self):
        method = self.env['account.cash.rounding'].create(dict(name='Five cents', rounding=0.05,
            rounding_method='HALF-UP', strategy='add_invoice_line',
            profit_account_id=self.sales_account.id, loss_account_id=self.sales_account.id))
        self.config.write(dict(cash_rounding=True, rounding_method=method.id))
        self.order(self.line(10.02), payments=[(self.cash_pm1, 10, False)])
        r = self.generate()
        self.assertEqual((r.rounding_adjustment, r.payment_reconciliation_difference), (-0.02, 0))

    def test_26_cashiers(self):
        self.order()
        self.order(user_id=self.make_user().id)
        self.assertEqual(len(self.generate().cashier_line_ids), 2)

    def test_27_unknown(self):
        self.order(user_id=False)
        self.assertEqual(self.generate().cashier_line_ids.cashier_identity, 'unknown')

    def test_28_movements(self):
        session = self.open(100)
        session.try_cash_in_out('in', 50, 'float', self.env.user.partner_id.id)
        session.try_cash_in_out('out', 20, 'expenses', self.env.user.partner_id.id)
        self.order(self.line(800))
        self.close(920)
        r = self.generate()
        s = r.session_line_ids
        self.assertEqual((s.opening_cash, s.cash_in_amount, s.cash_out_amount, s.expected_closing_cash,
                          s.actual_closing_cash, s.cash_difference, r.payment_total), (100, 50, 20, 930, 920, -10, 800))

    def test_29_variances(self):
        self.open(100)
        self.close(90)
        self.open(90)
        self.close(95)
        self.assertEqual(sorted(self.generate().session_line_ids.mapped('cash_difference')), [-10, 5])

    def crossing(self):
        self.open().start_at = self.noon - timedelta(days=1, hours=1)
        self.order(when=self.noon - timedelta(days=1))
        self.order(self.line(20))
        self.close(120)
        return self.generate(self.day - timedelta(days=1)), self.generate()

    def test_30_cross_day(self):
        a, b = self.crossing()
        self.assertTrue(a.has_cross_day_sessions and b.has_cross_day_sessions)
        self.assertEqual((a.net_sales_included, b.net_sales_included), (100, 20))

    def test_31_once(self):
        a, b = self.crossing()
        self.assertFalse(a.session_line_ids.cash_assigned_to_report)
        self.assertTrue(b.session_line_ids.cash_count_available)
        self.assertEqual(b.session_line_ids.expected_closing_cash, 120)

    def test_32_open(self):
        self.order()
        self.assertTrue(self.generate().has_open_sessions)

    def test_33_empty_session(self):
        self.open()
        r = self.generate()
        self.assertTrue(r.is_incomplete and r.has_open_sessions)
        self.assertFalse(r.session_line_ids.cash_count_available)

    def test_34_missing(self):
        self.open(100)
        self.pos_session.close_session_from_ui({})
        r = self.generate()
        self.assertTrue(r.is_incomplete)
        self.assertEqual(r.session_line_ids.cash_status, 'missing')

    def test_42_changed(self):
        order = self.order()
        before = self.snapshot()['source_fingerprint']
        order.payment_ids.amount = 99
        after = self.snapshot()
        self.assertNotEqual(before, after['source_fingerprint'])
        self.assertEqual(after['payment_reconciliation_difference'], -1)

    def test_43_same(self):
        self.order()
        self.assertEqual(self.snapshot()['source_fingerprint'], self.generate().source_fingerprint)

    def test_tax_groups_fixed_and_zero(self):
        zero = self.env['account.tax'].create({'name': 'Z zero', 'amount': 0})
        self.order(self.line(110, tax=self.taxes['tax_group_7_10']),
                   self.line(10, tax=self.taxes['tax_fixed006']), self.line(20, tax=zero))
        r = self.generate()
        self.assertEqual(len(r.tax_line_ids), 4)
        self.assertAlmostEqual(sum(r.tax_line_ids.mapped('tax_amount')), r.tax_amount)
        self.assertIn(zero, r.tax_line_ids.tax_id)

    def test_unreconstructable_tax(self):
        order = self.order(self.line(tax=self.taxes['tax7']))
        order.amount_tax = 9
        r = self.generate()
        self.assertTrue(r.has_reconciliation_warnings)
        self.assertFalse(r.tax_line_ids.tax_id)
        self.assertEqual(r.tax_line_ids.tax_amount, 9)

    def test_customer_account(self):
        self.order(payments=[(self.pay_later_pm, 100, False)])
        self.assertEqual(self.generate().payment_line_ids.method_type, 'pay_later')

    def test_non_cash_session(self):
        self.config.payment_method_ids = self.bank_pm1
        self.open()
        self.assertEqual(self.generate().session_line_ids.cash_status, 'na')

    def test_employee_or_user(self):
        if 'employee_id' in self.env['pos.order']._fields:
            for _ in range(2):
                employee = self.env['hr.employee'].sudo().create({'name': 'Same name', 'company_id': self.env.company.id})
                self.order(employee_id=employee.id)
            identities = self.generate().cashier_line_ids.mapped('cashier_identity')
            self.assertEqual(len(set(identities)), 2)
            self.assertTrue(all(i.startswith('hr.employee:') for i in identities))
        else:
            self.order()
            self.assertEqual(self.generate().cashier_line_ids.cashier_identity, f'res.users:{self.env.uid}')

    def test_half_open_search(self):
        yesterday = self.day - timedelta(days=1)
        start, end = self.store._period(yesterday)
        self.order(self.line(20), when=start)
        self.order(self.line(30), when=end)
        self.assertEqual(self.generate(yesterday).net_sales_included, 20)
        self.assertEqual(self.generate().net_sales_included, 30)

    def test_two_registers(self):
        second = self.env['pos.config'].create({'name': 'Second register', 'journal_id': self.invoice_journal.id})
        second.payment_method_ids = self.bank_pm1
        self.store.pos_config_ids = self.config | second
        self.order()
        self.config = second
        self.order(self.line(50), payments=[(self.bank_pm1, 50, False)])
        r = self.generate()
        self.assertEqual(len(r.source_pos_config_ids), 2)
        self.assertEqual((r.source_session_count, r.net_sales_included, r.payment_total), (2, 150, 150))
