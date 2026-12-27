"""Generic adaptive calibration and curve reconstruction, independent of HA."""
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

def midpoint(left, right):
    """Interior midpoint on the 0.5 percentage-point grid, or None."""
    a, b = round(left * 2), round(right * 2)
    if b - a < 2:
        return None
    return ((a + b) // 2) / 2


def assess_probe(left, probe, right, error_w):
    """Compare a measured interior point to its endpoint interpolation.

    The local spread allowance is a conservative variability heuristic, not
    a calibrated measurement uncertainty or proof of error between samples.
    """
    weight = (probe["target"] - left["target"]) / (right["target"] - left["target"])
    expected = (1 - weight) * left["normalized_w"] + weight * right["normalized_w"]
    residual = abs(probe["normalized_w"] - expected)
    noise = (probe["spread_w"] + (1 - weight) * left["spread_w"]
             + weight * right["spread_w"]) / 2
    tolerance = max(error_w, noise)
    return dict(interval=[left["target"], right["target"]],
                interpolated_w=expected, residual_w=residual,
                requested_error_w=error_w, variability_allowance_w=noise,
                effective_error_w=tolerance, exceeds_tolerance=residual > tolerance,
                noise_limited=noise > error_w)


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
