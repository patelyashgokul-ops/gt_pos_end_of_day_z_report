from odoo import api, fields, models, _
from odoo.exceptions import AccessError


class PosSession(models.Model):
    _inherit = 'pos.session'

    gt_z_cash = fields.Json(copy=False, readonly=True, groups='point_of_sale.group_pos_manager')

    @api.model_create_multi
    def create(self, vals_list):
        if 'default_gt_z_cash' in self.env.context or any('gt_z_cash' in v for v in vals_list):
            raise AccessError(_('Cash evidence is recorded by POS only.'))
        return super().create(vals_list)

    def write(self, vals):
        if 'gt_z_cash' in vals:
            raise AccessError(_('Cash evidence is recorded by POS only.'))
        return super().write(vals)

    def _handle_cash_statement_entries(self, payment_method_closing=None):
        # Odoo folds corrections into the final balance. Preserve the pre-correction
        # balance and distinguish a missing input from an explicit zero.
        values = payment_method_closing or {}
        method = self.config_id._get_cash_payment_method()
        opening = not self.bank_statement_id
        expected = self.bank_statement_id.balance_end
        result = super()._handle_cash_statement_entries(values)
        if method and self.company_id in self.env.companies and self.env.user.has_group('point_of_sale.group_pos_user'):
            self.check_access('write')
            counted = values.get(str(method.id), values.get(method.id))
            # Only this session's protected POS evidence needs elevated access.
            session = self.sudo()
            evidence = {'opening': counted} if opening else dict(session.gt_z_cash or {})
            if not opening:
                evidence.update(expected=expected, counted=counted)
            super(PosSession, session).write({'gt_z_cash': evidence})
        return result
