import hashlib
import json
from collections import Counter

from odoo import api, fields, models, _
from odoo.exceptions import AccessError, ValidationError

from .financial import aggregate_orders, session_rows


class PosZReport(models.Model):
    _name = 'gt.pos.z.report'
    _description = 'POS End-of-Day Z Report'
    _order = 'business_date desc, revision_number desc'
    _check_company_auto = True

    name = fields.Char(required=True)
    company_id = fields.Many2one('res.company', required=True, index=True)
    currency_id = fields.Many2one('res.currency', required=True, ondelete='restrict')
    store_id = fields.Many2one('gt.pos.z.store', required=True, check_company=True, ondelete='restrict')
    business_date = fields.Date(required=True)
    timezone_snapshot = fields.Char(required=True)
    cutoff_snapshot = fields.Integer(required=True)
    period_start_utc = fields.Datetime(required=True)
    period_end_utc = fields.Datetime(required=True)
    source_pos_config_ids = fields.Many2many('pos.config', check_company=True, ondelete='restrict',
                                             context={'active_test': False})
    state = fields.Selection([('draft', 'Draft'), ('finalized', 'Finalized'),
                              ('superseded', 'Superseded')], required=True, default='draft')
    revision_number = fields.Integer(required=True, default=1)
    previous_report_id = fields.Many2one('gt.pos.z.report', check_company=True, ondelete='restrict')
    revision_reason = fields.Text()
    generated_at = fields.Datetime(required=True)
    generated_by = fields.Many2one('res.users', required=True, ondelete='restrict')
    finalized_at = fields.Datetime()
    finalized_by = fields.Many2one('res.users', ondelete='restrict')
    source_fingerprint = fields.Char(required=True)
    source_order_count = fields.Integer()
    source_session_count = fields.Integer()
    sales_amount_excluded = fields.Monetary()
    sales_amount_included = fields.Monetary()
    refund_amount_excluded = fields.Monetary()
    refund_amount_included = fields.Monetary()
    net_sales_excluded = fields.Monetary()
    net_sales_included = fields.Monetary()
    tax_amount = fields.Monetary()
    discount_amount = fields.Monetary()
    payment_total = fields.Monetary(help='Signed tenders by order date, including customer accounts. Not bank settlement.')
    rounding_adjustment = fields.Monetary()
    payment_reconciliation_difference = fields.Monetary()
    line_difference_included = fields.Monetary()
    line_difference_excluded = fields.Monetary()
    unlinked_negative_count = fields.Integer()
    has_open_sessions = fields.Boolean()
    has_cross_day_sessions = fields.Boolean()
    has_reconciliation_warnings = fields.Boolean()
    is_incomplete = fields.Boolean()
    payment_line_ids = fields.One2many('gt.pos.z.payment.line', 'report_id')
    cashier_line_ids = fields.One2many('gt.pos.z.cashier.line', 'report_id')
    tax_line_ids = fields.One2many('gt.pos.z.tax.line', 'report_id')
    session_line_ids = fields.One2many('gt.pos.z.session.line', 'report_id')

    _identity = models.Constraint('UNIQUE (store_id, business_date, revision_number)',
                                  'This revision already exists.')
    _current = models.UniqueIndex("(store_id, business_date) WHERE state != 'superseded'")
    _revision = models.Constraint('CHECK (revision_number > 0)', 'Invalid revision.')

    @api.model_create_multi
    def create(self, vals_list):
        raise AccessError(_('Use the Z report generation service.'))

    def write(self, vals):
        raise AccessError(_('Direct changes to Z reports are prohibited.'))

    def unlink(self):
        raise AccessError(_('Z reports cannot be deleted.'))

    @api.model
    def _scope(self, store_id, business_date):
        if not self.env.user.has_group('point_of_sale.group_pos_manager'):
            raise AccessError(_('Only POS managers may generate reports.'))
        if type(store_id) is not int:
            raise ValidationError(_('Select a store.'))
        store = self.env['gt.pos.z.store'].browse(store_id)
        store.check_access('read')
        if not store.exists() or store.company_id not in self.env.companies:
            raise AccessError(_('Store outside the selected companies.'))
        store = store.with_context({}, allowed_company_ids=[store.company_id.id], lang='en_US', active_test=False)
        store.check_access('write')
        store.lock_for_update()
        store._validate_scope()
        if not store.active or not business_date:
            raise ValidationError(_('Select an active store and a business date.'))
        return store, fields.Date.to_date(business_date)

    @api.model
    def generate(self, store_id, business_date):
        """Return the current snapshot ID. Repeated calls never overwrite history."""
        store, day = self._scope(store_id, business_date)
        reports = store.env[self._name]
        current = reports.search([('store_id', '=', store.id), ('business_date', '=', day),
                                  ('state', '!=', 'superseded')], limit=1)
        if current:
            return current.id
        vals, groups = reports._collect(store, day)
        vals.update(generated_at=fields.Datetime.now(), generated_by=self.env.uid,
                    source_pos_config_ids=[fields.Command.set(store.pos_config_ids.ids)])
        # Only derived values enter the read-only snapshot tables. No caller defaults.
        with self.env.cr.savepoint():
            store._freeze()
            report = super(PosZReport, reports.sudo()).create(vals)
            for kind, rows in groups.items():
                report.env[f'gt.pos.z.{kind}.line']._insert_snapshot(report, rows)
        return report.id

    @api.model
    def _collect(self, store, day):
        start, end = store._period(day)
        configs = sorted(store.pos_config_ids.ids)
        domain = [('company_id', '=', store.company_id.id), ('config_id', 'in', configs)]
        orders = store.env['pos.order'].search(domain + [
            ('state', 'in', ['paid', 'done']), ('date_order', '>=', start),
            ('date_order', '<', end)], order='id')
        sessions = store.env['pos.session'].search(domain + [
            '|', ('id', 'in', orders.session_id.ids), '&',
            '|', ('start_at', '<', end), '&', ('start_at', '=', False), ('create_date', '<', end),
            '|', ('stop_at', '>=', start), ('stop_at', '=', False)], order='id')
        if orders.session_id - sessions or any(o.currency_id != store.currency_id for o in orders):
            raise ValidationError(_('Inconsistent order session or currency.'))
        totals = Counter()
        evidence = []
        groups, periods, warnings = aggregate_orders(orders, store.currency_id, totals, evidence)
        groups['session'] = rows = session_rows(sessions, periods, start, end, evidence)
        opened = any(row['session_state_snapshot'] != 'closed' for row in rows)
        missing = any(row['cash_status'] == 'missing' for row in rows)
        cross = any(row['cross_day_session'] for row in rows)
        vals = dict(name=f'{store.name} / {day}', store_id=store.id, business_date=day,
                    company_id=store.company_id.id, currency_id=store.currency_id.id,
                    timezone_snapshot=store.timezone, cutoff_snapshot=store.business_day_cutoff,
                    period_start_utc=start, period_end_utc=end, source_order_count=len(orders),
                    source_session_count=len(sessions), has_open_sessions=opened,
                    has_cross_day_sessions=cross, is_incomplete=opened or missing,
                    has_reconciliation_warnings=bool(warnings or opened or missing or cross
                                                     or any(r.get('cash_difference') for r in rows)))
        vals.update({key: store.currency_id.round(value) for key, value in totals.items()})
        payload = json.dumps([vals, configs, store.currency_id.rounding, groups, evidence],
                             sort_keys=True, default=str, separators=(',', ':'), allow_nan=False)
        vals['source_fingerprint'] = hashlib.sha256(payload.encode()).hexdigest()
        return vals, groups
