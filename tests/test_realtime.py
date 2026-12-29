"""Offline tests for accounting, quote freshness and account isolation. No exchange client."""
from collections import Counter
from contextlib import closing
from decimal import Decimal
from pathlib import Path
import sqlite3
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import web
from web import realtime as rt


DEMO = ('demo', 'demo:one', 'one')
LIVE = ('live', 'live:one', 'live:one')
OTHER = ('demo', 'demo:two', 'two')
BTC = 'BTCUSDT'
ETH = 'ETHUSDT'
TS = 1_800_000_000_000
END = TS - 2000


def row(kind, ref, amount, t=END, symbol=BTC, asset='USDT'):
    return kind, str(ref), symbol, asset, str(amount), t


class IncomeLedger(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'test.db'
        self.conn = sqlite3.connect(self.path)
        self.addCleanup(self.conn.close)
        self.conn.executescript("""
            CREATE TABLE coverage(owner TEXT PRIMARY KEY, start INTEGER, end INTEGER);
            CREATE TABLE income(owner TEXT, kind TEXT, ref TEXT, symbol TEXT, asset TEXT,
                                amount TEXT, ts INTEGER, PRIMARY KEY(owner, kind, ref));
            CREATE TABLE fills(owner TEXT, symbol TEXT, trade_id TEXT, order_id TEXT,
                               kind TEXT, side TEXT, price TEXT, qty TEXT, pnl TEXT, fee TEXT,
                               asset TEXT, ts INTEGER, PRIMARY KEY(owner,symbol,trade_id));
        """)
        for key in (DEMO, LIVE):
            self.conn.execute("INSERT INTO coverage VALUES(?,?,?)", (key[1], TS-1_800_000, END))
        self.conn.commit()

    def income(self, *rows, key=DEMO):
        with self.conn:
            self.conn.executemany("INSERT INTO income VALUES(?,?,?,?,?,?,?)",
                                  [(key[1], *r) for r in rows])

    def test_overlap_replaces_by_kind_and_reference_only(self):
        self.income(row('REALIZED_PNL', 1, '9'), row('COMMISSION', 1, '-.20'))
        overlay = (DEMO, END-1000, TS, [
            row('REALIZED_PNL', 1, '2.50'), row('REALIZED_PNL', 1, '2.50'),
            row('REALIZED_PNL', 2, '2.50'), row('FUNDING_FEE', 1, '-.04')])
        before = self.path.read_bytes()
        _, end, events, other, pool = rt.merge_income(self.path, DEMO, overlay, TS)
        self.assertEqual(end, TS)
        self.assertEqual(events, [dict(t=END, symbol=BTC, realized=5., commission=-.20, funding=-.04)])
        self.assertEqual(other, [])
        self.assertEqual(pool[(BTC, END//1000, 'REALIZED_PNL', Decimal('2.5'))], 2)
        self.assertEqual(self.path.read_bytes(), before)
        with closing(rt.ledger.reader(self.path)) as conn:
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute('DELETE FROM income')

    def test_other_account_overlay_or_discontinuous_coverage_is_ignored(self):
        self.income(row('REALIZED_PNL', 1, '7'), key=LIVE)
        self.income(row('REALIZED_PNL', 1, '3'))
        for owner, left in ((OTHER, END), (LIVE, END), (DEMO, END+2)):
            with self.subTest(owner=owner, left=left):
                overlay = (owner, left, TS, [row('REALIZED_PNL', 1, '99', TS)])
                _, end, events, _, _ = rt.merge_income(self.path, DEMO, overlay, TS)
                self.assertEqual(end, END)
                self.assertEqual([e['realized'] for e in events], [3.])
        self.assertEqual(rt.merge_income(self.path, OTHER, None, TS), (None,None,[],[],Counter()))

    def test_adjacent_coverage_current_time_and_currency_filter(self):
        overlay = (DEMO, END+1, TS+1000, [
            row('REALIZED_PNL', 1, 10, END), row('REALIZED_PNL', 2, 20, TS+1),
            row('FUNDING_FEE', 3, '-.07', TS, ETH), row('TRANSFER', 4, 800, TS),
            row('COMMISSION', 5, '-.004', TS, asset='BNB'),
            row('COMMISSION', 6, 0, TS, asset='USDC')])
        _, end, events, others, pool = rt.merge_income(self.path, DEMO, overlay, TS)
        self.assertEqual(end, TS)
        self.assertEqual(others, ['BNB'])
        self.assertEqual(events, [dict(symbol=ETH, t=TS, realized=0., commission=0., funding=-.07)])
        self.assertEqual(sum(pool.values()), 1)

    def test_nonfinite_amount_rejected(self):
        self.income(row('REALIZED_PNL', 1, 'NaN'))
        with self.assertRaises(ValueError):
            rt.merge_income(self.path, DEMO, None, TS)

    def test_split_fill_appears_before_income_then_settles_once(self):
        t = END + 1000
        with self.conn:
            self.conn.executemany("INSERT INTO fills VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", [
                ('one', BTC, '10','7','部分止盈','BUY','100','1','2','.05','USDT',t+1),
                ('one', BTC, '11','7','部分止盈','BUY','102','1','2','.05','USDT',t+702),
                ('two', BTC, '10','7','部分止盈','BUY','101','1','999','.05','USDT',t+702),
                ('one', ETH, '12','6','开仓','SELL','150','1','0','.01','USDT',TS-900001)])
        rows = rt.recent_fills(self.path, DEMO[2], TS)
        self.assertEqual(len(rows), 2)
        assets = SimpleNamespace(DB=self.path)
        fills = SimpleNamespace(DB=self.path, receipt_errors=set())
        overlay = (DEMO, END, TS, [
            row('REALIZED_PNL', 1, '2', t), row('COMMISSION', 1, '-.05', t),
            row('REALIZED_PNL', 2, '2', t), row('COMMISSION', 2, '-.05', t)])
        with patch.object(web,'asset_summary',assets,create=True), patch.object(web,'demo_fills',fills,create=True):
            pending = rt.build(DEMO, None, TS, rows)
            self.assertTrue(pending['pending'])
            self.assertEqual(pending['events'], [])
            self.assertEqual(pending['latest_fill'], t+702)
            self.assertEqual(len(pending['orders']), 1)
            self.assertEqual(pending['orders'][0]['net'], 3.9)
            settled = rt.build(DEMO, overlay, TS, rows)
            self.assertFalse(settled['pending'])
            self.assertEqual(settled['orders'], pending['orders'])
            self.assertEqual(settled['events'], [dict(symbol=BTC,t=t,realized=4.,commission=-.10,funding=0.)])


class Matching(unittest.TestCase):
    def test_each_receipt_consumed_once_in_same_second(self):
        pool = Counter({(BTC, END//1000, 'REALIZED_PNL', Decimal('1.20')):2,
                        (BTC, END//1000, 'COMMISSION', Decimal('-.02')):1})
        rows = [(BTC, END+ms, '1.2','.0200','USDT') for ms in (2,999)]
        self.assertTrue(rt.awaiting(rows, pool, TS))
        self.assertFalse(rt.awaiting(rows[:1], pool, TS))
        pool[(BTC, END//1000, 'COMMISSION', Decimal('-.02'))] += 1
        self.assertFalse(rt.awaiting(rows, pool, TS))
        self.assertEqual(sum(pool.values()), 4)

    def test_timestamp_symbol_sign_and_coverage_must_match(self):
        pool = Counter({(BTC, END//1000,'REALIZED_PNL',Decimal('-1')):1})
        for sym, t, amount, end in ((ETH,END,'-1',TS), (BTC,END+1000,'-1',TS),
                                    (BTC,END,'1',TS), (BTC,END+23,'-1',END),
                                    (BTC,END,'-1',None)):
            with self.subTest(sym=sym, t=t, amount=amount, end=end):
                self.assertTrue(rt.awaiting([(sym,t,amount,0,'USDT')], pool, end))
        self.assertFalse(rt.awaiting([(BTC,END+999,-1,0,'USDT')],pool,TS))

    def test_entry_fee_and_non_usdt_fee(self):
        row0 = (BTC, END, '0', '.05', 'USDT')
        self.assertTrue(rt.awaiting([row0],Counter(), TS))
        pool = Counter({(BTC,END//1000,'COMMISSION',Decimal('-.05')):1})
        self.assertFalse(rt.awaiting([row0],pool,TS))
        self.assertFalse(rt.awaiting([(BTC,END,0,'.01','BNB')],Counter(),TS))
        self.assertFalse(rt.awaiting([],Counter(),None))


class Positions(unittest.TestCase):
    def setUp(self):
        self.long = dict(symbol=BTC,side='long',mark=102.,entry=100.,quantity=2.,pnl=4.,booked=7.)
        self.short = dict(symbol=ETH,side='short',mark=98.,entry=100.,quantity=.5,pnl=1.,booked=3.)
        self.account = dict(as_of=TS-1500, balance={'totalWalletBalance':50.}, positions=[self.long,self.short])

    def test_remaining_size_only_both_sides_and_no_double_count(self):
        marks = {BTC:(TS,103.), ETH:(TS,94.)}
        a = rt.enrich(self.account, marks, TS)
        self.assertEqual([p['pnl'] for p in a['positions']], [6.,3.])
        self.assertEqual([p['booked'] for p in a['positions']], [7.,3.])
        self.assertEqual([p['stream'] for p in a['positions']], [True,True])
        self.assertEqual(a['balance'], self.account['balance'])
        self.assertEqual([p['pnl'] for p in self.account['positions']], [4.,1.])
        self.assertEqual(rt.enrich(self.account,marks,TS),a)

    def test_invalid_quotes_leave_exchange_pnl_unchanged(self):
        self.assertIsNone(rt.enrich(None,{},TS))
        for quote in [(TS-3201,112.),(TS-1501,112.),(TS+1001,112.),(TS,float('nan')),
                      (TS,float('inf')),(TS,0.),(TS,-1.),(TS,True),(TS,'103')]:
            with self.subTest(quote=quote):
                a = rt.enrich(self.account, {BTC:quote}, TS)
                p = a['positions'][0]
                self.assertFalse(p['stream'])
                self.assertEqual((p['mark'],p['mark_at'],p['pnl']), (102.,TS-1500,4.))

    def test_model_mismatch_or_non_linear_contract_falls_back(self):
        for change in [dict(pnl=400.),dict(quantity=0),dict(side='unknown'),dict(symbol='BTCUSD')]:
            base = dict(self.long,**change)
            marks = {base['symbol']:(TS,111.)}
            p = rt.enrich(dict(self.account,positions=[base]),marks,TS)['positions'][0]
            self.assertFalse(p['stream'])
            self.assertEqual(p['pnl'],base['pnl'])


class Isolation(unittest.TestCase):
    def test_switch_account_clears_marks_overlay_and_reports(self):
        feed = rt.Feed(threading.Event())
        feed.reset(DEMO)
        feed.marks.select(DEMO, [BTC])
        feed.marks.quotes[BTC] = (TS,105)
        feed.overlay = (DEMO,END,TS,[])
        feed.publish('profit', {'events':[123]})
        feed.reset(OTHER)
        self.assertEqual(feed.marks.select(OTHER,[BTC]),{})
        self.assertIsNone(feed.overlay)
        for name in ('pulse','profit'):
            self.assertFalse(feed.cache[name]['configured'])
            self.assertNotIn('events',feed.cache[name])

    def test_late_refresh_cannot_restore_old_owner(self):
        feed = rt.Feed(threading.Event())
        feed.reset(DEMO)
        old = feed.generation
        feed.reset(LIVE)
        with patch.object(rt,'tail',return_value=(DEMO,END,TS,[])):
            feed.refresh(DEMO,END,TS,old)
        self.assertIsNone(feed.overlay)
        self.assertEqual(feed.next_pull,0)

    def test_income_failure_keeps_last_overlay_and_releases_poll(self):
        feed = rt.Feed(threading.Event())
        feed.reset(DEMO)
        feed.pulling = True
        feed.overlay = (DEMO,END-5000,END,[])
        with patch.object(rt,'tail',side_effect=TimeoutError), patch.object(rt,'now',return_value=TS):
            feed.refresh(DEMO,END,TS,feed.generation)
        self.assertFalse(feed.pulling)
        self.assertEqual(feed.overlay,(DEMO,END-5000,END,[]))
        self.assertGreater(feed.next_pull,TS)


if __name__ == '__main__':
    unittest.main()
