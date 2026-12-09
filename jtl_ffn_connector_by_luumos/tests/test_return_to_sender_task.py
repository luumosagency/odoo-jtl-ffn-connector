# -*- coding: utf-8 -*-
"""A JTL return booked as Return to sender opens one task,
tagged returntosender."""
from odoo.tests import TransactionCase


class TestReturnToSenderTask(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        env = cls.env
        cls.wh = env.ref('stock.warehouse0')
        env['luumos.jtl.connector'].search([]).write({'active': False})
        cls.instance = env['luumos.jtl.connector'].create({
            'name': 'Test JTL RTS',
            'jtl_return_operation_types_ids': [(6, 0, [cls.wh.in_type_id.id])],
        })
        cls.product = env['product.product'].create({
            'name': 'Sparkle Shine 39', 'type': 'consu', 'is_storable': True,
            'list_price': 100.0, 'luumos_jtl_external_id': 'JF-RTS',
        })
        env['stock.quant']._update_available_quantity(
            cls.product, cls.wh.lot_stock_id, 5)
        cls.partner = env['res.partner'].create({
            'name': 'RTS Customer', 'email': 'rts@example.com'})
        cls.project = env['project.project'].create({'name': 'CC RTS'})
        cls.open_stage = env['project.task.type'].create({
            'name': 'Open', 'project_ids': [(6, 0, [cls.project.id])]})
        params = env['ir.config_parameter'].sudo()
        params.set_param('jtl_ffn_connector_by_luumos.rts_project_id', cls.project.id)
        params.set_param('jtl_ffn_connector_by_luumos.rts_stage_id', cls.open_stage.id)
        cls.cc_users = env['res.users'].create([{
            'name': 'CC %s RTS' % n, 'login': 'cc_%s_rts' % n,
            'groups_id': [(6, 0, [env.ref('base.group_user').id])],
        } for n in ('a', 'b')])
        params.set_param('jtl_ffn_connector_by_luumos.rts_user_ids',
                         ','.join(str(i) for i in cls.cc_users.ids))
        cls.Line = env['luumos.jtl.return.data.queue.line']
        cls.Task = env['project.task']

    def _delivered_order(self, outbound_id):
        so = self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'warehouse_id': self.wh.id,
            'order_line': [(0, 0, {'product_id': self.product.id,
                                   'product_uom_qty': 1, 'price_unit': 100.0})],
        })
        so.action_confirm()
        delivery = so.picking_ids
        delivery.action_assign()
        delivery.move_ids.write({'quantity': 1, 'picked': True})
        delivery.button_validate()
        delivery.luumos_jtl_outbound_inbound_id = outbound_id
        return so

    def _return_data(self, return_id, outbound_id, reason):
        return {
            'returnId': return_id,
            'merchantReturnNumber': 'Return#' + return_id,
            'state': 'Announced',
            'items': [{'jfsku': 'JF-RTS', 'quantity': 1, 'reason': reason,
                       'reasonNote': 'Annahme verweigert',
                       'outboundId': outbound_id}],
            'internalNote': '', 'externalNote': '', 'contact': '',
        }

    def _tasks(self, return_id):
        return self.Task.search([('luumos_jtl_return_id', '=', return_id)])

    def test_return_to_sender_opens_one_tagged_task(self):
        so = self._delivered_order('AKV-RTS-1')
        data = self._return_data('RET-RTS-1', 'AKV-RTS-1',
                                 'RecipientCouldNotBeDetermined')
        status, _logs = self.Line._import_jtl_return(data, self.instance)
        self.assertEqual(status, 'imported')
        task = self._tasks('RET-RTS-1')
        self.assertEqual(len(task), 1)
        self.assertEqual(task.project_id, self.project)
        self.assertEqual(task.stage_id, self.open_stage)
        self.assertEqual(task.tag_ids.mapped('name'), ['returntosender'])
        self.assertEqual(task.partner_id, self.partner)
        self.assertEqual(task.user_ids, self.cc_users)
        self.assertIn(so.name, task.name)
        self.assertIn('rts@example.com', task.description)
        self.assertIn('Annahme verweigert', task.description)

        # A replay opens nothing new.
        self.Line._import_jtl_return(data, self.instance)
        self.assertEqual(len(self._tasks('RET-RTS-1')), 1)

    def test_normal_return_opens_no_task(self):
        self._delivered_order('AKV-RTS-2')
        data = self._return_data('RET-RTS-2', 'AKV-RTS-2', 'NoReason')
        self.Line._import_jtl_return(data, self.instance)
        self.assertFalse(self._tasks('RET-RTS-2'))

    def test_unassigned_return_to_sender_still_opens_a_task(self):
        data = self._return_data('RET-RTS-3', False,
                                 'RecipientCouldNotBeDetermined')
        data['items'][0].pop('outboundId')
        status, _logs = self.Line._import_jtl_return(data, self.instance)
        self.assertEqual(status, 'failed')
        task = self._tasks('RET-RTS-3')
        self.assertEqual(len(task), 1)
        self.assertIn('RET-RTS-3', task.name)

    def test_no_project_set_opens_no_task(self):
        self.env['ir.config_parameter'].sudo().set_param(
            'jtl_ffn_connector_by_luumos.rts_project_id', '')
        self._delivered_order('AKV-RTS-4')
        data = self._return_data('RET-RTS-4', 'AKV-RTS-4',
                                 'RecipientCouldNotBeDetermined')
        status, _logs = self.Line._import_jtl_return(data, self.instance)
        self.assertEqual(status, 'imported')
        self.assertFalse(self._tasks('RET-RTS-4'))
