# -*- coding: utf-8 -*-
"""Reservations of open pickings already synced to JTL survive
core `_free_reservation`; unsynced pickings keep core behaviour."""
from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestJtlReservationProtection(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        env = cls.env
        cls.wh = env.ref('stock.warehouse0')
        cls.stock = cls.wh.lot_stock_id
        cls.int_type = cls.wh.int_type_id
        cls.dest = env['stock.location'].create({
            'name': 'Festival T17307',
            'usage': 'internal',
            'location_id': cls.wh.view_location_id.id,
        })
        cls.product = env['product.product'].create({
            'name': 'Reservation Shoe T17307',
            'type': 'consu',
            'is_storable': True,
        })
        env['stock.quant']._update_available_quantity(cls.product, cls.stock, 5)

    def _transfer(self, qty, jtl_id=False):
        picking = self.env['stock.picking'].create({
            'picking_type_id': self.int_type.id,
            'location_id': self.stock.id,
            'location_dest_id': self.dest.id,
            'move_type': 'one',
            'move_ids': [(0, 0, {
                'name': self.product.name,
                'product_id': self.product.id,
                'product_uom_qty': qty,
                'product_uom': self.product.uom_id.id,
                'location_id': self.stock.id,
                'location_dest_id': self.dest.id,
            })],
        })
        picking.action_confirm()
        picking.action_assign()
        self.assertEqual(picking.state, 'assigned')
        if jtl_id:
            picking.luumos_jtl_outbound_inbound_id = jtl_id
        return picking

    def _inventory_set(self, qty):
        quant = self.env['stock.quant'].search([
            ('product_id', '=', self.product.id), ('location_id', '=', self.stock.id)])
        quant.with_context(inventory_mode=True).inventory_quantity = qty
        quant.action_apply_inventory()

    def test_inventory_adjustment_keeps_jtl_reservation(self):
        picking = self._transfer(5, jtl_id='AKV-T17307-A')
        self._inventory_set(2)
        self.assertEqual(picking.state, 'assigned')
        self.assertEqual(picking.move_ids.quantity, 5)

    def test_inventory_adjustment_unreserves_unsynced(self):
        picking = self._transfer(5)
        self._inventory_set(2)
        self.assertNotEqual(picking.state, 'assigned')

    def test_other_validation_keeps_jtl_reservation(self):
        synced = self._transfer(3, jtl_id='AKV-T17307-B')
        other = self._transfer(2)
        # Odoo thinks only 5 exist; JTL ships "other" with 4 (forced quantity).
        other.move_ids.quantity = 4
        other.move_ids.picked = True
        other._action_done()
        self.assertEqual(other.state, 'done')
        self.assertEqual(synced.state, 'assigned')
        self.assertEqual(synced.move_ids.quantity, 3)

    def test_unsynced_loses_lines_synced_keeps(self):
        """Unsynced newest picking still loses its lines first; the synced one
        stays reserved."""
        synced = self._transfer(3, jtl_id='AKV-T17307-C')
        unsynced = self._transfer(2)
        self._inventory_set(3)
        self.assertEqual(synced.state, 'assigned')
        self.assertNotEqual(unsynced.state, 'assigned')
