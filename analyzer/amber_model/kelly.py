import numpy as np
def fraction(mu,variance,cap=1/6):
    return np.clip(.5*mu/np.maximum(variance,1e-8),0,cap)
