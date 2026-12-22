import numpy as np
import pandas as pd
def spread(close, window=21):
    """Daily relative Roll proxy. Nonnegative covariance means unavailable."""
    dp=close.diff()
    cov=dp.rolling(window).cov(dp.shift(1))
    return (2*np.sqrt((-cov).where(cov<0))/close).clip(upper=.02)
