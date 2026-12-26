import hashlib
import json

from psycopg2.errors import UniqueViolation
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

    root_reference = fields.Char(index=True)
    store_label = fields.Char('Reporting store')
    local_start = fields.Char()
    local_end = fields.Char()
    cutoff_label = fields.Char('Cutoff')
    order_ids_snapshot = fields.Json()
    blockers = fields.Text()
    notices = fields.Text()
    active_day = fields.Boolean(compute='_compute_live_day')
    cash_difference = fields.Monetary()
    has_shortage = fields.Boolean()
    has_excess = fields.Boolean()
    cash_summary = fields.Char('Cash variance', compute='_cash_summary')
    acknowledged_by = fields.Many2one('res.users', ondelete='restrict')
    acknowledged_at = fields.Datetime()
    review_note = fields.Text()
    audit_log = fields.Text()
    replacement_ids = fields.One2many('gt.pos.z.report', 'previous_report_id')
    history_ids = fields.Many2many('gt.pos.z.report', compute='_history')
    filename = fields.Char(compute='_filename')

    def _filename(self):
        for r in self:
            slug = ''.join(c if c.isalnum() else '-' for c in (r.store_label or 'Store'))
            r.filename = f'Z-Report-{slug[:65]}-{r.business_date}-R{r.revision_number:02}'

    def _compute_live_day(self):
        for r in self:
            r.active_day = r.period_end_utc > fields.Datetime.now()

    def _cash_summary(self):
        for r in self:
            lines = r.session_line_ids.filtered('cash_count_available')
            r.cash_summary = r.currency_id.format(r.cash_difference) if lines else _('N/A')

    def _history(self):
        for r in self:
            r.history_ids = self.search(r._family())

    def _family(self):
        return [('store_id', '=', self.store_id.id), ('business_date', '=', self.business_date)]

    _reference = models.Constraint('UNIQUE(company_id, root_reference, revision_number)', 'Duplicate reference.')
    _identity = models.Constraint('UNIQUE (store_id, business_date, revision_number)',
                                  'This revision already exists.')
    _current = models.UniqueIndex("(store_id, business_date) WHERE state = 'finalized'")
    _pending = models.UniqueIndex("(store_id, business_date) WHERE state = 'draft'")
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
        try:
            day = fields.Date.to_date(business_date)
        except (ValueError, TypeError):
            raise ValidationError(_('Enter a valid business date.')) from None
        if day > store._business_date(fields.Datetime.now()):
            raise ValidationError(_('Future business days cannot be generated.'))
        return store, day

    @api.model
    def generate(self, store_id, business_date):
        """Return the current snapshot ID. Repeated calls never overwrite history."""
        store, day = self._scope(store_id, business_date)
        reports = store.env[self._name]
        current = reports.search([('store_id', '=', store.id), ('business_date', '=', day),
                                  ('state', '!=', 'superseded')], limit=1)
        if current:
            return current.id
        return reports._new_snapshot(store, day).id

    def _audit(self, event):
        return ((self.audit_log or '') if self else '') + f'{fields.Datetime.now()} UTC · {self.env.user.name} (#{self.env.uid}) · {event}\n'

    def _new_snapshot(self, store, day, previous=None, reason=None):
        vals, groups = self._collect(store, day)
        number = previous.revision_number + 1 if previous else 1
        root = previous.root_reference if previous else 'ZR/%s/%s/%s' % (
            day.year, store.company_id.id, self.env.ref('gt_pos_end_of_day_z_report.z_sequence').sudo().next_by_id())
        vals.update(name=root if not previous else _('%s — Revision %02d', root, number),
                    root_reference=root, revision_number=number, previous_report_id=previous and previous.id,
                    revision_reason=reason, audit_log=self._audit(_('Revision requested') if previous else _('Generated')),
                    source_pos_config_ids=[fields.Command.set(store.pos_config_ids.ids)])
        try:
            with self.env.cr.savepoint():
                store._freeze()
                report = super(PosZReport, self.sudo()).create(vals)
                report._lines(groups)
                if previous:
                    previous._update_snapshot({}, _('Revision requested: %s', report.name))
        except UniqueViolation:
            raise ValidationError(_('A competing report was generated. Reload the report list.')) from None
        return report

    def _lines(self, groups):
        for kind, rows in groups.items():
            lines = self[f'{kind}_line_ids']
            if lines:
                lines._clear_draft(self)
            self.env[f'gt.pos.z.{kind}.line']._insert_snapshot(self, rows)

    def _update_snapshot(self, vals, event):
        super(PosZReport, self.sudo()).write(dict(vals, audit_log=self._audit(event)))

    def _authorize(self):
        if not self or not self.env.user.has_group('point_of_sale.group_pos_manager'):
            raise AccessError(_('POS manager access required.'))
        self.check_access('read')
        if self.exists() != self or self.company_id - self.env.companies or any(
                r.store_id.company_id != r.company_id for r in self):
            raise AccessError(_('Report outside your authorized scope.'))

    def _locked(self, state='draft', discard=False):
        self.ensure_one()
        self._authorize()
        r = self.with_context({}, allowed_company_ids=self.company_id.ids, lang='en_US', active_test=False)
        store = r.store_id
        store.check_access('write')
        store.lock_for_update()
        r.lock_for_update()
        if r.state != state:
            raise ValidationError(_('Report status changed. Reopen the report.'))
        if not discard:
            store._validate_scope()
            if not store.active or (store.timezone, store.business_day_cutoff, store.currency_id,
                                    set(store.pos_config_ids.ids), store._period(r.business_date)) != (
                    r.timezone_snapshot, r.cutoff_snapshot, r.currency_id, set(r.source_pos_config_ids.ids),
                    (r.period_start_utc, r.period_end_utc)):
                raise ValidationError(_('Restore the original active store and reporting policy.'))
        return r

    def action_refresh(self):
        r = self._locked()
        vals, groups = r._collect(r.store_id, r.business_date)
        if r.acknowledged_by and vals['source_fingerprint'] != r.source_fingerprint:
            vals.update(acknowledged_by=False, acknowledged_at=False, review_note=False)
        with self.env.cr.savepoint():
            r._update_snapshot(vals, _('Refreshed'))
            r.sudo()._lines(groups)
        return True

    def action_finalize(self):
        r = self._locked()
        if fields.Datetime.now() < r.period_end_utc:
            raise ValidationError(_('Wait until the business day ends.'))
        vals, _groups = r._collect(r.store_id, r.business_date)
        if vals['source_fingerprint'] != r.source_fingerprint:
            raise ValidationError(_('Sources changed. Refresh the report and review it again.'))
        if vals['blockers']:
            raise ValidationError(vals['blockers'])
        if (r.has_shortage or r.has_excess) and not r.acknowledged_by:
            raise ValidationError(_('Acknowledge the cash differences first.'))
        old = r.previous_report_id
        if r.search(r._family() + [('state', '=', 'finalized')]) != old:
            raise ValidationError(_('The current report has changed.'))
        with self.env.cr.savepoint():
            if old:
                old.lock_for_update()
                if not (r.revision_reason or '').strip():
                    raise ValidationError(_('Explain the revision, including any identical reissue.'))
                old._update_snapshot({'state': 'superseded'}, _('Superseded by %s', r.name))
                old.flush_recordset(['state'])
            r._update_snapshot(dict(state='finalized', finalized_by=self.env.uid,
                                    finalized_at=fields.Datetime.now()),
                               _('Revision finalized') if old else _('Finalized'))
        return True

    def _confirm(self, note):
        r = self._locked()
        if not (r.has_shortage or r.has_excess) or not (note or '').strip():
            raise ValidationError(_('Review a verified variance and provide a note.'))
        r._update_snapshot(dict(review_note=note.strip(), acknowledged_by=self.env.uid,
                                acknowledged_at=fields.Datetime.now()), _('Cash differences acknowledged'))

    def _revision(self, reason):
        r = self._locked('finalized')
        if not (reason or '').strip() or r.replacement_ids:
            raise ValidationError(_('Provide a reason and resolve any pending revision first.'))
        return r.env[r._name]._new_snapshot(r.store_id, r.business_date, r, reason.strip())

    def action_discard(self):
        r = self._locked(discard=True)
        with self.env.cr.savepoint():
            if r.previous_report_id:
                r.previous_report_id._update_snapshot({}, _('Discarded pending draft %s', r.name))
            super(PosZReport, r.sudo()).unlink()
        return self.env['ir.actions.actions']._for_xml_id('gt_pos_end_of_day_z_report.z_reports')

    def action_print(self):
        self._authorize()
        return self.env.ref('gt_pos_end_of_day_z_report.z_print').report_action(self)

    def _open(self):
        return dict(type='ir.actions.act_window', res_model=self._name, res_id=self.id,
                    views=[(False, 'form')], target='current')

    def _list(self, title, model, domain):
        return dict(type='ir.actions.act_window', name=title, res_model=model,
                    views=[(False, 'list'), (False, 'form')], domain=domain, context={'create': False})

    def action_history(self):
        self._authorize()
        return self._list(_('Report revisions'), self._name, self._family())

    def action_orders(self):
        self._authorize()
        return self._list(_('Live POS orders'), 'pos.order', [('id', 'in', self.order_ids_snapshot or [])])

    def action_sessions(self):
        self._authorize()
        return self._list(_('Live POS sessions'), 'pos.session', [('id', 'in', self.session_line_ids.session_id.ids)])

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
        totals = Counter(dict.fromkeys((
            'sales_amount_included', 'sales_amount_excluded', 'refund_amount_included',
            'refund_amount_excluded', 'net_sales_included', 'net_sales_excluded', 'tax_amount',
            'discount_amount', 'payment_total', 'rounding_adjustment', 'payment_reconciliation_difference',
            'line_difference_included', 'line_difference_excluded', 'unlinked_negative_count'), 0))
        evidence = []
        groups, periods, warnings = aggregate_orders(orders, store.currency_id, totals, evidence)
        groups['session'] = rows = session_rows(sessions, periods, start, end, evidence)
        opened = any(row['session_state_snapshot'] != 'closed' for row in rows)
        missing = any(row['cash_status'] == 'missing' for row in rows)
        cross = any(row['cross_day_session'] for row in rows)
        for row in rows:
            for key, source in [('start_local', 'session_start'), ('end_local', 'session_stop')]:
                row[key] = store._local(row[source]).strftime('%Y-%m-%d %H:%M %z') if row[source] else False
        differences = [row['cash_difference'] for row in rows if row['cash_count_available']]
        statuses = {row['cash_status'] for row in rows}
        blocks = [
            (opened, _('Close all relevant sessions.')),
            (missing, _('Required cash evidence is missing or inconsistent.')),
            ('payment' in warnings, _('Payments do not match rounded amounts or recorded paid totals.')),
            ('lines' in warnings, _('Order lines do not reconcile to order totals.')),
            ('tax' in warnings, _('Historical taxes cannot be reconstructed.')),
            ('missing' in warnings or any(not row['session_stop'] and row['session_state_snapshot'] == 'closed'
                                          for row in rows), _('Required transaction or closing data is missing.'))]
        info = [
            (cross, _('Session crosses a business day. Sales follow order time.')),
            ('other' in statuses, _('Whole-session cash belongs to another closing day.')),
            ('na' in statuses, _('Physical counting is not applicable for some sessions.')),
            ('unknown' in warnings, _('Cashier identity unavailable.')),
            ('negative' in warnings, _('Refunds include unlinked negative lines.')),
            ('rounding' in warnings, _('Native payment rounding applied.')),
            ('residual' in warnings, _('Tax rounding residual shown separately.')),
            (any(differences), _('Review shortages (−) and excesses (+) by session.'))]
        vals = dict(store_label=store.name, order_ids_snapshot=orders.ids,
                    local_start=store._local(start).strftime('%Y-%m-%d %H:%M %z'),
                    local_end=store._local(end).strftime('%Y-%m-%d %H:%M %z'),
                    cutoff_label='%02d:%02d' % divmod(store.business_day_cutoff, 60),
                    cash_difference=store.currency_id.round(sum(differences)),
                    has_shortage=any(d < 0 for d in differences), has_excess=any(d > 0 for d in differences),
                    blockers='\n'.join(msg for flag, msg in blocks if flag),
                    notices='\n'.join(msg for flag, msg in info if flag), store_id=store.id, business_date=day,
                    company_id=store.company_id.id, currency_id=store.currency_id.id,
                    timezone_snapshot=store.timezone, cutoff_snapshot=store.business_day_cutoff,
                    period_start_utc=start, period_end_utc=end, source_order_count=len(orders),
                    source_session_count=len(sessions), has_open_sessions=opened,
                    has_cross_day_sessions=cross, is_incomplete=any(flag for flag, msg in blocks),
                    has_reconciliation_warnings=bool(warnings or opened or missing or cross
                                                     or any(r.get('cash_difference') for r in rows)))
        vals.update({key: store.currency_id.round(value) for key, value in totals.items()})
        vals['has_reconciliation_warnings'] = bool(vals['blockers'] or vals['notices'])
        payload = json.dumps([vals, configs, store.currency_id.rounding, groups, evidence],
                             sort_keys=True, default=str, separators=(',', ':'), allow_nan=False)
        vals['source_fingerprint'] = hashlib.sha256(payload.encode()).hexdigest()
        vals.update(generated_at=fields.Datetime.now(), generated_by=self.env.uid)
        return vals, groups
