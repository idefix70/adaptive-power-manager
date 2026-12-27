"""Generic adaptive calibration and curve reconstruction, independent of HA."""
import math
from statistics import median

COARSE = tuple(range(0, 101, 5))

def summarize(rows, target):
    """Keep actual raw readings; normalized W is an approximate ohmic correction."""
    return dict(target=target, count=len(rows), started=rows[0]["t"], ended=rows[-1]["t"],
                power_w=median(x["wp"] for x in rows),
                normalized_w=median(x["wp"]*(230/x["vp"])**2 for x in rows),
                spread_w=max(x["wp"]*(230/x["vp"])**2 for x in rows)-
                         min(x["wp"]*(230/x["vp"])**2 for x in rows),
                current_a=median(x["ap"] for x in rows), voltage_v=median(x["vp"] for x in rows),
                readback=median(x["ilp"] for x in rows),
                temp_bottom=median(x["bottom"] for x in rows),
                temp_top=median(x["top"] for x in rows))

def stable(rows, duration, min_count, tolerance):
    if len(rows) < min_count or rows[-1]["t"]-rows[0]["t"] < duration:
        return False
    power = [x["wp"]*(230/x["vp"])**2 for x in rows]
    half = len(power)//2
    return (max(power)-min(power) <= tolerance and
            abs(median(power[:half])-median(power[half:])) <= tolerance/3 and
            max(x["ap"] for x in rows)-min(x["ap"] for x in rows) <= .15 and
            max(x["ilp"] for x in rows)-min(x["ilp"] for x in rows) <= .02)

def refine(points, spacing, budget, min_error):
    """Rank observed curvature, onset, plateau boundary and steep intervals.
    No fixed hardware-specific range. Unsampled structure cannot be guaranteed."""
    pts = sorted(points, key=lambda x:x["target"])
    if len(pts) < 3 or budget <= 0:
        return []
    x = [p["target"] for p in pts]
    y = [p["normalized_w"] for p in pts]
    span = max(y)-min(y)
    if span <= min_error:
        return []
    dy = [y[i+1]-y[i] for i in range(len(x)-1)]
    slope = [d/(x[i+1]-x[i]) for i,d in enumerate(dy)]
    noise = max(min_error, median(p["spread_w"] for p in pts)*1.5)
    typical = span/100
    scores = {}
    for i, d in enumerate(dy):
        width = x[i+1]-x[i]
        if width <= spacing + 1e-8:
            continue
        neighbor = [slope[j] for j in (i-1,i+1) if 0<=j<len(slope)]
        curvature = max((abs(slope[i]-s)*width/2 for s in neighbor),default=0)
        boundary = any((abs(slope[i]) <= max(typical*.15,noise/width)) != (abs(s)<=max(typical*.15,noise/width))
                       for s in neighbor) if neighbor else False
        onset = i > 0 and min(y[i],y[i+1]) <= noise < max(y[i],y[i+1])
        steep = abs(slope[i]) > 1.8*typical and abs(d) > 3*noise
        reversal = d < -noise
        if not (curvature>noise or onset or boundary or steep or reversal):
            continue
        score = max(curvature/noise, abs(d)/max(noise,1)*.15,
                    3 if onset or boundary else 0, 4 if reversal else 0)
        first = math.floor(x[i]/spacing)+1
        last = math.ceil(x[i+1]/spacing)
        for j in range(first,last):
            pos = round(j*spacing,2)
            if x[i]+1e-8 < pos < x[i+1]-1e-8:
                # Favor midpoint if the budget cannot cover the full interval.
                scores[pos] = max(scores.get(pos,0),score+0.1*(1-abs(pos-(x[i]+x[i+1])/2)/width))
    return sorted(sorted(scores,key=lambda a:(-scores[a],a))[:budget])

def make_curve(points, min_error):
    pts = sorted(points,key=lambda x:x["target"])
    if not set(COARSE).issubset({p["target"] for p in pts}):
        raise ValueError("Grobkalibrierung unvollständig")
    ys = [max(0,p["normalized_w"]) for p in pts]
    if max(ys)-min(ys) < max(10,min_error*3):
        raise ValueError("Kein auswertbarer Leistungsanstieg")
    for a,b,pa,pb in zip(ys,ys[1:],pts,pts[1:]):
        if a-b > max(min_error*3, pa["spread_w"]+pb["spread_w"]):
            raise ValueError("Nichtmonotoner Verlauf: Wiederholung/Prüfung nötig")
    # Weighted pool-adjacent-violators for small noisy reversals only.
    groups=[]
    for i,(p,y) in enumerate(zip(pts,ys)):
        w=max(1,p["count"])
        groups.append([i,i,w,y*w])
        while len(groups)>1 and groups[-2][3]/groups[-2][2] > groups[-1][3]/groups[-1][2]:
            b=groups.pop(); a=groups.pop()
            groups.append([a[0],b[1],a[2]+b[2],a[3]+b[3]])
    fitted=[0.0]*len(pts)
    for start,end,w,total in groups:
        for i in range(start,end+1): fitted[i]=total/w
    return [{"slp":p["target"],"ilp":p["readback"],"wp_230v":round(y,3),
             "measured_w":p["power_w"],"voltage_v":p["voltage_v"]}
            for p,y in zip(pts,fitted)]
