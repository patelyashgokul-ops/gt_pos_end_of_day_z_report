from odoo import api, fields, models, _
from odoo.exceptions import ValidationError


class Generate(models.TransientModel):
    _name = 'gt.pos.z.generate.wizard'
    _description = 'Generate Z Report'
    _check_company_auto = True

    company_id = fields.Many2one('res.company', required=True, default=lambda s: s.env.company)
    store_id = fields.Many2one('gt.pos.z.store', check_company=True, required=True)
    business_date = fields.Date(required=True, compute='_date', compute_sudo=False, readonly=False, store=True, precompute=True)
    timezone = fields.Char(compute_sudo=False, related='store_id.timezone')
    cutoff = fields.Float(compute_sudo=False, related='store_id.cutoff_hours')
    currency_id = fields.Many2one(compute_sudo=False, related='store_id.currency_id')
    local_period = fields.Char(compute='_period')

    @api.onchange('company_id')
    def _company(self):
        if self.company_id != self.store_id.company_id:
            self.store_id = False

    @api.depends('store_id')
    def _date(self):
        for w in self:
            w.business_date = w.store_id and w.store_id._business_date(fields.Datetime.now())

    @api.depends('business_date', 'store_id')
    def _period(self):
        for w in self:
            w.local_period = w.store_id and w.business_date and ' → '.join(
                w.store_id._local(t).strftime('%Y-%m-%d %H:%M %z') for t in w.store_id._period(w.business_date))

    def action_generate(self):
        self.ensure_one()
        self.check_access('read')
        if self.company_id != self.store_id.company_id:
            raise ValidationError(_('Choose a store in the selected company.'))
        reports = self.env['gt.pos.z.report']
        return reports.browse(reports.generate(self.store_id.id, self.business_date))._open()


class Review(models.TransientModel):
    _name = 'gt.pos.z.review.wizard'
    _description = 'Z Report Review'

    report_id = fields.Many2one('gt.pos.z.report', required=True, ondelete='cascade')
    note = fields.Text(required=True)

    @api.constrains('report_id')
    def _check_scope(self):
        for wizard in self:
            wizard.report_id._authorize()

    def action_revision(self):
        self.ensure_one()
        self.check_access('read')
        return self.report_id._revision(self.note)._open()

    def action_acknowledge(self):
        self.ensure_one()
        self.check_access('read')
        self.report_id._confirm(self.note)
        return {'type': 'ir.actions.act_window_close'}


class ReportPDF(models.AbstractModel):
    _name = 'report.gt_pos_end_of_day_z_report.report_pos_end_of_day_z'
    _description = 'Z Report PDF'

    @api.model
    def _get_report_values(self, docids, data=None):
        docs = self.env['gt.pos.z.report'].browse(docids)
        docs._authorize()
        return dict(doc_ids=docs.ids, doc_model=docs._name, docs=docs)
