from datetime import datetime, timedelta

import pytz

from odoo import api, fields, models, _
from odoo.exceptions import AccessError, ValidationError


class PosZStore(models.Model):
    _name = 'gt.pos.z.store'
    _description = 'POS Reporting Store'
    _check_company_auto = True

    name = fields.Char(required=True)
    active = fields.Boolean(default=True)
    frozen = fields.Boolean(readonly=True, copy=False)
    company_id = fields.Many2one('res.company', required=True, default=lambda s: s.env.company)
    currency_id = fields.Many2one('res.currency', required=True, default=lambda s: s.env.company.currency_id)
    pos_config_ids = fields.Many2many(
        'pos.config', 'gt_z_store_config_rel', 'store_id', 'config_id',
        string='POS Configurations', check_company=True, ondelete='restrict',
        context={'active_test': False})
    timezone = fields.Char(required=True, default='UTC')
    business_day_cutoff = fields.Integer('Cutoff (minutes after midnight)', required=True, default=0)
    cutoff_hours = fields.Float('Daily cutoff', compute='_hours', inverse='_set_hours')
    audit_log = fields.Text(readonly=True, copy=False)

    @api.depends('business_day_cutoff')
    def _hours(self):
        for store in self:
            store.cutoff_hours = store.business_day_cutoff / 60

    def _set_hours(self):
        for store in self:
            minutes = round(store.cutoff_hours * 60)
            if minutes != store.business_day_cutoff:
                store.business_day_cutoff = minutes

    @api.onchange('company_id')
    def _reset_company(self):
        self.currency_id = self.company_id.currency_id
        self.pos_config_ids = False

    def _event(self, changes):
        for store in self:
            entry = f'{fields.Datetime.now()} UTC · {self.env.user.name} (#{self.env.uid}) · {changes}'
            super(PosZStore, store).write({'audit_log': (store.audit_log or '') + entry + '\n'})

    _minutes = models.Constraint('CHECK (business_day_cutoff BETWEEN 0 AND 1439)',
                                 'Cutoff must be between 0 and 1439 minutes.')

    def init(self):
        # Reserve archived memberships too. The relation table has no active column.
        self.env.cr.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS gt_z_exclusive_config
            ON gt_z_store_config_rel (config_id)
        """)

    @api.constrains('company_id', 'currency_id', 'pos_config_ids', 'timezone', 'business_day_cutoff')
    def _validate_scope(self):
        for store in self:
            if store.company_id not in self.env.companies:
                raise AccessError(_('Select an authorized company.'))
            if store.timezone not in pytz.all_timezones_set:
                raise ValidationError(_('Choose a valid IANA timezone.'))
            if not 0 <= store.business_day_cutoff < 1440:
                raise ValidationError(_('Cutoff must be between 0 and 1439 minutes.'))
            configs = store.pos_config_ids
            configs.check_access('read')
            # Record rules may hide one register from an otherwise visible store.
            # Count only links of the authorized store, never read hidden records.
            self.env.cr.execute('SELECT count(*) FROM gt_z_store_config_rel WHERE store_id=%s', [store.id])
            persisted = self.env.cr.fetchone()[0]
            if persisted < len(configs):
                raise ValidationError(_('A register is already reserved by another store.'))
            if persisted > len(configs):
                raise AccessError(_('All store registers must be accessible.'))
            if not configs or any(c.company_id != store.company_id for c in configs):
                raise ValidationError(_('Select registers from the store company.'))
            if any(c.currency_id != store.currency_id for c in configs):
                raise ValidationError(_('All registers must use the reporting currency.'))

    def _freeze(self):
        if not self.frozen:
            super().write({'frozen': True})

    @api.model
    def _validate_input(self, vals):
        minutes = vals.get('business_day_cutoff', 0)
        if type(minutes) is not int or not 0 <= minutes < 1440:
            raise ValidationError(_('Cutoff must be a whole number from 0 to 1439.'))
        for command in vals.get('pos_config_ids') or []:
            if command[0] not in (fields.Command.SET, fields.Command.LINK,
                                  fields.Command.UNLINK, fields.Command.CLEAR):
                raise ValidationError(_('Link existing registers only.'))

    def _check_members(self, commands):
        # ORM relation inserts use ON CONFLICT DO NOTHING. Check the actual
        # persisted links so a conflicting subset cannot silently disappear.
        expected = set()
        for cmd in commands or []:
            if cmd[0] == fields.Command.SET:
                expected = set(cmd[2])
            elif cmd[0] == fields.Command.LINK:
                expected.add(cmd[1])
            elif cmd[0] == fields.Command.UNLINK:
                expected.discard(cmd[1])
            elif cmd[0] == fields.Command.CLEAR:
                expected.clear()
        self.invalidate_recordset(['pos_config_ids'])
        if not self.pos_config_ids or not expected.issubset(self.pos_config_ids.ids):
            raise ValidationError(_('A register is already reserved by another store.'))

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            self._validate_input(vals)
        with self.env.cr.savepoint():
            stores = super().create([dict(vals, frozen=False, audit_log=False) for vals in vals_list])
            for store, vals in zip(stores, vals_list):
                store._check_members(vals.get('pos_config_ids', []))
            stores._validate_scope()
            stores._event(_('Store created'))
            return stores

    def write(self, vals):
        self.check_access('write')
        self._validate_input(vals)
        if {'audit_log', 'frozen'} & vals.keys():
            raise AccessError(_('Store history locks are managed by the report service.'))
        if vals.keys() & {'company_id', 'currency_id', 'pos_config_ids', 'timezone', 'business_day_cutoff'}:
            self.lock_for_update()
            if any(self.mapped('frozen')):
                raise ValidationError(_('Store settings are locked after the first report.'))
        with self.env.cr.savepoint():
            self.lock_for_update()
            result = super().write(vals)
            if 'pos_config_ids' in vals:
                for store in self:
                    store._check_members(vals['pos_config_ids'])
            if vals:
                self._event(_('Updated fields: %s', ', '.join(sorted(vals))))
            return result

    def _local(self, utc):
        self.ensure_one()
        return pytz.UTC.localize(fields.Datetime.to_datetime(utc)).astimezone(pytz.timezone(self.timezone))

    def _boundary(self, day):
        self.ensure_one()
        zone = pytz.timezone(self.timezone)
        wall = datetime.combine(day, datetime.min.time()) + timedelta(minutes=self.business_day_cutoff)
        # Repeated time: earlier instant. Gap: advance to the first valid minute.
        while True:
            try:
                local = zone.localize(wall, is_dst=None)
                break
            except pytz.AmbiguousTimeError:
                local = min(zone.localize(wall, is_dst=flag) for flag in (True, False))
                break
            except pytz.NonExistentTimeError:
                wall += timedelta(minutes=1)
        return local.astimezone(pytz.UTC).replace(tzinfo=None)

    def _period(self, day):
        return self._boundary(day), self._boundary(day + timedelta(days=1))

    def _business_date(self, utc):
        utc = fields.Datetime.to_datetime(utc)
        day = self._local(utc).date()
        return day if utc >= self._boundary(day) else day - timedelta(days=1)
