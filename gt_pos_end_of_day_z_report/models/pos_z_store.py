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
    company_id = fields.Many2one('res.company', required=True, default=lambda s: s.env.company)
    currency_id = fields.Many2one('res.currency', required=True, default=lambda s: s.env.company.currency_id)
    pos_config_ids = fields.Many2many(
        'pos.config', 'gt_z_store_config_rel', 'store_id', 'config_id',
        string='POS Configurations', check_company=True, ondelete='restrict',
        context={'active_test': False})
    timezone = fields.Char(required=True, default='UTC')
    business_day_cutoff = fields.Integer('Cutoff (minutes after midnight)', required=True, default=0)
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
            if not configs or any(c.company_id != store.company_id for c in configs):
                raise ValidationError(_('Select registers from the store company.'))
            if any(c.currency_id != store.currency_id for c in configs):
                raise ValidationError(_('All registers must use the reporting currency.'))

    def write(self, vals):
        self.check_access('write')
        if vals.keys() & {'company_id', 'currency_id', 'pos_config_ids', 'timezone', 'business_day_cutoff'}:
            self.lock_for_update()
            if self.env['gt.pos.z.report'].search_count([('store_id', 'in', self.ids)], limit=1):
                raise ValidationError(_('Store settings are locked after the first report.'))
        return super().write(vals)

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
