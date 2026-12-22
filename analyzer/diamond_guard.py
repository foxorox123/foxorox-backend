"""Diamond market reversal filter (backtested six-session entry guard)."""
import numpy as np
from scipy.stats import theilslopes
from diamond import clean, regime

def market_filters(history):
    bars=clean(history)
    original=regime(bars)
    c=np.log(bars.Close.to_numpy())
    sigma=np.std(np.diff(c[-61:]),ddof=1)
    if not np.isfinite(sigma) or sigma<=0:
        return {**original,'momentum':0.,'atr_ratio':0.,'ts5':0.,'ts10':0.,'momentum_block':False,'atr_block':False,'ts_block':False}
    r2=c[-1]-c[-3];r5=c[-1]-c[-6]
    ts5=float(theilslopes(c[-5:]).slope);ts10=float(theilslopes(c[-10:]).slope)
    momentum=.5*r2/(sigma*np.sqrt(2))+.3*r5/(sigma*np.sqrt(5))+.2*ts5*np.sqrt(5)/sigma
    h,l,cl=(bars[k].to_numpy() for k in ['High','Low','Close'])
    tr=np.maximum.reduce([h[1:]-l[1:],abs(h[1:]-cl[:-1]),abs(l[1:]-cl[:-1])])
    atr=float(np.mean(tr[:14]))
    for x in tr[14:]: atr=(13*atr+x)/14
    atr_ratio=(cl[-1]-cl[-3])/atr if atr>0 else 0
    side={'long':1,'short':-1,'neutral':0}[original['direction']]
    return {**original,'momentum':float(momentum),'atr_ratio':float(atr_ratio),
            'ts5':ts5,'ts10':ts10,
            'momentum_block':bool(side*momentum<-.8),
            'atr_block':bool(side*atr_ratio<-1.5),
            'ts_block':bool(side*ts5<0 and side*ts10<0)}

def filtered_regime(history,variant='momentum_atr_ts'):
    info=market_filters(history)
    blocked=blocked_by(info,variant)
    return {**info,'original_direction':info['direction'],'direction':'neutral' if blocked else info['direction']}

def blocked_by(info,variant):
    if variant=='original': return False
    if variant=='momentum': return info['momentum_block']
    if variant=='momentum_atr': return info['momentum_block'] or info['atr_block']
    if variant in ('momentum_atr_ts','monitor'): return info['momentum_block'] or info['atr_block'] or info['ts_block']
    raise ValueError(f'Unknown variant: {variant}')
