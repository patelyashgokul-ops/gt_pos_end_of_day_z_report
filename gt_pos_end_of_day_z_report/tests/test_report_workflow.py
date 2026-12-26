import logging
from datetime import timedelta
from time import perf_counter
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import AccessError, ValidationError
from odoo.tests import tagged, HttpCase

from .common import ZCommon

_logger = logging.getLogger(__name__)
REPORT = 'gt_pos_end_of_day_z_report.report_pos_end_of_day_z'


class WorkflowCommon(ZCommon):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.day -= timedelta(days=2)
        cls.noon -= timedelta(days=2)

    def ready(self, count=100):
        self.order()
        self.close(count)
        return self.generate()

    def final(self):
        r = self.ready()
        r.action_finalize()
        return r

    def review(self, r, note='Reissue for internal review'):
        return r.env['gt.pos.z.review.wizard'].create(dict(report_id=r.id, note=note))

    def outsider(self):
        company = self.env.ref('base.main_company')
        return self.Report.with_user(self.make_user(True, company)).with_context(allowed_company_ids=company.ids)

    def html(self, r):
        return r.env['ir.actions.report']._render_qweb_html(REPORT, r.ids)[0].decode()


@tagged('post_install', '-at_install')
class TestWorkflow(WorkflowCommon):
    def test_46_49_50_generate(self):
        user = self.make_user(True)
        wizard = self.env['gt.pos.z.generate.wizard'].with_user(user).create(
            dict(store_id=self.store.id, business_date=self.day))
        r = self.Report.browse(wizard.action_generate()['res_id'])
        self.assertEqual((r.state, r.generated_by, r.business_date), ('draft', user, self.day))
        self.assertEqual(wizard.action_generate()['res_id'], r.id)
        r.with_user(user).action_finalize()
        self.assertEqual(wizard.action_generate()['res_id'], r.id)

    def test_47_84_generation_access(self):
        for reports in [self.Report.with_user(self.make_user()), self.outsider()]:
            with self.assertRaises(AccessError):
                reports.generate(self.store.id, self.day)

    def test_48_54_55_56_store_date(self):
        self.store.write(dict(timezone='Pacific/Honolulu', business_day_cutoff=1320))
        w = self.env['gt.pos.z.generate.wizard'].create(dict(store_id=self.store.id))
        today = self.store._business_date(fields.Datetime.now())
        self.assertEqual(w.business_date, today)
        self.assertTrue(w.local_period)
        with self.assertRaises(ValidationError):
            self.generate(today + timedelta(days=1))
        r = self.generate(today)
        self.assertTrue(r.active_day)
        with self.assertRaises(ValidationError):
            r.action_finalize()

    def test_51_52_53_102_refresh_atomicity(self):
        self.order()
        r = self.generate()
        name, line = r.name, r.payment_line_ids
        self.order()
        def fail_insert(*args):
            raise ValidationError('fault')

        with patch.object(type(line), '_insert_snapshot', fail_insert):
            with self.assertRaises(ValidationError):
                r.action_refresh()
        self.assertEqual((r.payment_total, r.payment_line_ids), (100, line))
        r.action_refresh()
        self.assertEqual((r.payment_total, r.name, r.id), (200, name, self.generate().id))
        self.assertFalse(line.exists())
        lines = r.payment_line_ids
        r.action_discard()
        self.assertFalse(lines.exists())

    def test_57_58_open(self):
        self.open()
        r = self.generate()
        with self.assertRaises(ValidationError):
            r.action_finalize()
        self.order()
        r.action_refresh()
        with self.assertRaises(ValidationError):
            r.action_finalize()

    def test_59_60_61_62_changed(self):
        r = self.ready()
        self.open(100)
        self.order()
        self.close(200)
        with self.assertRaisesRegex(ValidationError, 'Sources changed'):
            r.action_finalize()
        self.assertEqual(r.state, 'draft')
        r.action_refresh()
        r.action_finalize()
        self.assertEqual((r.state, r.finalized_by, r.payment_total), ('finalized', self.env.user, 200))
        self.assertTrue(r.finalized_at)

    def test_63_rounding(self):
        method = self.env['account.cash.rounding'].create(dict(name='Round', rounding=0.05,
            rounding_method='HALF-UP', strategy='add_invoice_line',
            profit_account_id=self.sales_account.id, loss_account_id=self.sales_account.id))
        self.config.write(dict(cash_rounding=True, rounding_method=method.id))
        self.order(self.line(10.02), payments=[(self.cash_pm1, 10, False)])
        self.close(10)
        r = self.generate()
        self.assertEqual(r.rounding_adjustment, -0.02)
        r.action_finalize()

    def test_64_difference(self):
        order = self.order()
        self.close(100)
        # Simulate inconsistent imported historical data in this rollback-only fixture.
        order.payment_ids.flush_recordset()
        self.env.cr.execute("UPDATE pos_payment SET amount=99 WHERE id=%s", [order.payment_ids.id])
        order.payment_ids.invalidate_recordset(['amount'])
        r = self.generate()
        self.assertEqual(r.payment_reconciliation_difference, -1)
        with self.assertRaises(ValidationError):
            r.action_finalize()

    def test_65_66_67_87_cash(self):
        r = self.ready(90)
        with self.assertRaises(ValidationError):
            r.action_finalize()
        with self.assertRaises(AccessError):
            r.with_user(self.make_user())._confirm('no')
        self.review(r, 'Count checked').action_acknowledge()
        self.assertTrue(r.acknowledged_at)
        self.open(90)
        self.close(100)
        r.action_refresh()
        self.assertFalse(r.acknowledged_by)
        self.assertTrue(r.has_shortage and r.has_excess)
        self.assertEqual(r.cash_difference, 0)
        self.review(r, 'Both counts checked').action_acknowledge()
        r.action_finalize()
        self.assertEqual(r.review_note, 'Both counts checked')

    def test_68_missing(self):
        self.open(100)
        self.pos_session.close_session_from_ui({})
        self.pos_session.stop_at = self.noon
        r = self.generate()
        self.assertEqual(r.session_line_ids.cash_status, 'missing')
        with self.assertRaises(ValidationError):
            r.action_finalize()

    def test_69_not_applicable(self):
        self.config.payment_method_ids = self.bank_pm1
        self.open()
        self.close(0)
        r = self.generate()
        self.assertEqual(r.cash_summary, 'N/A')
        self.assertIn('Not applicable', self.html(r))
        r.action_finalize()

    def test_70_71_72_80_immutability(self):
        r = self.final()
        for state in ('finalized', 'superseded'):
            self.assertEqual(r.state, state)
            for rec in (r, r.payment_line_ids, r.session_line_ids):
                with self.assertRaises(AccessError):
                    rec.unlink()
                with self.assertRaises(AccessError):
                    rec.write({'company_id': False})
            for action in (r.action_refresh, r.action_discard, r.action_finalize):
                with self.assertRaises(ValidationError):
                    action()
            if state == 'finalized':
                r._revision('Reissue').action_finalize()

    def test_73_74_75_76_77_78_81_chain(self):
        r = self.final()
        with self.assertRaises(ValidationError):
            self.review(r, '  ').action_revision()
        v = self.Report.browse(self.review(r).action_revision()['res_id'])
        self.assertEqual((r.state, v.previous_report_id, self.generate()), ('finalized', r, v))
        with self.assertRaises(ValidationError):
            r._revision('Duplicate')
        v.action_finalize()
        self.assertEqual((r.state, v.state), ('superseded', 'finalized'))
        with self.assertRaises(ValidationError):
            r._revision('Branch')
        third = v._revision('New reason')
        self.assertEqual((third.revision_number, third.root_reference), (3, r.root_reference))
        self.assertEqual(set(third.history_ids.ids), {r.id, v.id, third.id})

    def test_79_rollback_after_supersession(self):
        r = self.final()
        v = r._revision('Correction')
        update = type(r)._update_snapshot

        def fail_final(report, vals, event):
            if report.id == v.id:
                raise ValidationError('Injected replacement failure')
            return update(report, vals, event)

        with patch.object(type(r), '_update_snapshot', fail_final):
            with self.assertRaisesRegex(ValidationError, 'Injected replacement'):
                v.action_finalize()
        self.assertEqual((r.state, v.state), ('finalized', 'draft'))
        self.assertNotIn('Superseded by', r.audit_log)

    def test_79_82_replacement(self):
        r = self.final()
        v = r._revision('Check')
        self.open(100)
        with self.assertRaises(ValidationError):
            v.action_finalize()
        self.assertEqual(r.state, 'finalized')
        v.action_discard()
        self.assertEqual((self.generate(), r.state), (r, 'finalized'))

    def test_83_85_86_88_scope(self):
        r = self.ready()
        users = [self.outsider().env, self.Report.with_user(self.make_user()).env]
        for env in users:
            other = r.with_env(env)
            for action in (other.action_finalize, other.action_orders, other.action_sessions, other.action_print,
                           other.action_history, other.action_discard, other.action_refresh):
                with self.assertRaises(AccessError):
                    action()
        r.action_finalize()
        for env in users:
            with self.assertRaises(AccessError):
                r.with_env(env)._revision('Unauthorized')
        for act in (r.action_orders(), r.action_sessions()):
            self.assertEqual(len(self.env[act['res_model']].search(act['domain'])), 1)

    def pdf_snapshot(self, r, name):
        from pathlib import Path
        from odoo.tools import config
        self.env['ir.config_parameter'].sudo().set_str('report.url', f"http://127.0.0.1:{config['http_port']}")
        with self.allow_pdf_render():
            pdf, kind = self.env['ir.actions.report'].with_context(force_report_rendering=True)._render_qweb_pdf(
                REPORT, r.ids)
        self.assertEqual(kind, 'pdf')
        self.assertTrue(pdf.startswith(b'%PDF'))
        output = Path(__file__).resolve().parents[1] / '.test' / 'reports'
        output.mkdir(exist_ok=True, parents=True)
        (output / (name + '.pdf')).write_bytes(pdf)

    def test_89_90_91_92_93_94_95_snapshot(self):
        sale = self.order()
        self.close(100)
        r = self.generate()
        self.assertIn('DRAFT', self.html(r))
        r.action_finalize()
        before = self.html(r)
        label = r.payment_line_ids.payment_method_name_snapshot
        self.assertIn(label, before)
        self.assertIn('100.00', before)
        self.open(100)
        self.refund(sale)
        self.close(0)
        self.cash_pm1.name = 'New method'
        self.store.name = 'New store'
        after = self.html(r)
        self.assertIn(label, after)
        self.assertNotIn('New method', after)
        self.assertIn('100.00', after)
        self.assertEqual(self.env['pos.order'].search(r.action_orders()['domain']), sale)
        v = r._revision('Late refund')
        v.action_finalize()
        self.pdf_snapshot(r, 'superseded')
        self.assertIn('SUPERSEDED', self.html(r))
        self.assertEqual((r.payment_total, v.payment_total), (100, 0))

    def test_92_93_rendered_history(self):
        # Keep the subsequent return in a separate non-cash session so the
        # rendering harness never intervenes in cash statement computation.
        self.config.payment_method_ids = self.bank_pm1
        sale = self.order(payments=[(self.bank_pm1, 100, False)])
        self.close(0)
        r = self.generate()
        r.action_finalize()
        self.pdf_snapshot(r, 'before')
        self.order(self.line(100, -1, original=sale.lines), is_refund=True,
                   payments=[(self.bank_pm1, -100, False)])
        self.close(0)
        self.bank_pm1.name = 'New method'
        self.store.name = 'New store'
        self.pdf_snapshot(r, 'after')
        self.assertEqual(r.payment_total, 100)
        self.assertNotIn('New method', self.html(r))

    def test_104_empty(self):
        r = self.generate()
        r.action_finalize()
        self.assertIn('No entries', self.html(r))

    def test_105_crossing(self):
        self.open().start_at = self.noon - timedelta(days=1)
        self.order()
        self.close(100)
        r = self.generate()
        self.assertTrue(r.session_line_ids.cross_day_session)
        self.assertIn('crosses a business day', self.html(r))

    def test_90_103_pdf_volume(self):
        self.store.name = 'Harbor North Retail Store — ' + 'Coastal Market ' * 6
        for n in range(3):
            self.open(n * 2000)
            for i in range(20):
                extra = {}
                if 'employee_id' in self.env['pos.order']._fields:
                    employee = self.env['hr.employee'].sudo().create(dict(
                        name=f'Checkout assistant {n * 20 + i:02d}', company_id=self.env.company.id))
                    extra['employee_id'] = employee.id
                self.order(**extra)
            self.close((n + 1) * 2000)
        t = perf_counter()
        r = self.generate()
        t1 = perf_counter()
        r.action_refresh()
        t2 = perf_counter()
        r.action_finalize()
        self.assertEqual((r.source_session_count, r.source_order_count, r.payment_total), (3, 60, 6000))
        t3 = perf_counter()
        self.pdf_snapshot(r, 'volume')
        _logger.info('BENCHMARK 3 sessions 60 orders generate %.3fs refresh %.3fs PDF %.3fs',
                     t1-t, t2-t1, perf_counter()-t3)


@tagged('post_install', '-at_install')
class TestRoutes(HttpCase, WorkflowCommon):
    def test_96_97_routes(self):
        r = self.final()
        for user in (self.make_user(), self.outsider().env.user):
            self.authenticate(user.login, user.login)
            for method in ('action_finalize', 'action_refresh', 'action_discard', 'action_print'):
                payload = self.build_rpc_payload(dict(model=r._name, method=method, args=[r.ids], kwargs={}))
                response = self.url_open('/web/dataset/call_button', json=payload)
                self.assertEqual(response.json()['error']['data']['name'], 'odoo.exceptions.AccessError')
            for kind in ('html', 'pdf'):
                for ids in [str(r.id), f'{r.id},99999999']:
                    response = self.url_open(f'/report/{kind}/{REPORT}/{ids}')
                    self.assertIn(response.status_code, (403, 404))
                    self.assertNotIn(r.name.encode(), response.content)
