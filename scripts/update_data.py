#!/usr/bin/env python3
from __future__ import annotations
import os,json,csv,io,re,statistics,subprocess,time,urllib.error,urllib.request,urllib.parse
from pathlib import Path
from datetime import date,datetime,timedelta,timezone
from zoneinfo import ZoneInfo
import short_term

ROOT=Path(__file__).resolve().parents[1]; DATA=ROOT/'data'; LATEST=DATA/'latest.json'; HISTORY=DATA/'history.json'; OVERRIDES=DATA/'manual_overrides.json'; CPI_CACHE=DATA/'core_cpi.json'; SHORT_MODEL=DATA/'short_term.json'
SYMBOLS=['SPY','QQQ','HOOD','ARKK','SMH','XBI','IWM','RSP']
WEIGHTS={'hood':14,'hoodqqq':14,'arkk':10,'breadth':10,'vix':8,'oil':9,'teny':11,'twoy':6,'fed':8,'cpi':5,'riskoff':5}
MACRO_IDS={'oil','teny','twoy','fed','cpi'}; SPEC_IDS={'hood','hoodqqq','arkk','breadth','vix','riskoff'}
FRED_IDS={'DGS10':'DGS10','DGS2':'DGS2','VIX':'VIXCLS','BRENT':'DCOILBRENTEU','WTI':'DCOILWTICO','FED':'DFEDTARU','CORE_CPI':'CPILFESL'}

def clamp(x,lo=0,hi=10): return max(lo,min(hi,float(x)))
def lin(x,a,b,lo=0,hi=10): return lo+(hi-lo)*(x-a)/(b-a)
FRED_API='https://api.stlouisfed.org/fred/series/observations'
SITE_UA='us-sharemarket-crisis-predictor/1.0 (+https://github.com/zhangmingzhi1990-cloud/US-sharemarket-crisis-predictor)'
TREASURY_CSV='https://home.treasury.gov/resource-center/data-chart-center/interest-rates/daily-treasury-rates.csv/{y}/all?type=daily_treasury_yield_curve&field_tdr_date_value={y}&page&_format=csv'
CBOE_INDEX='https://cdn.cboe.com/api/global/us_indices/daily_prices/{name}_History.csv'
NYFED_EFFR='https://markets.newyorkfed.org/api/rates/unsecured/effr/search.json?startDate={a}&endDate={b}&type=rate'
EIA_DAILY='https://www.eia.gov/dnav/pet/hist/LeafHandler.ashx?n=PET&s={sid}&f=D'
BLS_API='https://api.bls.gov/publicAPI/v1/timeseries/data/'
CORE_CPI_BLS='CUSR0000SA0L1E'; CPI_FIRST_YEAR=2019
MAX_AGE_DAYS={'CPILFESL':100,'DCOILBRENTEU':14,'DCOILWTICO':14}  # everything else: 10

NASDAQ='https://api.nasdaq.com/api/quote/{symbol}/historical?{query}'
NASDAQ_HEADERS={'User-Agent':'Mozilla/5.0 (compatible; public-market-history/1.0)','Accept':'application/json, text/plain, */*','Origin':'https://www.nasdaq.com'}
NEW_YORK=ZoneInfo('America/New_York')

def req_json(url,headers=None,timeout=20):
    r=urllib.request.Request(url,headers=headers or {'User-Agent':'Mozilla/5.0 correction-index'})
    with urllib.request.urlopen(r,timeout=timeout) as x:return json.loads(x.read().decode())
def nasdaq_ohlc(symbol,start,end):
    """{iso date: (open, high, low, close)} of completed sessions."""
    query=urllib.parse.urlencode({'assetclass':'stocks' if symbol=='HOOD' else 'etf','limit':5000,'fromdate':start.isoformat(),'todate':end.isoformat()})
    url=NASDAQ.format(symbol=urllib.parse.quote(symbol),query=query)
    try:
        with urllib.request.urlopen(urllib.request.Request(url,headers=NASDAQ_HEADERS),timeout=25) as x:payload=x.read()
    except Exception:
        command=['curl','-fsSL','--retry','2','--max-time','45']
        for name,value in NASDAQ_HEADERS.items():command+=['-H',f'{name}: {value}']
        payload=subprocess.run(command+[url],check=True,capture_output=True,timeout=60).stdout
    j=json.loads(payload); out={}
    if (j.get('status') or {}).get('rCode')!=200:raise RuntimeError(f'Nasdaq history unavailable for {symbol}')
    for row in ((j.get('data') or {}).get('tradesTable') or {}).get('rows') or []:
        try:out[us_date(row['date'])]=tuple(float(row[k].replace('$','').replace(',','')) for k in ('open','high','low','close'))
        except (KeyError,ValueError,AttributeError):pass
    return out
def yahoo_ohlc(symbol,start):
    """{iso date: (open, high, low, close)}, including today's unfinished session. Yahoo sometimes returns an
    empty bar for a day that did trade, which would silently stretch every 1-day or 5-day change, so
    those days are filled from Nasdaq (CBOE for ^VIX and ^VXN). A missing open is None."""
    a=int(datetime(start.year,start.month,start.day,tzinfo=NEW_YORK).timestamp()); b=int(time.time())+86400
    j=req_json(f'https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol)}?period1={a}&period2={b}&interval=1d&includePrePost=false',timeout=40)
    r=j['chart']['result'][0]; q=r['indicators']['quote'][0]; out={}; empty=set()
    for t,o,h,l,c in zip(r['timestamp'],q['open'],q['high'],q['low'],q['close']):
        day=datetime.fromtimestamp(t,NEW_YORK).date().isoformat()
        if None in (h,l,c):empty.add(day)
        else:out[day]=(float(o) if o else None,float(h),float(l),float(c))
    empty={d for d in empty if d not in out and out and d<max(out)}
    if empty:
        try:
            filled={d:(v,v,v,v) for d,v in cboe_index(symbol[1:])} if symbol[0]=='^' else nasdaq_ohlc(symbol,date.fromisoformat(min(empty))-timedelta(days=7),datetime.now(NEW_YORK).date())
            out.update({d:filled[d] for d in empty if d in filled})
        except Exception as e:print('Could not fill empty Yahoo days for',symbol,e)
        still=sorted(d for d in empty if d not in out)
        print(f'Yahoo had empty days for {symbol}: {sorted(empty)}; still missing: {still}')
    return dict(sorted(out.items()))
def yahoo_bars(symbol):
    return [{'t':d,'c':bar[-1]} for d,bar in yahoo_ohlc(symbol,datetime.now(NEW_YORK).date()-timedelta(days=35)).items()]
def closed_sessions(rows):
    now=datetime.now(NEW_YORK); today=now.date().isoformat(); done=(now.hour,now.minute)>=(16,15)
    return {d:v for d,v in rows.items() if d<today or (d==today and done)}
def volatility_closes(start):
    """{'VIX': {iso date: close}, 'VXN': ...}: Yahoo for the full history, CBOE where it has the day."""
    out={}
    for name in sorted({a['vol'] for a in short_term.ASSETS.values()}):
        rows={d:bar[-1] for d,bar in yahoo_ohlc('^'+name,start).items()}; rows.update(dict(cboe_index(name))); out[name]=closed_sessions(rows)
    return out
def short_term_rows(symbol,start,volatility,macro):
    return short_term.features(closed_sessions(yahoo_ohlc(symbol,start)),volatility[short_term.ASSETS[symbol]['vol']],macro)
def short_term_forecasts(macro,previous):
    # Each ETF stands alone: if one fails, its previous forecast stays and shows its own date.
    out=dict(previous or {}); start=datetime.now(NEW_YORK).date()-timedelta(days=1300)  # three years for the volatility index
    try:saved=loadj(SHORT_MODEL,{})['assets']; volatility=volatility_closes(start)
    except Exception as e:print('Short-term forecasts failed, keeping the previous ones:',repr(e)); return out
    for symbol in short_term.ASSETS:
        try:out[symbol]=short_term.snapshot(symbol,saved[symbol]['model'],saved[symbol]['validation'],short_term_rows(symbol,start,volatility,macro))
        except Exception as e:print(f'Short-term forecast for {symbol} failed, keeping the previous one:',repr(e))
    return out
def alpaca_bars(symbols):
    key=os.getenv('ALPACA_API_KEY','').strip(); sec=os.getenv('ALPACA_API_SECRET','').strip()
    if not key or not sec:return None
    p=urllib.parse.urlencode({'symbols':','.join(symbols),'timeframe':'1Day','limit':'1000','adjustment':'raw','feed':'iex'})
    j=req_json('https://data.alpaca.markets/v2/stocks/bars?'+p,{'APCA-API-KEY-ID':key,'APCA-API-SECRET-KEY':sec,'User-Agent':'correction-index'})
    return {s:[{'t':r['t'],'c':float(r['c'])} for r in rows if r.get('c') is not None] for s,rows in j.get('bars',{}).items()}
def fetch_equities():
    try:
        a=alpaca_bars(SYMBOLS)
        if a and all(len(a.get(s,[]))>=7 for s in SYMBOLS):return a,'Alpaca'
    except Exception as e:print('Alpaca failed:',e)
    out={}
    for s in SYMBOLS:
        try:out[s]=yahoo_bars(s)
        except Exception as e:print('Yahoo failed',s,e);out[s]=[]
    missing=[s for s in SYMBOLS if len(out[s])<7]
    if missing:raise RuntimeError('Incomplete equity data: '+', '.join(missing))
    return out,'Yahoo fallback'
def validate_fred(series):
    today=datetime.now(timezone.utc).date()
    for sid,rows in series.items():
        rows.sort(key=lambda row:row[0])
        if len(rows)<(13 if sid=='CPILFESL' else 1):raise ValueError('Missing observations for '+sid)
        age=(today-date.fromisoformat(rows[-1][0])).days
        # Monthly CPI is dated the 1st and published ~6 weeks later, so the newest print is routinely
        # 70-75 days old just before the next release; EIA publishes daily oil prices once a week and
        # slips around holidays. Allow headroom for both.
        if age<0 or age>MAX_AGE_DAYS.get(sid,10):raise ValueError(f'Stale observations for {sid}: {rows[-1][0]}')
    return series
def fred_api_series(sid,key,start):
    # Official FRED API; only used when the optional FRED_API_KEY secret is set.
    params={'series_id':sid,'api_key':key,'file_type':'json','sort_order':'asc'}
    if start:params['observation_start']=start
    url=FRED_API+'?'+urllib.parse.urlencode(params); err=None
    for attempt in range(3):
        try:
            j=req_json(url,timeout=30)
            return [(o['date'],float(o['value'])) for o in j.get('observations',[]) if o.get('value') not in (None,'','.')]
        except Exception as e:  # never print the URL: it contains the API key
            err=e; time.sleep(3*(attempt+1))
    raise RuntimeError(f'{sid}: {type(err).__name__}: {err}')
def get_text(url,data=None,timeout=40,tries=3):
    headers={'User-Agent':SITE_UA}
    if data is not None:headers['Content-Type']='application/json'
    for attempt in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url,data=data,headers=headers),timeout=timeout) as x:return x.read().decode('utf-8-sig','replace')
        except urllib.error.HTTPError as e:
            if e.code==404 or attempt==tries-1:raise
        except Exception:
            if attempt==tries-1:raise
        time.sleep(4*(attempt+1))
def us_date(text):return datetime.strptime(text.strip(),'%m/%d/%Y').date().isoformat()
def treasury_yields(start):
    # US Treasury daily par yield curve: the original source of FRED's DGS10 / DGS2.
    ten,two=[],[]; this_year=datetime.now(timezone.utc).year
    for year in range(int(start[:4]),this_year+1):
        try:text=get_text(TREASURY_CSV.format(y=year))
        except urllib.error.HTTPError as e:
            if e.code==404 and year==this_year:continue  # no file until the first trading day of January
            raise
        for row in csv.DictReader(io.StringIO(text)):
            for col,out in (('10 Yr',ten),('2 Yr',two)):
                if row.get(col):out.append((us_date(row['Date']),float(row[col])))
    return ten,two
def cboe_index(name):
    return [(us_date(r['DATE']),float(r['CLOSE'])) for r in csv.DictReader(io.StringIO(get_text(CBOE_INDEX.format(name=name)))) if r.get('CLOSE')]
def nyfed_rates(start):
    """Upper bound of the federal funds target range (from Dec 2008) and the effective rate (from Jul 2000)."""
    j=json.loads(get_text(NYFED_EFFR.format(a=start,b=datetime.now(timezone.utc).date().isoformat())))
    pick=lambda field:[(r['effectiveDate'],float(r[field])) for r in j['refRates'] if r.get(field) not in (None,'')]
    return pick('targetRateTo'),pick('percentRate')
def eia_spot(sid):
    # One table row per week: a "2026 Dec-21 to Dec-25" label followed by Mon-Fri cells.
    out=[]; html=get_text(EIA_DAILY.format(sid=sid))
    for year,mon,day,cells in re.findall(r"class='B6'>(?:&nbsp;|\s)*(\d{4}) (\w{3})-\s*(\d+) to [^<]*</td>(.*?)</tr>",html,re.S):
        monday=datetime.strptime(f'{year} {mon} {day}','%Y %b %d').date()
        for i,cell in enumerate(re.findall(r"class='B3'>([^<]*)</td>",cells)):
            try:out.append(((monday+timedelta(days=i)).isoformat(),float(cell.replace(',',''))))
            except ValueError:pass  # holiday / not yet published
    return out
def bls_core_cpi():
    # Keyless BLS access is limited to 25 requests a day per IP and CI runners share IPs, so the last good
    # download is committed to data/core_cpi.json and BLS is only asked once a newer month can be out
    # (month M is dated the 1st; M+1 is released ~70 days later). validate_fred rejects an outdated file.
    cached=[(d,float(v)) for d,v in loadj(CPI_CACHE,[])]
    if cached and (datetime.now(timezone.utc).date()-date.fromisoformat(cached[-1][0])).days<68:return cached
    try:
        out=[]; this_year=datetime.now(timezone.utc).year
        for first in range(CPI_FIRST_YEAR,this_year+1,10):
            body=json.dumps({'seriesid':[CORE_CPI_BLS],'startyear':str(first),'endyear':str(min(first+9,this_year))}).encode()
            j=json.loads(get_text(BLS_API,data=body))
            if j.get('status')!='REQUEST_SUCCEEDED':raise RuntimeError(f"BLS {j.get('status')}: {j.get('message')}")
            for r in j['Results']['series'][0]['data']:
                if re.fullmatch(r'M(0[1-9]|1[0-2])',r['period']) and r['value'] not in ('-',''):out.append((f"{r['year']}-{r['period'][1:]}-01",float(r['value'])))
        out.sort()
        if len(out)<13:raise RuntimeError('BLS returned too few observations')
        CPI_CACHE.write_text('[\n'+',\n'.join(json.dumps(row) for row in out)+'\n]\n'); return out
    except Exception as e:
        if not cached:raise
        print(f'BLS unavailable ({e}); using the saved core CPI series up to {cached[-1][0]}'); return cached
def official_series(start):
    # The agencies FRED itself republishes, read directly; no API key needed.
    ten,two=treasury_yields(start); target,effective=nyfed_rates(start)
    series={'DGS10':ten,'DGS2':two,'VIXCLS':cboe_index('VIX'),'DCOILBRENTEU':eia_spot('RBRTE'),'DCOILWTICO':eia_spot('RWTC'),'DFEDTARU':target,'EFFR':effective,'CPILFESL':bls_core_cpi()}
    return {sid:[row for row in rows if row[0]>=start] for sid,rows in series.items()}
def fetch_macro(start=None):
    """Return ({FRED series id: [(date, value), ...]}, source label)."""
    if start is None:start=(datetime.now(timezone.utc).date()-timedelta(days=800)).isoformat()
    key=os.getenv('FRED_API_KEY','').strip()
    if key:
        try:return validate_fred({sid:fred_api_series(sid,key,start) for sid in [*FRED_IDS.values(),'EFFR']}),'FRED'
        except Exception as e:print('FRED API failed, using the original sources instead:',e)
    return validate_fred(official_series(start)),'美国财政部 / 纽约联储 / EIA / BLS / CBOE'
def last(rows):return rows[-1]['c'] if rows else None
def pct(rows,d=1):
    if len(rows)<d+1:return None
    a,b=rows[-d-1]['c'],rows[-1]['c'];return (b/a-1)*100 if a else None
def fp(x):return '—' if x is None else f'{x:+.2f}%'
def fn(x,n=2,p='',s=''):return '—' if x is None else f'{p}{x:.{n}f}{s}'
def loadj(p,d):
    try:return json.loads(p.read_text())
    except:return d
def cpi_yoy(rows):
    # Match the same calendar month a year earlier instead of counting 12 rows back: BLS never published
    # October 2025, so counting rows compared 13 months. A month without a base is skipped (BLS gives no
    # 12-month change for it either) and the previous reading carries over.
    by_month=dict(rows); out=[]
    for d,v in rows:
        base=by_month.get(f'{int(d[:4])-1}{d[4:]}')
        if base:out.append((d,(v/base-1)*100))
    return out
def core_cpi_yoy(series):return cpi_yoy(series['CPILFESL'])[-1][1]

def build(eq,m,overrides):
    r=lambda s,d:pct(eq.get(s,[]),d)
    h5,q5=r('HOOD',5),r('QQQ',5); rel=(h5-q5) if h5 is not None and q5 is not None else 0
    hood=clamp(lin(-(h5 or 0),0,12,4,10)); hoodqqq=clamp(lin(-rel,0,10,3.5,10))
    diffs=[x-q5 for x in [r('ARKK',5),r('SMH',5),r('XBI',5)] if x is not None and q5 is not None]; hb=statistics.mean(diffs) if diffs else 0
    arkk=clamp(lin(-hb,0,8,3,10))
    b=[]; spy5=r('SPY',5); rsp5=r('RSP',5); iwm5=r('IWM',5)
    if rsp5 is not None and spy5 is not None:b.append(rsp5-spy5)
    if iwm5 is not None and q5 is not None:b.append(iwm5-q5)
    br=statistics.mean(b) if b else 0; breadth=clamp(lin(-br,0,6,3,10))
    vix=m.get('VIX')
    if vix is None:vixs=5
    elif vix<14:vixs=9.5
    elif vix<16:vixs=9
    elif vix<18:vixs=8
    elif vix<22:vixs=6
    elif vix<28:vixs=4
    else:vixs=3
    oil=max([x for x in [m.get('BRENT'),m.get('WTI')] if x is not None],default=None); oils=5 if oil is None else clamp(lin(oil,70,110,2,10))
    ten,two,fed,core=m.get('DGS10'),m.get('DGS2'),m.get('FED'),m.get('CORE_CPI_YOY')
    tens=5 if ten is None else clamp(lin(ten,4.0,5.10,2.5,10)); twos=5 if two is None else clamp(lin(two,3.5,5.0,2.5,10))
    gap=(two-fed) if two is not None and fed is not None else None; feds=5 if gap is None else clamp(lin(gap,-.75,.75,3,10)); cpis=5 if core is None else clamp(lin(core,2,4,2.5,10))
    rets=[r(s,1) for s in ['QQQ','IWM','ARKK','XBI']]; rets=[x for x in rets if x is not None]; avg=statistics.mean(rets) if rets else 0; risk=clamp(lin(-avg,0,3.5,3,10))
    base={'hood':(hood,f'HOOD 5D {fp(h5)}','euphoria后的5日回撤'),'hoodqqq':(hoodqqq,f'5D相对 {fp(rel)}','HOOD相对QQQ越弱，风险越高'),'arkk':(arkk,f'高beta相对 {fp(hb)}','ARKK/SMH/XBI相对QQQ'),'breadth':(breadth,f'breadth相对 {fp(br)}','RSP/SPY + IWM/QQQ代理'),'vix':(vixs,fn(vix),'低VIX与高宏观风险并存=complacency'),'oil':(oils,f"Brent {fn(m.get('BRENT'),2,'$')} / WTI {fn(m.get('WTI'),2,'$')}",'高油价增加通胀压力'),'teny':(tens,fn(ten,3,s='%'),'5%附近为关键阈值'),'twoy':(twos,fn(two,3,s='%'),'短端反映政策路径'),'fed':(feds,'—' if gap is None else f'2Y-Fed {gap:+.2f}pp','2Y与政策上限差作为代理'),'cpi':(cpis,fn(core,2,s='% YoY'),'核心CPI同比压力代理'),'riskoff':(risk,f'1D basket {fp(avg)}','QQQ/IWM/ARKK/XBI平均')}
    manual=(overrides or {}).get('signals',{}); out=[]
    for sid,(score,raw,note) in base.items():
        if sid in manual and isinstance(manual[sid],(int,float)):score=clamp(manual[sid]);note+=' · 手动覆盖'
        out.append({'id':sid,'score':round(score,2),'raw_display':raw,'note':note,'weight':WEIGHTS[sid]})
    return out

def main():
    DATA.mkdir(exist_ok=True); eq,provider=fetch_equities(); fred,macro_source=fetch_macro()
    m={k:fred[sid][-1][1] for k,sid in FRED_IDS.items() if k!='CORE_CPI'}
    m['CORE_CPI_YOY']=core_cpi_yoy(fred)
    short=short_term_forecasts(fred,loadj(LATEST,{}).get('forecasts'))
    signals=build(eq,m,loadj(OVERRIDES,{'signals':{}})); total=sum(s['score']*s['weight'] for s in signals)/100
    sub=lambda ids:sum(s['score']*s['weight'] for s in signals if s['id'] in ids)/sum(s['weight'] for s in signals if s['id'] in ids)
    now=datetime.now(timezone.utc); syd=now.astimezone(ZoneInfo('Australia/Sydney')); market={}
    for s in SYMBOLS:
        rows=eq.get(s,[]); market[s]={'display':f"{last(rows):.2f} ({fp(pct(rows,1))})" if last(rows) is not None else '—'}
    for key,display in {'VIX':fn(m['VIX']),'DGS10':fn(m['DGS10'],3,s='%'),'DGS2':fn(m['DGS2'],3,s='%'),'BRENT':fn(m['BRENT'],2,'$'),'WTI':fn(m['WTI'],2,'$')}.items():
        observed=fred[FRED_IDS[key]][-1][0]
        market[key]={'display':f'{display} ({observed})','asof':observed}
    payload={'version':2,'updated_at':now.isoformat(),'updated_at_display':syd.strftime('%Y-%m-%d %H:%M Sydney'),'freshness':'自动更新' if provider=='Alpaca' else '自动更新 · 后备行情','provider_note':f'股票/ETF: {provider}；宏观: {macro_source}（括号内为数据日期）。GitHub Action 每小时重算。','score':round(total,2),'macro_score':round(sub(MACRO_IDS),2),'spec_score':round(sub(SPEC_IDS),2),'forecasts':short,'signals':signals,'market':market}
    LATEST.write_text(json.dumps(payload,ensure_ascii=False,indent=2)); hist=loadj(HISTORY,[]); hist.append({'updated_at':now.isoformat(),'score':payload['score'],'macro_score':payload['macro_score'],'spec_score':payload['spec_score'],'short_probability':{k:v['probability'] for k,v in short.items()},'volatility_index':{k:v['volatility']['index'] for k,v in short.items() if 'volatility' in v}}); HISTORY.write_text(json.dumps(hist[-1000:],ensure_ascii=False,indent=2)); print(json.dumps({'score':payload['score'],'short_term':{k:[v['asof'],v['probability'],v.get('volatility',{}).get('index'),v.get('trend',{}).get('state')] for k,v in short.items()},'provider':provider,'updated':payload['updated_at_display']},ensure_ascii=False))
if __name__=='__main__':main()
