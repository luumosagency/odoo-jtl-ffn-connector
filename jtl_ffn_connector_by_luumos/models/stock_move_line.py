# -*- coding: utf-8 -*-
import logging

from odoo import models
from odoo.tools import OrderedSet

_logger = logging.getLogger(__name__)


class StockMoveLine(models.Model):
    _inherit = 'stock.move.line'

    def _jtl_protected_reservation_domain(self, product_id, location_id, lot_id=None,
                                          package_id=None, owner_id=None):
        """Reserved lines that core `_free_reservation` would
        consider, restricted to open pickings already handed to JTL.

        Once JTL holds the outbound (internal transfer or delivery), the
        units are physically being picked there; Odoo must not hand their
        reservation to someone else, or the picking drops to Waiting and the
        shipping import can no longer validate it.
        """
        return [
            ('state', 'not in', ['done', 'cancel']),
            ('product_id', '=', product_id.id),
            ('lot_id', '=', lot_id.id if lot_id else False),
            ('location_id', '=', location_id.id),
            ('owner_id', '=', owner_id.id if owner_id else False),
            ('package_id', '=', package_id.id if package_id else False),
            ('quantity_product_uom', '>', 0.0),
            ('picked', '=', False),
            ('picking_id.luumos_jtl_outbound_inbound_id', '!=', False),
            ('picking_id.state', 'not in', ['done', 'cancel']),
        ]

    def _free_reservation(self, product_id, location_id, quantity, lot_id=None,
                          package_id=None, owner_id=None, ml_ids_to_ignore=None):
        protected = self.env['stock.move.line'].search(
            self._jtl_protected_reservation_domain(
                product_id, location_id, lot_id=lot_id,
                package_id=package_id, owner_id=owner_id))
        if protected:
            _logger.info(
                "JTL: kept reservation of %s line(s) on JTL-synced pickings %s "
                "(product %s, location %s, %s unavailable)",
                len(protected), protected.picking_id.mapped('name'),
                product_id.display_name, location_id.display_name, quantity)
            ml_ids_to_ignore = OrderedSet(ml_ids_to_ignore or ()) | OrderedSet(protected.ids)
        return super()._free_reservation(
            product_id, location_id, quantity, lot_id=lot_id, package_id=package_id,
            owner_id=owner_id, ml_ids_to_ignore=ml_ids_to_ignore)
