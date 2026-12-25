from contextlib import closing

import psycopg2

from odoo import Command, sql_db
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import tagged

from .common import ZCommon


@tagged('post_install', '-at_install')
class TestSecurity(ZCommon):
    def test_01_valid(self):
        self.assertEqual(self.store.pos_config_ids, self.config)
        manager = self.make_user(True)
        report = self.Report.with_user(manager)
        self.order(self.line(tax=self.taxes['tax7']))
        self.assertEqual(report.browse(report.generate(self.store.id, self.day)).payment_total, 107)
        with self.assertRaises(ValidationError):
            self.Store.create({'name': 'Empty'})

    def test_02_zone(self):
        with self.assertRaises(ValidationError):
            self.store.timezone = 'Mars/Olympus'

    def test_03_cutoff(self):
        for value in (-1, 1440):
            with self.assertRaises(ValidationError):
                self.store.business_day_cutoff = value

    def test_04_company(self):
        company = self.env.ref('base.main_company')
        self.assertNotEqual(company, self.store.company_id)
        with self.assertRaises(UserError):
            self.store.sudo().with_company(company).company_id = company

    def test_05_duplicate(self):
        with self.assertRaises(ValidationError):
            self.Store.create(dict(name='Duplicate', pos_config_ids=[Command.link(self.config.id)]))

    def test_35_identity(self):
        first = self.generate()
        self.assertEqual(self.generate(), first)
        self.assertEqual(self.Report.search_count([('store_id', '=', self.store.id)]), 1)
        self.env.cr.execute("""
            SELECT indexdef FROM pg_indexes WHERE tablename='gt_pos_z_report'
              AND indexdef LIKE 'CREATE UNIQUE INDEX%'
        """)
        definitions = [row[0] for row in self.env.cr.fetchall()]
        self.assertTrue(any('(store_id, business_date, revision_number)' in d for d in definitions))
        self.assertTrue(any('(store_id, business_date) WHERE' in d for d in definitions))

    def test_36_concurrent(self):
        report = self.generate()
        self.env.flush_all()
        # A second, rollback-only backend must wait on each uncommitted unique
        # index entry, even for different store IDs or revision numbers.
        _, params = sql_db.connection_info_for(self.env.cr.dbname)
        with closing(psycopg2.connect(**params)) as conn, conn.cursor() as cr:
            for query, args in [
                ('INSERT INTO gt_z_store_config_rel VALUES (%s,%s)', (-1, self.config.id)),
                ("""INSERT INTO gt_pos_z_report
                    (name,company_id,currency_id,store_id,business_date,timezone_snapshot,cutoff_snapshot,
                     period_start_utc,period_end_utc,state,revision_number,generated_at,generated_by,source_fingerprint)
                    VALUES ('race',%s,%s,%s,%s,'UTC',0,now(),now(),'draft',2,now(),%s,'race')""",
                 (report.company_id.id, report.currency_id.id, self.store.id, self.day, self.env.uid)),
            ]:
                cr.execute("SET LOCAL lock_timeout = '250ms'")
                with self.assertRaises(psycopg2.errors.LockNotAvailable) as caught:
                    cr.execute(query, args)
                self.assertIn('index', str(caught.exception))
                conn.rollback()

    def outsider(self):
        company = self.env.ref('base.main_company')
        manager = self.make_user(True, company)
        return self.Report.with_user(manager).with_context(allowed_company_ids=company.ids)

    def assert_hidden(self, records):
        domain = [('id', 'in', records.ids)]
        self.assertTrue(records.ids)
        self.assertFalse(records.search(domain))
        self.assertFalse(records.search_read(domain, ['id']))
        self.assertFalse(records.read_group(domain, ['company_id'], ['__count']))
        with self.assertRaises(AccessError):
            records.read(['company_id'])

    def test_37_report_scope(self):
        r = self.generate()
        other = self.outsider()
        self.assert_hidden(r.with_env(other.env))
        self.assert_hidden(self.store.with_env(other.env))
        with self.assertRaises(AccessError):
            other.generate(self.store.id, self.day)
        with self.assertRaises(AccessError):
            other.with_context(allowed_company_ids=self.store.company_id.ids).generate(self.store.id, self.day)

    def test_38_child_scope(self):
        self.order(self.line(tax=self.taxes['tax7']))
        r = self.generate()
        env = self.outsider().env
        for lines in (r.payment_line_ids, r.tax_line_ids, r.cashier_line_ids, r.session_line_ids):
            self.assert_hidden(lines.with_env(env))

    def test_39_cashier(self):
        user = self.make_user()
        with self.assertRaises(AccessError):
            self.Report.with_user(user).generate(self.store.id, self.day)
        for name in ('store', 'report', 'payment.line', 'cashier.line', 'tax.line', 'session.line'):
            with self.assertRaises(AccessError):
                self.env['gt.pos.z.' + name].with_user(user).search([])

    def test_40_direct(self):
        with self.assertRaises(AccessError):
            self.Report.create(dict(state='finalized'))
        r = self.Report.with_context(default_state='finalized').generate(self.store.id, self.day)
        self.assertEqual(self.Report.browse(r).state, 'draft')
        with self.assertRaises(AccessError):
            self.Report.browse(r).state = 'finalized'

    def test_41_snapshot(self):
        self.order(self.line(tax=self.taxes['tax7']))
        r = self.generate()
        # Phase 1 has no finalization endpoint. Seed the protected state in this transaction only.
        self.env.cr.execute("UPDATE gt_pos_z_report SET state='finalized' WHERE id=%s", [r.id])
        r.invalidate_recordset(['state'])
        self.assertEqual(r.state, 'finalized')
        with self.assertRaises(AccessError):
            r.write(dict(payment_total=1))
        with self.assertRaises(AccessError):
            r.unlink()
        for lines in (r.payment_line_ids, r.tax_line_ids, r.cashier_line_ids, r.session_line_ids):
            with self.assertRaises(AccessError):
                lines.create({'report_id': r.id})
            with self.assertRaises(AccessError):
                lines.write({'report_id': False})
            with self.assertRaises(AccessError):
                lines.unlink()

    def test_44_currency(self):
        with self.assertRaises(ValidationError):
            self.store.pos_config_ids = self.config | self.other_currency_config

    def test_45_history(self):
        self.generate()
        for vals in (dict(timezone='Asia/Kolkata'), dict(business_day_cutoff=300),
                     dict(currency_id=self.other_currency_config.currency_id.id),
                     dict(pos_config_ids=[Command.clear()])):
            with self.assertRaises(ValidationError):
                self.store.write(vals)
        self.store.active = False
        with self.assertRaises(ValidationError):
            self.Store.create(dict(name='Replacement', pos_config_ids=[Command.link(self.config.id)]))
