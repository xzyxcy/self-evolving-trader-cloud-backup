import os, sqlite3, json, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
from web import profit as p

class Ledger(unittest.TestCase):
    def setUp(self):
        self.folder=tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path=Path(self.folder.name)/'ledger.db'
        self.c=sqlite3.connect(self.path)
        self.addCleanup(self.c.close)
        self.c.executescript("""
        CREATE TABLE income(owner, symbol, ts, kind, asset, amount);
        CREATE TABLE coverage(owner,start,end);
        CREATE TABLE fills(owner, symbol,order_id,ts,side,kind,price,qty,pnl,fee,asset,trade_id);
        INSERT INTO coverage VALUES ('demo:a',10,80);
        INSERT INTO coverage VALUES ('live:a',20,90);
        """)
        self.c.commit()
    def test_net_and_coverage(self):
        self.c.executemany('INSERT INTO income VALUES (?,?,?,?,?,?)',[
           ('demo:a','BTC',19,'COMMISSION','USDT','-.05'),('demo:a','BTC',19,'FUNDING_FEE','USDT','.04'),
           ('demo:a','BTC',19,'REALIZED_PNL','USDT','1.04'),('demo:a','BTC',19,'COMMISSION','USDT','-.01'),
           ('demo:a','BTC',9,'REALIZED_PNL','USDT',30),('demo:a','BTC',81,'REALIZED_PNL','USDT',31),
           ('demo:a','BTC',19,'TRANSFER','USDT',2000),('live:a','BTC',21,'REALIZED_PNL','USDT',987),
           ('demo:a','BTC',19,'COMMISSION','BNB',-.0001)])
        self.c.commit()
        start,end,events,other=p.read_income(self.path,'demo:a',100)
        self.assertEqual((start,end,other),(10,80,['BNB']))
        self.assertEqual(events,[dict(symbol='BTC',t=19,commission=-0.06,realized=1.04,funding=0.04)])
        self.assertEqual(p.read_income(self.path,'live:a',20)[2],[])
        self.assertEqual(p.read_income(self.path,'demo:b',100),(None,None,[],[]))
    def test_close_order_split_and_price(self):
        self.c.executemany('INSERT INTO fills VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',[
           ('a','BTC','2',10,'BUY','部分止盈','100','1','.4','.1','USDT','1'),
           ('a','BTC','2',11,'BUY','部分止盈','102','3','.6','.2','USDT','2'),
           ('a','BTC','1',9,'SELL','开仓','120','10','0','.3','USDT','0'),
           ('live:a','BTC','2',11,'BUY','部分止盈','120','1','.1','0','USDT','1'),
           ('a','ETH','2',12,'BUY','平仓',110,1,1,.05,'BNB','1'),
           ('a','BTC','3',14,'BUY','保护止损',120,6,'.05','.05','USDT','3')])
        self.c.commit()
        orders=p.read_orders(self.path,'a',11,14)
        self.assertEqual(len(orders),3)
        self.assertEqual(orders[0]['qty'],4)
        self.assertEqual(orders[0]['price'],101.5)
        self.assertEqual([v['net'] for v in orders],[.7,None,0])
        self.assertEqual(set(orders[0]),set('symbol t kind side qty price fee pnl net'.split()))
        self.assertEqual(len(p.read_orders(self.path,'a',11,12)),2)
    def test_no_write(self):
        before=self.path.read_bytes()
        with self.assertRaises(sqlite3.OperationalError):
            c=p.reader(self.path)
            try:c.execute("DELETE FROM income")
            finally:c.close()
        self.assertEqual(self.path.read_bytes(),before)
    def test_no_db_creation(self):
        bad=self.path.parent/'missing.db'
        with self.assertRaises(OSError):p.reader(bad)
        self.assertFalse(bad.exists())
    def test_bad_amount(self):
        for x in ('NaN','Inf','-Infinity'):
            with self.assertRaises(ValueError):p.amount(x)
    def test_disabled(self):
        with patch.object(p,'identity',return_value=('live',None,None)):
            d=p.report()
            self.assertFalse(d['configured'])
            self.assertNotIn('orders',d)
    def test_switch_aborts(self):
        with patch.object(p,'identity',side_effect=[('demo','demo:a','a'),('live','live:a','live:a')]),patch.object(p,'read_income',return_value=(10,80,[],[])),patch.object(p,'read_orders',return_value=[]):
            with self.assertRaises(ValueError):p.report()
    def test_unavailable_orders(self):
        with patch.object(p,'identity',return_value=('demo','demo:a','a')),patch.object(p,'read_income',return_value=(10,80,[],[])),patch.object(p,'read_orders',side_effect=sqlite3.Error):
            r=p.report()
            self.assertTrue(r['sync_warning'])
            self.assertNotIn('demo:a',json.dumps(r))


    def test_route_dispatch_no_trade_engine_start(self):
        from web import server
        endpoint=next(route for route in server.app.routes if getattr(route,'path',None) in ('/static','/static/api/profit.json'))
        self.assertEqual(endpoint.path,'/static/api/profit.json')
        with patch.object(p,'report',return_value={'ok':True}):
            response=endpoint.endpoint()
            self.assertEqual(response.status_code,200)
            self.assertIn('no-store',response.headers['cache-control'])
        with patch.object(p,'report',side_effect=ValueError('not public')):
            response=endpoint.endpoint()
            self.assertEqual(response.status_code,503)
            self.assertNotIn(b'not public',response.body)
