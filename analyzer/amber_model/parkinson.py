import numpy as np
def volatility(high,low,n=21):
    return np.sqrt(np.log(high/low).pow(2).rolling(n).mean()/(4*np.log(2)))
