# -*- coding: utf-8 -*-
"""The money path: a JTL return on a Shopify order is created in Shopify,
and its credit note is refunded by Shopify once the return exists there."""
from unittest.mock import patch

from odoo.tests import tagged

from .common import BridgeCase


@tagged('post_install', '-at_install', 'luumos_jtl_shopify_bridge')
class TestBridgeReturns(BridgeCase):

    def test_jtl_return_is_created_in_shopify_then_refunded(self):
        order = self._order()
        self._delivered(order)
        picking = self._jtl_return()
        self.assertEqual(picking.state, 'done')

        negatives = self._negatives(order)
        product_line = negatives.filtered(lambda l: l.product_id == self.product)
        discount_line = negatives.filtered(lambda l: l.product_id == self.discount)
        self.assertEqual(len(product_line), 1)
        self.assertEqual(len(discount_line), 1, 'the Shopify discount is credited with the item')
        self.assertEqual(discount_line.price_unit, -20.0)

        # the Shopify return was queued for the returned product line only
        self.assertEqual(len(self.creates), 1)
        self.assertEqual(self.creates[0], product_line)
        positive = order.order_line.filtered(
            lambda l: l.product_id == self.product and l.product_uom_qty > 0)
        self.assertEqual(product_line.luumos_shopify_return_origin_line_id, positive)
        self.assertEqual(product_line.luumos_shopify_return_reason, 'SIZE_TOO_SMALL')
        self.assertEqual(product_line.luumos_shopify_return_note, 'TooSmall')
        self.assertFalse(discount_line.luumos_shopify_return_origin_line_id)

        # the credit note is posted before Shopify knows the return: no close yet
        credit_note = self._credit_note(order)
        self.assertEqual(credit_note.state, 'posted')
        self.assertEqual(credit_note.amount_untaxed, 80.0)
        self.assertFalse(self.closes)

        # once Shopify answered the create, the posted credit note is closed
        product_line.write({
            'luumos_shopify_return_id': 'gid://shopify/Return/1',
            'luumos_shopify_return_line_id': 'gid://shopify/ReturnLineItem/1',
            'luumos_shopify_return_status': 'OPEN',
        })
        self.env['luumos.shopify.return.queue.line']._luumos_shopify_close_notes_posted_first(product_line)
        self.assertEqual(self.closes, [credit_note])

    def test_unknown_jtl_reason_goes_to_shopify_as_other_with_the_wording(self):
        order = self._order()
        self._delivered(order)
        self._jtl_return(reason='ParcelDamagedInTransit')
        line = self._negatives(order).filtered(lambda l: l.product_id == self.product)
        self.assertEqual(line.luumos_shopify_return_reason, 'OTHER')
        self.assertEqual(line.luumos_shopify_return_note, 'ParcelDamagedInTransit')

    def test_store_that_keeps_returns_in_odoo_queues_nothing(self):
        self.shop.luumos_shopify_return_sync_outbound = False
        order = self._order()
        self._delivered(order)
        self._jtl_return()
        self.assertTrue(self._credit_note(order))
        self.assertFalse(self.creates)
        self.assertFalse(self.closes)

    def test_order_from_another_channel_keeps_plain_odoo(self):
        order = self._order(shopify=False)
        self._delivered(order)
        self._jtl_return()
        negatives = self._negatives(order)
        # no Shopify adjacency: only the product is credited
        self.assertEqual(negatives.product_id, self.product)
        self.assertFalse(negatives.luumos_shopify_return_origin_line_id)
        self.assertFalse(self.creates)

    def test_order_paid_outside_odoo_never_reaches_shopify(self):
        order = self._order()
        self._delivered(order)
        with patch.object(type(order), '_luumos_jtl_is_marketplace_order', lambda o: o == order):
            picking = self._jtl_return()
            self.assertEqual(picking.state, 'done')
            credit_note = self._credit_note(order)
            credit_note.line_ids.sale_line_ids.write({
                'luumos_shopify_return_line_id': 'gid://shopify/ReturnLineItem/9'})
            credit_note._luumos_shopify_maybe_enqueue_close()
        self.assertFalse(self.creates)
        self.assertFalse(self.closes)

    def test_return_without_slip_is_found_by_the_shopify_order_name(self):
        order = self._order(name='#1042')
        self._delivered(order)
        picking = self._jtl_return(outbound_id=None, internalNote='No slip, order #1042')
        self.assertEqual(picking.sale_id, order)

    def test_free_replacement_line_is_a_free_line(self):
        order = self._order()
        line = order.order_line.filtered(lambda l: l.product_id == self.product)
        self.assertFalse(line._luumos_jtl_is_free_line())
        line.luumos_shopify_is_replacement = True
        self.assertTrue(line._luumos_jtl_is_free_line())
