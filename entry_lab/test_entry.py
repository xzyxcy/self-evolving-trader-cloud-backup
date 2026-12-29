import unittest,sqlite3,copy,json,tempfile
from contextlib import closing
from unittest.mock import patch
from pathlib import Path
from engine import path,ROUTES,guard,move,sizing,classify,evidence,rating,RULES
import worker,sources

T=1800000000
def case(**kw):
    x=dict(id='alpha',symbol='BTCUSDT',iv='15m',sec=900,signal=T,start=T,expires=T+5400,
       rules=dict(RULES),side='buy',kind='limit',cycle='上涨通道',atr=1.,entry=100.,spot=101.,sl=97.,tp1=104.,tp2=108.,
       tick=.01,lot=.01,minimum=.01,notional=5.,qty=1.,cost=10.,terminal=True,actual='未成交',episode='private')
    return dict(x,**kw)
def candles(*args):return {T+i*60:k for i,k in enumerate(args)}
def sim(*k,route='original',x=None):
    return path(x or case(),route,candles(*k),T+60*len(k))
wait=(101,102,100.7,101)
fill=(101,102,99.8,101)
win=(102,105,101,104)
end=(104,109,103,107)
fail=(101,102,96,99)
def results(ds=(0,1,1,0,0,0),prices=(100,100.2,100.4,100,100,None)):
    return [dict(route=k,r=v,end=T+300,price=p,filled=T+60 if v else None,status='净值',changes=[]) for k,p,v in zip(ROUTES,prices,ds)]
def source():
    x=case(routes=results(),finished=T+300)
    x['review']=classify(x,x['routes'])
    return x
def check(i,p=1,**kw):
    start=T+i*86400
    return case(**dict(dict(start=start,id='s'+str(i),finished=start+300,
       review=dict(label='只观察',why='差异不足或方向不一致'),routes=results((0,p,0,0,0,0))),**kw))
class Mechanics(unittest.TestCase):
    def test_limit_sides(self):
        self.assertEqual(move(case(),100,101,.2),100.2)
        self.assertEqual(move(case(side='sell'),100,99,.4),99.6)
    def test_stop_sides(self):
        self.assertEqual(move(case(kind='stop'),100,99,.2),99.8)
        self.assertEqual(move(case(kind='stop',side='sell'),100,101,.4),100.4)
    def test_never_cross(self):
        self.assertEqual(move(case(),100,100.1,.4),100.08)
        self.assertIsNone(move(case(),100,100.01,.4))
        self.assertIsNone(move(case(),100,99,.2))
    def test_control(self):
        self.assertTrue(guard(case(tp1=102),100))
        self.assertTrue(guard(case(cost=50),100))
        self.assertTrue(guard(case(sl=97.6),100))
        self.assertTrue(guard(case(tp1=103.2,sl=96.7),100))
        self.assertFalse(guard(case(),100))
    def test_tick_tolerance(self):
        self.assertFalse(guard(case(atr=1.201),100))
        self.assertTrue(guard(case(atr=1.21),100))
    def test_quantity(self):
        self.assertLessEqual(sizing(case(),100.4)*3.4,3)
        self.assertEqual(sim(wait,route='closer04',x=case(qty=.01))['status'],'风控排除')
    def test_no_lookahead(self):
        self.assertIsNone(path(case(),'original',candles(wait,fill,fail),T+119).get('filled'))
    def test_same_minute(self):
        self.assertIsNone(sim((101,105,96,100))['r'])
        self.assertIsNone(sim(fill,(101,105,96,100))['r'])
        self.assertIsNone(sim(fill,(101,105,99,100))['r'])
    def test_touch(self):
        self.assertEqual(sim((101,102,100,101))['status'],'触价未穿透')
        self.assertEqual(sim(fill,x=case(start=T+1))['status'],'首分钟顺序不明')
    def test_loss(self):
        self.assertAlmostEqual(sim(fill,fail)['r'],-1.033333)
    def test_short_win(self):
        x=case(side='sell',spot=99,sl=103,tp1=96,tp2=92)
        self.assertAlmostEqual(sim((99,101,98,99),(99,99,90,95),x=x)['r'],1.966667)
    def test_be(self):
        z=sim(fill,win,(102,103,99,100))
        self.assertEqual(z['status'],'保本退出')
        self.assertEqual(z['net_u'],1.9)
    def test_stop_gap(self):
        x=case(kind='stop',spot=99)
        self.assertEqual(sim((101.8,102,101,101.5),x=x)['status'],'执行不确定')
    def test_extension(self):
        x=case(expires=T+60)
        self.assertEqual(sim(wait,fill,fail,x=x)['status'],'未成交')
        self.assertEqual(sim(wait,fill,fail,x=x,route='extend')['status'],'止损')
    def test_cancel(self):
        x=case(cancel_at=T+90)
        self.assertEqual(sim(wait,fill,x=x)['status'],'撤单分钟顺序不明')
    def test_dynamic(self):
        z=sim(*([wait]*75),route='dynamic')
        self.assertEqual(z['changes'],[dict(price=100.2,at=T+2700),dict(price=100.4,at=T+4500)])
    def test_hold(self):
        x=case(rules=dict(RULES,hold=1))
        self.assertEqual(sim(fill,*([wait]*15),x=x)['status'],'持有到期')
    def test_skip(self):
        self.assertEqual(sim(route='skip')['r'],0)
    def test_gap(self):
        self.assertEqual(path(case(),'original',{},T+60)['status'],'行情缺口')
class Review(unittest.TestCase):
    def test_prioritize_extension(self):
        for v,k in [(1,'撤单过早'),(-.5,'正确撤单')]:
            r=classify(case(),results((0,1,1,0,v,0)))
            self.assertEqual((r['label'],r['key']),(k,'extend'))
    def test_duplicate_price(self):
        rs=results();rs[2]['price']=100.2
        self.assertNotIn('key',classify(case(),rs))
    def test_delta(self):
        self.assertEqual(source()['review']['key'],'closer02')
        self.assertEqual(classify(case(),results((0,-1,-1,0,0,0)))['label'],'避开亏损')
        self.assertNotIn('key',classify(case(),results((0,.49,1,0,0,0))))
    def test_bad_order_data(self):
        for x in [case(actual='部分成交'),case(actual='全成交'),case(terminal=False),case(problem='撤改')]:
            self.assertNotIn('key',classify(x,results()))
    def test_incomplete(self):
        rs=results();rs[3]['r']=None
        self.assertNotIn('key',classify(case(),rs))
        rs[1].pop('end')
        self.assertEqual(classify(case(),rs)['label'],'跟踪中')
        self.assertNotIn('key',classify(case(),rs[:-1]))
    def test_historical(self):
        self.assertFalse(evidence([dict(source(),backfill=True)]))
        self.assertEqual(evidence([source(),check(1,backfill=True)])[0]['yes'],0)
    def test_matching(self):
        c=evidence([source(),check(1,symbol='ETHUSDT'),check(2,side='sell'),check(3,kind='stop'),check(4,cycle='震荡区间'),check(5,spot=110),check(6)])[0]
        self.assertEqual(c['yes'],1)
    def test_non_overlap(self):
        c=evidence([source(),check(1,start=T+100),check(2),check(3,start=T+2*86400+100)])[0]
        self.assertEqual(c['yes'],1)
    def test_voting(self):
        c=evidence([source(),check(1,.249),check(2,.25),check(3,-.25)])[0]
        self.assertEqual((c['yes'],c['no'],c['flat'],c['rating']),(1,1,1,'有争议'))
    def test_negative(self):
        x=source();x['review']=classify(x,results((0,-1,-1,0,0,0)))
        self.assertEqual(evidence([x,check(1,-.5)])[0]['yes'],1)
    def test_downgrade(self):
        for n,name in [(3,'暂停'),(6,'归档')]:
            self.assertEqual(evidence([source()]+[check(i+1,-1) for i in range(n)])[0]['rating'],name)
    def test_no_activation(self):
        e=evidence([source()]+[check(i+1) for i in range(20)])[0]
        self.assertEqual(e['rating'],'待人工评估')
        self.assertNotEqual(rating(dict(e,days=9)),e['rating'])
        self.assertNotEqual(rating(dict(e,yes=19)),e['rating'])
class Records(unittest.TestCase):
    def test_clean(self):
        out=worker.public({'a':source(),'b':check(1)},[],T,[],True)
        s=json.dumps(out)
        for raw in ('alpha','episode','private','owner','s1'):self.assertNotIn(raw,s)
        self.assertFalse(out['reference'])
        self.assertEqual(out['cards'][0]['votes'],[[2,1]])
    def test_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            dbfile=Path(tmp)/'lab'
            with closing(sqlite3.connect(dbfile)) as db:
                worker.setup(db);vals={'alpha':source()};worker.persist(db,vals);worker.persist(db,vals)
            with closing(sqlite3.connect(dbfile)) as db:
                worker.setup(db);reloaded=worker.load(db)
                self.assertEqual(len(reloaded),1)
                self.assertEqual(reloaded['alpha'],source())
    def test_bar_cache(self):
        with closing(sqlite3.connect(':memory:')) as db,patch.object(worker,'get',return_value=[[T*1000,*wait,0,T*1000+59999],[(T+60)*1000,*win,0,T*1000+119999]]) as get:
            worker.setup(db)
            for i in range(2):
                self.assertEqual(worker.bars(db,'ETHUSDT',T,T+60,[1]),candles(wait))
            get.assert_called_once()
    def test_no_submit(self):
        for endpoint in ['order','algoOrder','account','../order','https://other']:
            with self.assertRaises(ValueError):worker.get(endpoint)
    def test_frozen_cancel(self):
        x=case()
        d=dict(done=True,filled=0,average=None,fill_time=None)
        sources.reconcile(x,d,{},T+240,True);sources.reconcile(x,d,{},T+10000,False)
        self.assertEqual(x['cancel_at'],T+240)
        self.assertTrue(x['problem'])
    def test_fill(self):
        for amount,status in [(1,'全成交'),(.3,'部分成交')]:
            x=case()
            sources.reconcile(x,dict(done=True,filled=amount,average=100.,fill_time=T+300),{},T+303,True)
            self.assertEqual(x['actual'],status)
    def test_pin(self):
        with tempfile.TemporaryDirectory() as temp,patch.object(sources,'DB',Path(temp)/'db'):
            with closing(sqlite3.connect(sources.DB)) as db:
                db.executescript("""CREATE TABLE jobs(owner,symbol,client,kind,algo,ref,done);
                CREATE TABLE demo_intents(owner,symbol,client,kind,algo,created);
                CREATE TABLE fills(owner,symbol,order_id,kind,ts,qty,price);
                INSERT INTO jobs VALUES('A','BTCUSDT','set-open-1111111111-123456789012','开仓',0,'9',1);
                INSERT INTO jobs VALUES('B','BTCUSDT','set-open-2222222222-123456789012','开仓',0,'10',1);
                INSERT INTO demo_intents SELECT owner,symbol,client,kind,algo,1800000000 FROM jobs;
                INSERT INTO fills VALUES('B','BTCUSDT','9','开仓',1800000000001,'1','100');""")
            d=sources.ledger(dict(pin=sources.fp('A')))
            self.assertEqual(len(d),1)
            self.assertEqual(next(iter(d.values()))['filled'],0)
    def test_paused(self):
        with tempfile.TemporaryDirectory() as t,closing(sqlite3.connect(':memory:')) as db,patch.object(worker,'STATE',Path(t)),patch.object(worker,'OUT',Path(t)/'report.json'),patch.object(sources,'scan') as spy:
            worker.setup(db)
            worker.publish(Path(t)/'settings.json',dict(ENTRY_LEARNING=False,ENTRY_REFERENCE=True))
            worker.cycle(db,{}, {},{})
            r=sources.read(worker.OUT)
            self.assertFalse(r['learning'] or r['reference']);spy.assert_not_called()
if __name__=='__main__':unittest.main()
