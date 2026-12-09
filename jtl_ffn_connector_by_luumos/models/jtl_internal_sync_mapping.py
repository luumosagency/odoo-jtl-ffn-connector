# -*- coding: utf-8 -*-
from odoo import api, fields, models, _
from odoo.exceptions import ValidationError

TRANSFER_STATE = [
    ('draft', 'Draft'),
    ('waiting', 'Waiting Another Operation'),
    ('confirmed', 'Waiting'),
    ('assigned', 'Ready'),
    ('done', 'Done'),
    ('cancel', 'Cancelled'),
]


class JTLInternalSyncMapping(models.Model):
    _name = 'luumos.jtl.internal.sync.mapping'
    _description = 'JTL Internal Sync Mapping'
    _order = 'jtl_operation_type_id, id'

    jtl_instance_id = fields.Many2one(
        'luumos.jtl.connector',
        string='Instance',
        required=True,
        ondelete='cascade',
    )
    jtl_operation_type_id = fields.Many2one(
        'stock.picking.type',
        string='Operation Type',
        domain=[('code', '=', 'internal')],
        required=True,
    )
    jtl_source_location_id = fields.Many2one(
        'stock.location',
        string='Source Location',
    )
    jtl_source_location_all = fields.Boolean(
        string='All Source Locations',
        help='When enabled, this mapping applies to all source locations.',
    )
    jtl_destination_location_id = fields.Many2one(
        'stock.location',
        string='Destination Location',
    )
    jtl_destination_location_all = fields.Boolean(
        string='All Destination Locations',
        help='When enabled, this mapping applies to all destination locations.',
    )
    jtl_trigger_status = fields.Selection(
        TRANSFER_STATE,
        string='Trigger Status',
        required=True,
    )
    jtl_sync_delay = fields.Float(
        string='Sync Delay',
        default=5,
        help='Delay the sync by a few minutes to allow for internal processes.',
    )
    jtl_sync_as = fields.Selection(
        [('inbound', 'Inbound'), ('outbound', 'Outbound')],
        string='Sync As',
        required=True,
    )

    @api.onchange('jtl_source_location_all')
    def _onchange_jtl_source_location_all(self):
        if self.jtl_source_location_all:
            self.jtl_source_location_id = False

    @api.onchange('jtl_destination_location_all')
    def _onchange_jtl_destination_location_all(self):
        if self.jtl_destination_location_all:
            self.jtl_destination_location_id = False

    @api.constrains('jtl_source_location_all', 'jtl_source_location_id',
                    'jtl_destination_location_all', 'jtl_destination_location_id')
    def _check_location_selection(self):
        for rec in self:
            if not rec.jtl_source_location_all and not rec.jtl_source_location_id:
                raise ValidationError(_("Source Location is required unless 'All Source Locations' is enabled."))
            if not rec.jtl_destination_location_all and not rec.jtl_destination_location_id:
                raise ValidationError(_("Destination Location is required unless 'All Destination Locations' is enabled."))
