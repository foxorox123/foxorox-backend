import numpy as np
from numpy.lib.stride_tricks import sliding_window_view
def trend(log_price, n=21):
    """Time-series Theil-Sen slope and residual z at the most recent point."""
    a=np.asarray(log_price,float)
    w=sliding_window_view(a,n,axis=0)
    i,j=np.triu_indices(n,1)
    slope=np.full(a.shape,np.nan); z=slope.copy()
    # chunk dates to limit memory
    for start in range(0,len(w),24):
        b=w[start:start+24]
        s=np.median((b[...,j]-b[...,i])/(j-i),axis=-1)
        res=b-s[...,None]*np.arange(n)
        std=res.std(axis=-1,ddof=1)
        r=(res[...,-1]-res.mean(axis=-1))/np.where(std>1e-10,std,np.nan)
        sl=slice(n-1+start,n-1+start+len(b))
        slope[sl]=s;z[sl]=r
    return slope,z
def hedge(x,y):
    i,j=np.triu_indices(len(x),1)
    dx=x[j]-x[i]
    ok=np.abs(dx)>1e-12
    return np.median((y[j]-y[i])[ok]/dx[ok]) if ok.any() else np.nan
