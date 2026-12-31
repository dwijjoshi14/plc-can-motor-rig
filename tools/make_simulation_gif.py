#!/usr/bin/env python3
"""Regenerate the animated simulation figure from the committed run data."""
import pathlib
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.animation import FuncAnimation, PillowWriter
ROOT=pathlib.Path(__file__).resolve().parent.parent
plt.rcParams.update({"figure.facecolor":"#111318","axes.facecolor":"#111318","text.color":"#f2f2f2","axes.edgecolor":"#555","axes.labelcolor":"#f2f2f2","xtick.color":"#bbb","ytick.color":"#bbb","font.size":10})
RED="#e63946"; TEAL="#2ec4b6"; AMBER="#f4a261"; SKY="#6cb4ee"
def save(fig,update,frames,out,fps=12):
    anim=FuncAnimation(fig,update,frames=frames,interval=1000//fps)
    out.parent.mkdir(parents=True,exist_ok=True)
    anim.save(out,writer=PillowWriter(fps=fps)); print("wrote",out)
def idx(n,frames): return max(2,int(n*(frames+1)/FRAMES))
FRAMES=44

import json
d=json.loads((ROOT/"demo/data/session.json").read_text())
cols=d["sample_columns"]; s=d["samples"]
t=[r[0]/1000 for r in s]; rpm=[r[cols.index("rpm")] for r in s]; cur=[r[cols.index("current_a")] for r in s]
fig,(a1,a2)=plt.subplots(2,1,sharex=True,figsize=(8,3.8))
fig.suptitle("CAN rig simulation session: drive speed and current (250 kbit/s bus)")
for ax in (a1,a2): ax.grid(alpha=.25)
a1.set(ylabel="speed (rpm)",xlim=(0,max(t)),ylim=(min(rpm)-40,max(rpm)+40))
a2.set(xlabel="session time (s)",ylabel="current (A)",ylim=(0,max(cur)*1.2+0.1))
l1,=a1.plot([],[],color=RED,lw=2); l2,=a2.plot([],[],color=TEAL,lw=2)
def update(f):
    i=idx(len(t),f); l1.set_data(t[:i],rpm[:i]); l2.set_data(t[:i],cur[:i]); return l1,l2
save(fig,update,FRAMES,ROOT/"docs/simulation.gif")
