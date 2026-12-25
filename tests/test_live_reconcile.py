"""Offline regression for the live and demo fill pipelines; no exchange transport."""
from contextlib import ExitStack
from pathlib import Path
import socket
import tempfile
import time
import unittest
from unittest.mock import patch

from web import binance_executor as be, demo_fills as fills, reconcile, trading_config


class ReconciliationTest(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        scoped = self.stack.enter_context
        scoped(patch.object(socket.socket, 'connect', side_effect=AssertionError('network disabled')))
        folder = scoped(tempfile.TemporaryDirectory())
        scoped(patch.object(fills, 'DB', Path(folder) / 'fills.sqlite3'))
        self.keys = dict(api_key='fixture', api_secret='fixture-secret')
        self.config = dict(mode='live', live=self.keys, demo=self.keys)
        scoped(patch.object(trading_config, 'load', return_value=self.config))
        self.original_class = be.BinanceExecutor
        self.client = scoped(patch.object(be, 'BinanceExecutor', autospec=True))
        self.executor = self.client.return_value
        self.executor._request.side_effect = self.exchange
        self.symbol = 'BTCUSDT'
        self.now = int(time.time()*1000)-60000
        self.owner = fills.owner_for('live','fixture')

    def exchange(self, method, path, args, signed=False):
        self.assertEqual(method,'GET')
        self.assertTrue(signed)
        if path.endswith('/algoOrder'):
            return dict(symbol=self.symbol,algoId=7,clientAlgoId='set-sl-fixture',
                        actualOrderId=12,algoStatus='FINISHED')
        if path.endswith('/order'):
            oid = int(args.get('orderId',11))
            return dict(symbol=self.symbol,orderId=oid,clientOrderId='set-close-fixture' if oid==11 else 'child',
                        status='FILLED',executedQty='1')
        self.assertTrue(path.endswith('/userTrades'))
        def trade(oid, tid, qty):
            return dict(symbol=self.symbol,orderId=oid,id=tid,qty=qty,side='SELL',
                        price='12',realizedPnl='1',commission='.01',commissionAsset='USDT',time=self.now)
        trades = [trade(11,81,'.4'),trade(11,82,'.6'),trade(12,83,'1'),trade(99,84,'1')]
        return [t for t in trades if 'orderId' not in args or t['orderId']==int(args['orderId'])]

    def test_live_recovery_and_account_isolation(self):
        cfg = be.ExecutorConfig(mode='live', **self.keys)
        reconcile.remember(cfg,dict(symbol=self.symbol,newClientOrderId='set-close-fixture'),False)
        reconcile.remember(cfg,dict(symbol=self.symbol,clientAlgoId='set-sl-fixture'),True)
        for _ in range(2):
            reconcile.once()
            fills.tick()
            self.assertEqual(self.client.call_args.args[0].base_url,trading_config._ENDPOINTS['live'])
        history = fills.history(self.symbol)['fills']
        self.assertEqual({(r['trade_id'],r['kind']) for r in history},
                         {('81','平仓'),('82','平仓'),('83','保护止损')})
        self.assertEqual(len(history),3)
        self.config['mode']='demo'
        self.assertEqual(fills.history(self.symbol)['fills'],[])
        reconcile.remember(be.ExecutorConfig(mode='demo',**self.keys),
                           dict(symbol=self.symbol,newClientOrderId='set-close-fixture'),False)
        reconcile.once()
        self.assertEqual(self.client.call_args.args[0].base_url,trading_config._ENDPOINTS['demo'])
        with fills.db() as con:
            owners={r[0] for r in con.execute('select distinct owner from demo_scan')}
            self.assertEqual(owners,{self.owner,fills.owner_for('demo','fixture')})
        self.config['mode']='live'
        self.config['live']={**self.keys,'api_key':'other'}
        self.assertEqual(fills.history(self.symbol)['fills'],[])

    def test_order_paths_journal_before_transport(self):
        # Bypass construction: the only transport is this in-process callback.
        real_class = self.original_class
        executor = object.__new__(real_class)
        executor.config = be.ExecutorConfig(mode='live', **self.keys)
        executor.symbol = self.symbol
        def interrupted(method, path, payload, signed):
            algo = path.endswith('algoOrder')
            client = payload['clientAlgoId' if algo else 'newClientOrderId']
            with fills.db() as con:
                row = con.execute('SELECT kind FROM demo_intents WHERE owner=? AND symbol=? AND client=? AND algo=?',
                                  (self.owner,self.symbol,client,int(algo))).fetchone()
            self.assertIsNotNone(row)
            raise TimeoutError('simulated missing response')
        executor._request = interrupted
        with self.assertRaises(TimeoutError):
            executor.place_order(newClientOrderId='set-close-fixture')
        with self.assertRaises(TimeoutError):
            executor.place_algo_order(clientAlgoId='set-sl-fixture')

    def test_missing_live_credentials_do_not_use_demo(self):
        self.config['live']={}
        reconcile.once()
        self.client.assert_not_called()


if __name__ == '__main__':
    unittest.main()
