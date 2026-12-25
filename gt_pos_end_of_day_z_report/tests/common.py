from datetime import datetime, time, timedelta

from odoo import Command, fields
from odoo.addons.point_of_sale.tests.common import TestPoSCommon
from odoo.tests.common import new_test_user


class ZCommon(TestPoSCommon):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.product = cls.create_product('Z item', cls.categ_basic, 100)
        cls.Store = cls.env['gt.pos.z.store']
        cls.Report = cls.env['gt.pos.z.report']
        cls.day = fields.Date.today()
        cls.noon = datetime.combine(cls.day, time(12))
        cls.config = cls.basic_config
        cls.store = cls.Store.create(dict(name='Z store', pos_config_ids=[Command.set(cls.config.ids)]))

    def make_user(self, manager=False, company=None):
        company = company or self.env.company
        role = 'manager' if manager else 'user'
        return new_test_user(self.env, login='z_' + role, groups='point_of_sale.group_pos_' + role,
                             company_id=company.id, company_ids=[Command.set(company.ids)])

    def generate(self, day=None):
        return self.Report.browse(self.Report.generate(self.store.id, day or self.day))

    def snapshot(self):
        store, day = self.Report._scope(self.store.id, self.day)
        return self.Report._collect(store, day)[0]

    def open(self, cash=0):
        session = self.open_new_session(cash)
        session.start_at = self.noon - timedelta(hours=2)
        return session

    def line(self, price=100, qty=1, tax=None, discount=0, original=None):
        taxes = tax or self.env['account.tax']
        data = taxes.compute_all(price * (1 - discount / 100), self.config.currency_id,
                                 qty, product=self.product)
        return Command.create(dict(product_id=self.product.id, price_unit=price, qty=qty,
                                   tax_ids=[Command.set(taxes.ids)], discount=discount,
                                   refunded_orderline_id=original.id if original else False,
                                   price_subtotal=abs(data['total_excluded']),
                                   price_subtotal_incl=abs(data['total_included'])))

    def order(self, *lines, when=None, payments=None, state='paid', **extra):
        if not self.config.current_session_id:
            self.open()
        order = self.env['pos.order'].create(dict(
            session_id=self.config.current_session_id.id, partner_id=self.customer.id,
            date_order=when or self.noon, lines=list(lines) or [self.line()],
            amount_paid=0, amount_return=0, amount_tax=0, amount_total=0, **extra))
        order._compute_prices()
        if state in ('paid', 'done'):
            for method, amount, change in payments or [(self.cash_pm1, order.amount_total, False)]:
                self.env['pos.payment'].create(dict(pos_order_id=order.id, payment_method_id=method.id,
                                                    amount=amount, is_change=change))
            order._compute_prices()
        order.state = state
        return order

    def refund(self, original, qty=1):
        return self.order(self.line(original.lines.price_unit, -qty, original.lines.tax_ids,
                                    original=original.lines), is_refund=True)

    def close(self, counted):
        self.pos_session.close_session_from_ui({str(self.cash_pm1.id): counted})
        self.pos_session.stop_at = self.noon + timedelta(hours=1)
