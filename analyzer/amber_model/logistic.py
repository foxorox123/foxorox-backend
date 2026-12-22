import numpy as np
from sklearn.linear_model import LogisticRegression
from sklearn.preprocessing import StandardScaler
class Probability:
    def fit(self,x,y):
        self.scaler=StandardScaler().fit(x)
        self.model=LogisticRegression(C=.5,max_iter=150).fit(self.scaler.transform(x),y)
        return self
    def predict(self,x):
        return self.model.predict_proba(self.scaler.transform(x))[:,1]
