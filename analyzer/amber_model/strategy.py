"""Amber Aggressive: research-derived direction forecasts, EV and half-Kelly.
No ES, no individual stops, no order placement. Completed daily bars only."""
import numpy as np
import pandas as pd
from threadpoolctl import threadpool_limits
from . import roll,theil_sen,logistic,expected_value,adaptive,parkinson,kelly
H=np.arange(1,7)
# WIG20 uses the shared Premium constituent list and Yahoo daily closes.
def wig20_basket(histories,member_count=20):
    """Equal-weight adjusted-close return proxy, not the official index."""
    prices=pd.DataFrame({symbol:frame.Close for symbol,frame in histories.items()}).sort_index()
    min_coverage=int(np.ceil(member_count*.8))
    prices=prices.loc[prices.notna().sum(axis=1)>=min_coverage]
    returns=prices.pct_change(fill_method=None)
    daily=returns.mean(axis=1).where(returns.notna().sum(axis=1)>=min_coverage)
    missing=np.flatnonzero(daily.isna().to_numpy())
    first=int(missing[-1])+1 if len(missing) else 0
    daily=daily.iloc[first:]
    if len(daily)<360:raise ValueError("Insufficient WIG20 basket history with at least 80% coverage.")
    return pd.DataFrame({"Close":100*(1+daily).cumprod()})

def prepare(index,histories):
    dates=index.index; names=list(histories); n=len(dates); ns=len(names)
    ix=np.log(index.Close).to_numpy()[:,None]; islope,_=theil_sen.trend(ix,63)
    ixvol=pd.Series(ix[:,0]).diff().rolling(21).std().to_numpy()
    ixslow=pd.Series(ix[:,0]).diff().rolling(126).std().to_numpy()
    ixmom=pd.Series(ix[:,0]).diff(21).to_numpy()[:,None]
    F=np.full((n,ns,9),np.nan,dtype=np.float32); y=np.full((n,ns,6),np.nan,dtype=np.float32)
    fields={key:np.full((n,ns),np.nan,dtype=np.float32) for key in ("slope","park","adv","proxy","c")}
    # Keep peak RSS bounded on the existing small Render instance.
    for j in range(0,ns,25):
        sub=names[j:j+25]; sl=slice(j,j+len(sub))
        b={c:pd.DataFrame({s:histories[s][c].reindex(dates) for s in sub},index=dates) for c in ["Open","High","Low","Close","Volume"]}
        lc=np.log(b['Close']); a=lc.to_numpy()
        slope,z=theil_sen.trend(a,21)
        park=parkinson.volatility(b['High'],b['Low']).to_numpy(); v=np.maximum(park,.001)
        adv=(b['Close']*b['Volume']).rolling(20).mean().to_numpy()
        volume=(b['Volume']/b['Volume'].rolling(20).mean()).to_numpy()
        mom5=lc.diff(5).to_numpy();mom21=lc.diff(21).to_numpy();relative=mom21-ixmom
        gap=(np.log(b['Open'])-lc.shift(1)).to_numpy()
        proxy=np.clip(np.nan_to_num(roll.spread(b['Close']).to_numpy(),nan=.001),.0002,.005)
        iv=np.broadcast_to(islope/ixvol[:,None],a.shape)
        F[:,sl,:]=np.stack([slope/v,z,mom5/v/np.sqrt(5),mom21/v/np.sqrt(21),relative/v/np.sqrt(21),np.log(v),np.log(np.maximum(volume,.01)),gap/v,iv],axis=-1).clip(-12,12)
        o=b['Open'].to_numpy();c=b['Close'].to_numpy()
        for k in H:y[:-k,sl,k-1]=c[k:]/o[1:len(c)-k+1]-1
        for key,value in (("slope",slope),("park",park),("adv",adv),("proxy",proxy),("c",c)):fields[key][:,sl]=value
    return dict(f=F,y=y,islope=islope,ixvol=ixvol,ixslow=ixslow,**fields)

def fit(d,t):
    train=np.arange(max(63,t-252),t-6+1,3)
    F=d['f']; xx=F[train].reshape(-1,F.shape[-1]); yy=d['y'][train].reshape(-1,6)
    vol=d['park'][train].ravel()
    valid=np.isfinite(xx).all(1)&np.isfinite(yy).all(1)&np.isfinite(vol)&(vol>0)
    xx=xx[valid]; yy=yy[valid]; vol=vol[valid]
    if len(xx)<250:raise ValueError("Insufficient completed training observations.")
    models=[]; m=np.empty((6,3))
    for k in H:
        target=yy[:,k-1]>0
        if not target.any() or target.all():raise ValueError("Insufficient directional training examples.")
        models.append(logistic.Probability().fit(xx,target))
        scaled=yy[:,k-1]/(vol*np.sqrt(k))
        m[k-1]=[target.mean(),np.clip(scaled[target],0,6).mean(),np.clip(-scaled[~target],0,6).mean()]
    return models,m
def predict(d,t,models):
    x=d['f'][t]; good=np.isfinite(x).all(1); p=np.full((len(x),6),np.nan)
    if good.any():
        for k,model in enumerate(models):p[good,k]=model.predict(x[good])
    return p
def score(d,t,p,m,threshold,market):
    slope=d['slope'][t]; iv=d['ixvol'][t]; idxs=d['islope'][t,0]
    ms=0 if abs(idxs)/iv<.10 else int(np.sign(idxs))
    side=np.sign(slope);vol=np.maximum(d['park'][t],.001)
    # USD model thresholds translated to conservative round PLN equivalents.
    minimum_adv=20_000_000 if market=="wig20" else 5_000_000
    minimum_price=20 if market=="wig20" else 5
    valid=np.isfinite(p).all(1)&np.isfinite(slope)&np.isfinite(vol)&(d['adv'][t]>=minimum_adv)&(abs(slope)/vol>=.05)&((ms==0)|(ms==side))
    valid &= np.isfinite(d['c'][t]) & (d['c'][t]>=minimum_price)
    probability=np.where(side[:,None]>0,p,1-p)
    w=vol[:,None]*np.sqrt(H)*np.where(side[:,None]>0,m[:,1],m[:,2])
    l=vol[:,None]*np.sqrt(H)*np.where(side[:,None]>0,m[:,2],m[:,1])
    cost=.001+d['proxy'][t,:,None]+(side[:,None]<0)*.03*H/252
    ev=expected_value.expected_value(probability,w,l,cost)
    ranks=np.where(valid[:,None]&np.isfinite(ev),ev,-np.inf)
    k=ranks.argmax(1); best=ranks[np.arange(len(k)),k]
    qualifies=valid&(best>threshold); accept=qualifies.sum()/max(1,valid.sum())
    selected=np.argsort(-best,kind='stable')[:6];selected=selected[qualifies[selected]]
    weights=kelly.fraction(ev[selected,k[selected]],vol[selected]**2*(k[selected]+1))
    notional=400_000 if market=="wig20" else 100_000
    weights=np.minimum(weights,.001*d['adv'][t,selected]/notional)
    return dict(side=side,probability=probability,ev=ev,k=k,selected=selected,weights=weights,valid=valid,accept=accept,ms=ms,cost=cost)
def scan(index,histories,market,progress=lambda n:None):
    if len(index)<360 or len(histories)<8:raise ValueError("Insufficient history for Amber.")
    with threadpool_limits(limits=1):
        d=prepare(index,histories);t=len(index)-1
        tau=0.; models=None
        # Deterministic reconstruction of adaptive state: complete 6-session
        # archived cycles, starting after 260 sessions. Latest scan is a fresh fit.
        blocks=list(range(260,t,6))
        for n,i in enumerate(blocks):
            if n%4==0: models,m=fit(d,i)
            s=score(d,i,predict(d,i,models),m,tau,market)
            tau=adaptive.update(tau,s['accept'])
            if n%8==0:progress(n+1)
        models,m=fit(d,t);s=score(d,t,predict(d,t,models),m,tau,market)
        picks=[];watchlist=[];symbols=list(histories)
        def row(j,k,weight,signal,reason):
            return dict(symbol=symbols[j],direction="bullish" if s['side'][j]>0 else "bearish",sessions=k+1,
                probability=round(float(s['probability'][j,k])*100,2),expectedValue=round(float(s['ev'][j,k])*100,3),
                modelWeight=float(np.floor(float(weight)*100000)/1000),lastClose=float(d['c'][t,j]),trend=round(float(np.expm1(d['slope'][t,j])*100),4),
                signal=signal,reason=reason,
                horizons=[dict(sessions=h+1,score=round(float(s['probability'][j,h])*100,2),ev=round(float(s['ev'][j,h])*100,3)) for h in range(6)])
        active=set()
        for j,weight in zip(s['selected'],s['weights']):
            if weight<=1e-8:continue
            k=int(s['k'][j]);active.add(j)
            picks.append(row(j,k,weight,"entry","Passed market, liquidity and adaptive EV filters"))
        usable=np.isfinite(s['ev']).all(1)&np.isfinite(s['probability']).all(1)&np.isfinite(d['c'][t])&np.isfinite(d['slope'][t])&(s['side']!=0)
        best_h=np.where(np.isfinite(s['ev']),s['ev'],-np.inf).argmax(1)
        candidates=sorted((j for j in range(len(symbols)) if usable[j] and j not in active),
                          key=lambda j:(not bool(s['valid'][j]),-float(s['ev'][j,best_h[j]])))
        for j in candidates[:max(0,6-len(picks))]:
            k=int(best_h[j])
            reason=("EV below adaptive entry threshold" if s['ev'][j,k]<=tau else "Not allocated to the model portfolio") if s['valid'][j] else "Market direction, trend or liquidity filter not passed"
            watchlist.append(row(j,k,0,"watch",reason))
        return dict(picks=picks,watchlist=watchlist,eligible=int(s['valid'].sum()),marketDirection={-1:"bearish",0:"neutral",1:"bullish"}[s['ms']],
            threshold=round(float(tau)*100,4),exposure=round(sum(x['modelWeight'] for x in picks),3),portfolioStop=3,
            currency="PLN" if market=="wig20" else "USD",referenceCapital=400000 if market=="wig20" else 100000)
