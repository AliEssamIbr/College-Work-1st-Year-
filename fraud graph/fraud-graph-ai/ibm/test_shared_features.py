import sys; import os; sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import numpy as np
from ibm_pipeline import shared_partner_stats
rng=np.random.default_rng(0)
# brute force check on a random graph
n=300; E=set()
while len(E)<1500:
    a,b=rng.integers(0,n,2)
    if a!=b: E.add((int(a),int(b)))
E=sorted(E); u=np.array([e[0] for e in E]); v=np.array([e[1] for e in E])
for cap in (30,5):
    best,cnt=shared_partner_stats(u,v,n,cap=cap,chunk=64)
    pop=np.bincount(v,minlength=n); out=[set() for _ in range(n)]
    for a,b in E:
        if pop[b]<=cap: out[a].add(b)
    eb=np.array([max([len(out[i]&out[j]) for j in range(n) if j!=i] or [0]) if len(out[i])>=2 else 0 for i in range(n)])
    ec=np.array([sum(len(out[i]&out[j])>=2 for j in range(n) if j!=i) if len(out[i])>=2 else 0 for i in range(n)])
    assert (best==eb).all() and (cnt==ec).all(), cap
print("brute-force match ok")
# K_{4,5} bipartite ring hidden among noise
u2=[];v2=[]
src=list(range(1000,1004)); dst=list(range(2000,2005))
for a in src:
    for b in dst: u2.append(a);v2.append(b)
noise=rng.integers(0,3000,(4000,2)); noise=noise[noise[:,0]!=noise[:,1]]
u2=np.concatenate([u2,noise[:,0]]); v2=np.concatenate([v2,noise[:,1]])
k=np.unique(u2*3000+v2); u2,v2=k//3000,k%3000
so,sn=shared_partner_stats(u2,v2,3000); si,sin_=shared_partner_stats(v2,u2,3000)
print("senders: shared_out_max",so[1000:1004],"n",sn[1000:1004])
print("receivers: shared_in_max",si[2000:2005],"n",sin_[2000:2005])
print("noise 99th pct shared_out_max",np.percentile(so,99),"mean",so.mean())
