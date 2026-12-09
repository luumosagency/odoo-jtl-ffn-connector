# -*- coding: utf-8 -*-
"""The JTL stock delta cron (stocks/updates) queues real changes, ends a
window and moves on, and never replays more than the configured lookback."""
import json
from datetime import datetime, timedelta
from unittest.mock import patch

from odoo.tests import TransactionCase, tagged

STUCK_PAGE = ('/api/v1/merchant/stocks/updates'
              '?fromDate=2025-12-23T21:50:18Z&toDate=2025-12-23T22:50:22Z')


class _Resp:
    def __init__(self, status, payload=None):
        self.status_code = status
        self._payload = payload
        self.text = json.dumps(payload) if payload is not None else ''

    def json(self):
        return self._payload


def _change(jfsku, version, level, at):
    return {
        'stockChangeId': {'warehouseId': 'WH-1', 'jfsku': jfsku, 'stockVersion': version},
        'stockLevel': level,
        'stockLevelBlocked': 0,
        'changeType': 'ReservationCanceled',
        'current': True,
        'modificationInfo': {'createdAt': at, 'updatedAt': at, 'state': 'New'},
        'merchantSku': 'sku-' + jfsku,
    }


@tagged('post_install', '-at_install')
class TestJtlStockDeltaSync(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        env = cls.env
        env['luumos.jtl.connector'].search([]).write({'active': False})
        cls.location = env.ref('stock.warehouse0').lot_stock_id
        cls.instance = env['luumos.jtl.connector'].create({
            'name': 'Test JTL stock delta',
            'jtl_stock_location_id': cls.location.id,
        })
        cls.Connector = type(cls.instance)
        cls.product = env['product.product'].create({
            'name': 'Delta Shoe', 'type': 'consu', 'is_storable': True,
            'luumos_jtl_external_id': 'JF-DELTA-1',
        })

    def _run(self, responses):
        calls = []

        def fake(rec, endpoint, method='GET', payload=None, headers=None):
            calls.append(endpoint)
            return responses.pop(0)

        with patch.object(self.Connector, '_make_jtl_api_call', fake):
            self.env['luumos.jtl.connector'].cron_stock_update_sync()
        return calls

    def _queues(self):
        return self.env['luumos.jtl.stock.data.queue'].search(
            [('jtl_instance_id', '=', self.instance.id)])

    def test_stuck_empty_page_is_dropped_and_mark_moves(self):
        """The saved page from 2025 is older than the lookback: it is not
        fetched again, the new window ends, and the empty window moves the mark."""
        self.instance.last_stock_next_page = STUCK_PAGE
        to = (datetime.utcnow() - timedelta(minutes=5)).strftime('%Y-%m-%dT%H:%M:%S.000+00:00')
        calls = self._run([_Resp(200, {'from': 'x', 'to': to, 'data': [],
                                       'moreDataAvailable': False})])
        self.assertEqual(len(calls), 1)
        self.assertNotIn('2025-12-23', calls[0])
        self.assertFalse(self.instance.last_stock_next_page)
        self.assertTrue(self.instance.luumos_jtl_last_stock_sync_date)
        self.assertGreater(self.instance.luumos_jtl_last_stock_sync_date,
                           datetime.utcnow() - timedelta(hours=1))

    def test_window_starts_no_earlier_than_lookback(self):
        self.instance.luumos_jtl_last_stock_sync_date = datetime(2026, 8, 5, 17, 40, 6)
        calls = self._run([_Resp(200, {'to': None, 'data': []})])
        from_value = calls[0].split('fromDate=')[1].split('&')[0]
        from_dt = datetime.strptime(from_value, '%Y-%m-%dT%H:%M:%SZ')
        self.assertGreater(from_dt, datetime.utcnow() - timedelta(days=2, hours=1))

    def test_changes_are_queued_with_newest_level_per_sku(self):
        now = datetime.utcnow()
        older = (now - timedelta(hours=2)).strftime('%Y-%m-%dT%H:%M:%S.000+00:00')
        newer = (now - timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M:%S.000+00:00')
        to = (now - timedelta(minutes=5)).strftime('%Y-%m-%dT%H:%M:%S.000+00:00')
        self._run([_Resp(200, {
            'to': to,
            'data': [_change('JF-DELTA-1', 849, 7, newer),
                     _change('JF-DELTA-1', 848, 9, older)],
            'moreDataAvailable': False,
        })])
        queues = self._queues()
        self.assertEqual(len(queues), 1)
        self.assertTrue(queues.delta_window_end)
        lines = queues.jtl_stock_queue_line_ids
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines.jtl_stock_data)['stockLevel'], 7)
        # The queue is open, so the mark waits for it to be applied.
        self.assertFalse(self.instance.luumos_jtl_last_stock_sync_date)

    def test_next_page_is_saved_and_resumed(self):
        to = (datetime.utcnow() - timedelta(minutes=5)).strftime('%Y-%m-%dT%H:%M:%S.000+00:00')
        next_url = ('https://ffn2.api.jtl-software.com/api/v1/merchant/stocks/updates'
                    '?fromDate=a&toDate=%s&page=2' % to.replace('+', '%2b').replace(':', '%3a'))
        self._run([_Resp(200, {'to': to, 'data': [], 'nextChunkUrl': next_url,
                               'moreDataAvailable': True})] * 1 + [
            _Resp(500, None)])
        self.assertEqual(self.instance.last_stock_next_page, next_url)
        calls = self._run([_Resp(200, {'to': to, 'data': [], 'moreDataAvailable': False})])
        self.assertEqual(calls[0], next_url)
        self.assertFalse(self.instance.last_stock_next_page)

    def test_api_error_keeps_the_page(self):
        self.instance.last_stock_next_page = False
        self._run([_Resp(401, None)])
        self.assertTrue(self.instance.last_stock_next_page)
        self.assertFalse(self.instance.luumos_jtl_last_stock_sync_date)
