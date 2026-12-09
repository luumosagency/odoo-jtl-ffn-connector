# -*- coding: utf-8 -*-
from odoo import fields, models


class ProjectTask(models.Model):
    _inherit = 'project.task'

    # The JTL return a Return to sender task was opened for,
    # so a replayed return never opens a second one.
    luumos_jtl_return_id = fields.Char(
        string='JTL Return', index='btree_not_null', copy=False, readonly=True)
