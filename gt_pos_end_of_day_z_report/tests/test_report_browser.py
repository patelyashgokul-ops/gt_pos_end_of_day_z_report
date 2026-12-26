from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from odoo.tests import HttpCase, tagged

from .test_report_workflow import WorkflowCommon

OUT = Path(__file__).resolve().parents[1] / '.test' / 'reports'


@tagged('post_install', '-at_install', 'z_browser')
class TestZBrowser(HttpCase, WorkflowCommon):
    def test_manager(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest('Playwright required for live UI verification')
        self.store.unlink()
        self.config.name = 'Harbor East'
        second = self.env['pos.config'].create({'name': 'Harbor West', 'journal_id': self.invoice_journal.id})
        second.payment_method_ids = self.bank_pm1
        manager = self.make_user(True)
        self.open(100)
        sale = self.order(self.line(qty=2), payments=[(self.cash_pm1, 140, False), (self.bank_pm1, 60, False)])
        refund = self.refund(sale)
        refund.date_order = self.noon + timedelta(hours=13)
        self.close(135)
        self.pos_session.stop_at = self.noon + timedelta(hours=14)
        self.config = second
        self.order(self.line(70), user_id=manager.id, payments=[(self.bank_pm1, 70, False)])
        self.close(0)
        self.env['ir.config_parameter'].sudo().set_str('report.url', self.base_url())
        self.authenticate(manager.login, manager.login)
        # Odoo normally substitutes HTML for PDF in test mode.
        report_class = type(self.env['ir.actions.report'])
        original = report_class._pre_render_qweb_pdf

        def force_pdf(reports, *args, **kwargs):
            return original(reports.with_context(force_report_rendering=True), *args, **kwargs)

        self.startPatcher(patch.object(report_class, '_pre_render_qweb_pdf', force_pdf))
        OUT.mkdir(exist_ok=True, parents=True)
        with self.allow_requests(), sync_playwright() as pw:
            browser = pw.chromium.launch(channel='msedge', headless=True)
            page = browser.new_page(viewport={'width': 1536, 'height': 1024})
            page.set_default_timeout(8000)
            page.context.add_cookies([dict(name=k, value=v, url=self.base_url())
                                      for k, v in self.opener.cookies.items()])
            page.on('pageerror', lambda err: self._logger.warning('Browser: %s', err))
            try:
                page.goto(self.base_url() + '/odoo', timeout=60000)
                self.walk(page)
            except Exception:
                page.screenshot(path=str(OUT / 'failure.png'))
                self._logger.info('Last page: %s', page.locator('body').inner_text()[-1500:])
                raise
            finally:
                browser.close()
        self.env.invalidate_all()
        reports = self.Report.search([('store_id.name', '=', 'Harbor Market')])
        self.assertEqual(reports.mapped('state'), ['finalized', 'superseded'])
        self.assertEqual(reports[0].net_sales_included, 170)

    def walk(self, p):
        def click(text):
            p.get_by_text(text, exact=True).filter(visible=True).first.click()

        def fill(name, value):
            field = p.locator(f'.o_field_widget[name="{name}"] input:visible').last
            field.fill(value)
            field.press('Tab')

        def shot(name):
            p.wait_for_timeout(400)
            p.screenshot(path=str(OUT / (name + '.png')))

        p.locator('.o_navbar_apps_menu button, .o_navbar_apps_menu .dropdown-toggle').first.click(timeout=40000)
        click('Point of Sale')
        click('Configuration')
        click('Z Report Stores')
        click('New')
        fill('name', 'Harbor Market')
        fill('timezone', 'UTC')
        fill('cutoff_hours', '05:00')
        for name in ('Harbor East', 'Harbor West'):
            p.locator('.o_field_widget[name="pos_config_ids"] input').fill(name)
            click(name)
        p.locator('.o_form_button_save').click()
        p.locator('.o_form_button_save').wait_for(state='hidden')
        shot('store')
        click('Reporting')
        click('End-of-Day Z Reports')
        click('Generate Z Report')
        p.locator('.o_field_widget[name="store_id"] input').fill('Harbor Market')
        click('Harbor Market')
        p.wait_for_timeout(500)
        date = p.locator('.modal .o_field_widget[name="business_date"]')
        date.click()
        if date.locator('input:visible').count():
            fill('business_date', self.day.strftime('%m/%d/%Y'))
        else:
            p.locator('.o_datetime_picker').get_by_text(str(self.day.day), exact=True).first.click()
        p.get_by_text(str(self.day), exact=False).first.wait_for()
        shot('wizard')
        click('Generate or Open')
        click('Refresh Report')
        for tab in ('Sessions', 'Payment Methods', 'Cashiers', 'Taxes', 'Report History', 'Cash Reconciliation'):
            p.locator('.o_notebook').get_by_text(tab, exact=True).first.click()
            shot(tab.replace(' ', '-'))
        click('Finalize Z Report')
        p.locator('.modal button.btn-primary:visible').last.click()
        p.get_by_text('Acknowledge the cash differences first.', exact=False).first.wait_for()
        shot('validation')
        p.locator('.modal button.btn-primary:visible').last.click()
        click('Acknowledge Cash Differences')
        p.locator('.modal textarea').fill('Reviewed the five unit shortage')
        p.locator('.modal button.btn-primary:visible').last.click()
        for turn in (1, 2):
            click('Finalize Z Report')
            p.locator('.modal button.btn-primary:visible').last.click()
            p.get_by_text('Create Revision', exact=True).first.wait_for()
            shot('final' + str(turn))
            if turn == 1:
                with p.expect_download(timeout=30000) as download:
                    click('Print Z Report')
                output = OUT / 'browser-print.pdf'
                download.value.save_as(output)
                self._logger.info('Downloaded %s (%s bytes)', download.value.suggested_filename, output.stat().st_size)
                self.assertTrue(output.read_bytes().startswith(b'%PDF'))
                click('Create Revision')
                p.locator('.modal textarea').fill('Reissue after second management review')
                p.locator('.modal button.btn-primary:visible').last.click()
                click('Acknowledge Cash Differences')
                p.locator('.modal textarea').fill('Reconfirmed')
                p.locator('.modal button.btn-primary:visible').last.click()
        click('Revisions')
        p.locator('tr.o_data_row').filter(has_text='Superseded').click()
        p.locator('.o_form_view').wait_for()
        shot('superseded')
        p.set_viewport_size({'width': 820, 'height': 1050})
        shot('tablet')
        self.assertFalse(p.locator('.o_form_view input:enabled:not([readonly]):visible').count())
