from odoo import api, fields, models, _
from odoo.exceptions import AccessError


class SnapshotLine(models.AbstractModel):
    _name = 'gt.pos.z.line'
    _description = 'POS Z Snapshot Line'
    _check_company_auto = True

    report_id = fields.Many2one('gt.pos.z.report', required=True, index=True,
                                check_company=True, ondelete='cascade')
    company_id = fields.Many2one(related='report_id.company_id', store=True, index=True)
    currency_id = fields.Many2one(related='report_id.currency_id', store=True)

    @api.model_create_multi
    def create(self, vals_list):
        raise AccessError(_('Use report generation to create snapshot lines.'))

    def _insert_snapshot(self, report, rows):
        report.ensure_one()
        if not self.env.su or report.state != 'draft':
            raise AccessError(_('A draft report is required.'))
        if rows:
            super().create([dict(row, report_id=report.id) for row in rows])

    def _clear_draft(self, report):
        if not self.env.su or report.state != 'draft' or self.report_id - report:
            raise AccessError(_('Invalid draft.'))
        return super().unlink()

    def write(self, vals):
        raise AccessError(_('Snapshot lines cannot be edited.'))

    def unlink(self):
        raise AccessError(_('Snapshot lines cannot be deleted.'))


class PaymentLine(models.Model):
    _name = 'gt.pos.z.payment.line'
    _inherit = 'gt.pos.z.line'
    _description = 'POS Z Tender'
    _rec_name = 'payment_method_name_snapshot'

    payment_method_id = fields.Many2one('pos.payment.method', check_company=True, ondelete='restrict')
    payment_method_name_snapshot = fields.Char(required=True)
    method_type = fields.Char(required=True)
    payment_count = fields.Integer()
    incoming_amount = fields.Monetary()
    outgoing_amount = fields.Monetary()
    net_amount = fields.Monetary()


class CashierLine(models.Model):
    _name = 'gt.pos.z.cashier.line'
    _inherit = 'gt.pos.z.line'
    _description = 'POS Z Cashier'
    _rec_name = 'cashier_name_snapshot'

    cashier_identity = fields.Char(required=True)
    cashier_name_snapshot = fields.Char(required=True)
    order_count = fields.Integer()
    sales_amount = fields.Monetary()
    refund_amount = fields.Monetary()
    net_amount = fields.Monetary()


class TaxLine(models.Model):
    _name = 'gt.pos.z.tax.line'
    _inherit = 'gt.pos.z.line'
    _description = 'POS Z Tax'
    _rec_name = 'tax_name_snapshot'

    tax_id = fields.Many2one('account.tax', check_company=True, ondelete='restrict')
    tax_name_snapshot = fields.Char(required=True)
    taxable_base = fields.Monetary()
    tax_amount = fields.Monetary()


class SessionLine(models.Model):
    _name = 'gt.pos.z.session.line'
    _inherit = 'gt.pos.z.line'
    _description = 'POS Z Session'
    _rec_name = 'session_name_snapshot'

    session_id = fields.Many2one('pos.session', required=True, check_company=True, ondelete='restrict')
    session_name_snapshot = fields.Char()
    pos_config_id = fields.Many2one('pos.config', required=True, check_company=True, ondelete='restrict')
    pos_name_snapshot = fields.Char()
    start_local = fields.Char('Start (local)')
    end_local = fields.Char('End (local)')
    display_opening_cash = fields.Char('Opening', compute='_display_cash')
    display_cash_in_amount = fields.Char('In', compute='_display_cash')
    display_cash_out_amount = fields.Char('Out', compute='_display_cash')
    display_expected_closing_cash = fields.Char('Expected', compute='_display_cash')
    display_actual_closing_cash = fields.Char('Actual', compute='_display_cash')
    display_cash_difference = fields.Char('Difference', compute='_display_cash')

    @api.depends('cash_count_available', 'currency_id', 'opening_cash', 'cash_in_amount',
                 'cash_out_amount', 'expected_closing_cash', 'actual_closing_cash', 'cash_difference')
    def _display_cash(self):
        for line in self:
            for field in ('opening_cash', 'cash_in_amount', 'cash_out_amount', 'expected_closing_cash',
                          'actual_closing_cash', 'cash_difference'):
                line['display_' + field] = line.currency_id.format(line[field]) if line.cash_count_available else '—'

    session_start = fields.Datetime()
    session_stop = fields.Datetime()
    session_state_snapshot = fields.Char()
    period_order_count = fields.Integer()
    period_sales_amount = fields.Monetary()
    opening_cash = fields.Monetary()
    cash_in_amount = fields.Monetary()
    cash_out_amount = fields.Monetary()
    expected_closing_cash = fields.Monetary()
    actual_closing_cash = fields.Monetary()
    cash_difference = fields.Monetary()
    cash_count_available = fields.Boolean()
    cash_assigned_to_report = fields.Boolean()
    cross_day_session = fields.Boolean()
    cash_status = fields.Selection([
        ('na', 'Not applicable'), ('open', 'Open'), ('other', 'Another closing day'),
        ('missing', 'Count unavailable'), ('counted', 'Counted')], required=True)
