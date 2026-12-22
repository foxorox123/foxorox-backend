def update(tau, acceptance, target=.2, eta=.002):
    return max(0.,min(.02,tau+eta*(acceptance-target)))
