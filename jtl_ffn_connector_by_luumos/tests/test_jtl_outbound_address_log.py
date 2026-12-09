# -*- coding: utf-8 -*-
"""A delivery JTL cannot take for a missing last name or city logs it once a
day, not on every 2-minute retry."""
from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestJtlOutboundAddressLog(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        env = cls.env
        env['luumos.jtl.connector'].search([]).write({'active': False})
        cls.instance = env['luumos.jtl.connector'].create({'name': 'Test JTL address log'})
        cls.partner = env['res.partner'].create({'name': 'Annette'})
        cls.picking = env['stock.picking'].create({
            'partner_id': cls.partner.id,
            'picking_type_id': env.ref('stock.picking_type_out').id,
        })
        cls.Line = env['luumos.jtl.outbound.data.queue.line']

    def _logs(self, message):
        return self.env['luumos.jtl.log.lines'].search_count([
            ('res_id', '=', self.picking.id), ('message', '=', message)])

    def test_same_failure_is_logged_once(self):
        msg = 'No lastname found for the shipping address'
        for _attempt in range(3):
            line = self.Line.create({'jtl_instance_id': self.instance.id,
                                     'jtl_delivery_id': self.picking.id,
                                     'jtl_type': 'export'})
            line._jtl_log_address_failure(self.instance, line, self.picking, msg)
        self.assertEqual(self._logs(msg), 1)

    def test_other_message_gets_its_own_line(self):
        line = self.Line.create({'jtl_instance_id': self.instance.id,
                                 'jtl_delivery_id': self.picking.id,
                                 'jtl_type': 'export'})
        line._jtl_log_address_failure(
            self.instance, line, self.picking, 'No lastname found for the shipping address')
        line._jtl_log_address_failure(
            self.instance, line, self.picking, 'No city found for the shipping address')
        self.assertEqual(self._logs('No city found for the shipping address'), 1)
