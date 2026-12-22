"""Replay a bounded pair of probes. Only wholly contained work units count in overlaps."""
from statistics import median
import re
from math import isfinite

from .coexistence import _bounds
from ..reporting.replication import distribution
from ..android.accounting import delta

MIB=1 << 20
ROLES=("host","guest")


def _uint(n):
    return type(n) is int and 0<=n<2**64


def evaluate(reply, spec, state, pid):
    """Advance the role's allocation lifecycle only after validating the entire receipt."""
    op=spec["op"]
    cpu,a,b=(spec[k] for k in ("cpu","a","b"))
    if (not all(_uint(spec[k]) and _uint(reply[k]) for k in ("id","cpu","a","b"))
            or cpu>7 or not 0 < spec["id"] <= 4096):
        raise ValueError("invalid request fields")
    if any(reply.get(k)!=spec[k] for k in ("id","op","cpu","a","b")):
        raise ValueError("foreign request")
    ticks=reply["ticks"]
    if (not isinstance(ticks,list) or len(ticks)<2 or not all(map(_uint,ticks))
            or any(r<=l for l,r in zip(ticks,ticks[1:])) or not _uint(reply["cpu_ns"])
            or len(reply["faults"])!=2 or not all(map(_uint,reply["faults"]))
            or len(reply["rss_kib"])!=2 or any(type(x)is not int or x < -1 for x in reply["rss_kib"])
            or type(reply["wait_ns"]) is not int or reply["wait_ns"]< -1):
        raise ValueError("invalid sample or counter")
    mib=state.get("mib",0)
    dirty=state.get("dirty",False)
    dropped=state.get("dropped",False)
    per_mib=sum(1+i%251 for i in range(256))
    count,work,check,unit=1,0,0,"event"
    next_state=dict(state)
    extras={}
    if op=="map" and not mib and 2<=a<=128 and a%2==0 and b in (0,1,2,3):
        next_state=dict(mib=a,policy=b)
        work,unit=a*MIB,"bytes"
    elif op in ("touch","refault") and mib and (op=="refault")==dropped:
        next_state.update(dirty=True,dropped=False,prepared=False)
        count=mib//2 if dropped else mib
        work,check,unit=count*256,mib*per_mib,"pages"
    elif op=="repeat" and 0<mib<=64 and dirty and not dropped and 1<=a<=1024:
        count,work,check,unit=a,a*mib*256,mib*per_mib,"page_visits"
    elif op=="drop" and mib and dirty and not dropped and state["policy"]<2:
        work,unit=mib*MIB//2,"bytes"
        next_state["dropped"]=True
    elif op=="release" and mib:
        work,unit=mib*MIB,"bytes"
        next_state={}
    elif op=="copy" and mib and dirty and not dropped and 1<=a<=4096:
        count,work,check,unit=a,a*MIB,mib//2*per_mib,"bytes"
    elif op=="chain" and 0<mib<=32 and dirty and not dropped and 1<=a<=32:
        nodes=mib*MIB//64
        count,work,check,unit=nodes*a//8192,nodes*a,nodes*(nodes-1)*8,"access"
        next_state["dirty"]=False
    elif op=="sync" and state.get("policy")==3:
        next_state["synced"]=True
    elif op=="read" and state.get("synced") and mib==16 and dirty and 0<a<=4096 and b in (0,1):
        count,work,unit=a,a*(1 if b else 32),"reads"
        pos=83
        for _ in range(work):
            pos=(pos*1664525+1013904223) % 4096
            check+=1+(pos%256)%251
    elif op=="prepare" and 0<mib<=32 and dirty and not dropped:
        nodes=mib*MIB//64
        work,count,check,unit=nodes,nodes//8192,nodes*(nodes-1)*8,"access"
        next_state.update(prepared=True,dirty=False)
    elif op=="walk" and state.get("prepared") and 1<=a<=32:
        nodes=mib*MIB//64
        count,work,check,unit=nodes*a//8192,nodes*a,nodes*(nodes-1)*8,"access"
    elif op=="integer":
        count,work,check,unit=256,33554432,1876142836090308924,"iterations"
    elif op in ("private","shared") and dirty and state["policy"]>=2:
        count,work,check,unit=mib,mib*256,mib*256*255,"pages"
    elif op in ("io","network"):
        if op=="io":
            work,check,unit=32*MIB+32*4096,1,"written_bytes"
            expected={"random":(1024,4096),"sequential":(32,MIB),"sync_write":(32,4096),
                      "create_unlink_close":(64,0)}
            if "direct_random" in reply or "direct_sequential" in reply:
                expected.update(direct_random=(256,4096),direct_sequential=(32,MIB))
        else:
            work,check,unit=16*MIB,1,"payload_bytes"
            expected={"echo":(256,64),"send":(1,8*MIB),"receive":(1,8*MIB)}
        for label,(n,size) in expected.items():
            rec=reply[label]
            times=rec["durations"]
            if (rec["count"]!=n or rec["bytes"]!=size or len(times)!=n
                    or not all(_uint(v) and v>0 for v in times) or not _uint(rec["cpu_ns"])):
                raise ValueError("incomplete file or network outcome")
            extras[label]=dict(elapsed_ns=distribution(times),count=n,cpu_ns=rec["cpu_ns"],
                Bps=n*size*1e9/sum(times),total_ns=sum(times))
            if label=="echo":
                extras[label]["successive_difference_ns"]=median(abs(l-r)for l,r in zip(times,times[1:]))
    elif op=="compute" and 1<=a<=4 and cpu+a<=8 and b in (0,1):
        check=4602374073209235192 if b else 1876142836090308924
        work,unit=a*(4194304 if b else 8388608),"iterations"
        times=reply["worker_cpu_ns"]
        if len(times)!=a or not all(_uint(t) and t for t in times):
            raise ValueError("missing worker")
        extras["worker_cpu_ns"]=times
    elif op=="syscall" and 1<=a<=1024:
        work,unit,count=a*1024,"calls",a
        check=work*pid
    elif op in ("thread","fork") and 1<=a<=128:
        count,work,check,unit=a,a,a,"creates"
    elif op in ("pipe","futex","timer","pipebusy","futexbusy") and 100<=b<=4096:
        work,unit=b,"events"
        if "progress_version" in reply:
            if reply["progress_version"]!=2:
                raise ValueError("unknown event progress")
            count=b
        rows=reply["events"]
        if len(rows)!=b or any(len(r)!=2 or not all(map(_uint,r)) for r in rows):
            raise ValueError("incomplete events")
        if count==b and op!="timer" and any(row[0]>end-begin for row,begin,end in zip(rows,ticks,ticks[1:])):
            raise ValueError("event outside progress interval")
        if "switches" in reply or op.endswith("busy"):
            workers=reply["switches"]
            if ([w[0] for w in workers]!=[cpu,a] or any(len(w)!=3 or not all(map(_uint,w)) for w in workers)
                    or not _uint(reply["helper_cpu_ns"]) or bool(reply["helper_cpu_ns"])!=op.endswith("busy")):
                raise ValueError("unverified scheduling control")
            extras.update(switches=workers,helper_cpu_ns=reply["helper_cpu_ns"])
        sample=sorted(r[0] for r in rows)
        extras.update(median_ns=median(sample),p95_ns=sample[(95*b-1)//100],
                      p99_ns=sample[(99*b-1)//100] if b>=500 else None,max_ns=max(sample),
                      missed=sum(r[1] for r in rows))
    elif op!="sample":
        raise ValueError("invalid work or page lifecycle")
    if (not _uint(reply["work"]) or not _uint(reply["checksum"]) or
            (len(ticks)-1,reply["work"],reply["checksum"])!=(count,work,check)):
        raise ValueError("incomplete work")
    elapsed=ticks[-1]-ticks[0]
    state.clear()
    state.update(next_state)
    return dict(work=work,unit=unit,ns=elapsed,ns_per_unit=elapsed/work if work else None,
                units_per_s=work*1e9/elapsed,process_ns=reply["cpu_ns"],wait_ns=reply["wait_ns"],
                rss_kib=reply["rss_kib"],faults=reply["faults"],**extras)


def common(replies, clocks, scores):
    if set(replies)!=set(ROLES) or set(clocks)!=set(ROLES) or set(scores)!=set(ROLES):
        raise ValueError("missing end")
    t={r:replies[r]["ticks"] for r in ROLES}
    bounds={r:_bounds(clocks[r],t[r][0],t[r][-1]) for r in ROLES}
    begin=max(t[r][0]+bounds[r][1] for r in ROLES)
    end=min(t[r][-1]+bounds[r][0] for r in ROLES)
    starts=[t[r][0]+bounds[r][0] for r in ROLES]
    stops=[t[r][-1]+bounds[r][1] for r in ROLES]
    result=dict(eligible=False,common_ns=max(0,end-begin),elapsed_upper_ns=max(stops)-min(starts),
                lead_upper_ns=begin-min(starts),tail_upper_ns=max(stops)-end,roles={})
    if end<=begin:
        return dict(result,reason="no_guaranteed_overlap")
    for r in ROLES:
        lo,hi=bounds[r]
        units=sum(1 for a,b in zip(t[r],t[r][1:]) if a+lo>=begin and b+hi<=end)
        total=scores[r]["work"]
        if units<2 or not total or total%(len(t[r])-1):
            return dict(result,reason="insufficient_progress")
        done=total*units//(len(t[r])-1)
        result["roles"][r]=dict(complete_steps=units,work=done,unit=scores[r]["unit"],
                                 rate_lower=done*1e9/(end-begin))
    if replies["host"]["op"]==replies["guest"]["op"]=="copy":
        result["combined_Bps_lower"]=sum(v["rate_lower"] for v in result["roles"].values())
    return dict(result,eligible=True,reason="verified")


def replay(session):
    """Validate both request traces even for a one-sided foreground phase."""
    if (type(session.get("schema")) is not int or session["schema"]!=1 or not session["plan"]
            or not re.fullmatch("[0-9a-f]{64}",session["binary"])
            or not all(type(session[k]) in (int,float) and isfinite(session[k])
                       for k in ("start","end","stop_epoch","budget_s")) or not session["start"] < session["end"] < session["stop_epoch"]
            or session["end"]-session["start"] > session["budget_s"]
            or session["budget_s"]>1800 or session["budget_s"]<=0):
        raise ValueError("invalid run budget")
    states={r:{} for r in ROLES}
    seq=dict.fromkeys(ROLES,0)
    records=[]
    if set(session["receivers"])!=set(ROLES) or session['before']!=session['after']:
        raise ValueError("unbound instance")
    for phase in ("before","after"):
        environment = session["environment_"+phase]
        if "power mWakefulness=Awake" not in environment["host"]:
            raise ValueError("missing display check")
    for r in ROLES:
        receiver=session['receivers'][r]
        if (not all(_uint(receiver[k]) for k in ("pid","start_ticks","exit"))
                or receiver['boot']!=session['before']['nodes'][r]['boot'] or receiver['pid']<=1
                or receiver['start_ticks']<=0 or receiver['exit']!=0 or receiver['gone'] is not True):
            raise ValueError("unconfirmed endpoint")
    if len(session["plan"])!=len(session["receipts"]):
        raise ValueError("incomplete sequence")
    last = dict.fromkeys(ROLES, 0)
    last_release = 0
    for expected,raw in zip(session["plan"],session["receipts"]):
        if (expected["name"]!=raw["name"] or not expected['requests']
                or set(expected["requests"])!=set(raw['replies'])):
            raise ValueError("foreign phase")
        if (not _uint(raw["release_ns"]) or raw["release_ns"]<=last_release
                or set(raw['clocks'])!=set(raw['replies'])
                or ("armed" in raw)!=session.get("barrier",False)
                or (session.get("barrier") and set(raw["armed"])!=set(raw["replies"]))
                or ("planned_start_ns" in raw and not session.get("barrier"))):
            raise ValueError("invalid release sequence")
        last_release = raw["release_ns"]
        if expected.get("observe"):
            if delta(raw["threads_before"],raw["threads_after"])!=raw["deltas"]:
                raise ValueError("thread accounting")
            for k in ("environment_before","environment_after"):
                if "power mWakefulness=Awake" not in raw[k]["host"]:
                    raise ValueError("unconfirmed display power")
        values={}
        for side,spec in expected["requests"].items():
            seq[side]+=1
            if spec["id"]!=seq[side]:
                raise ValueError("request order")
            reply=raw['replies'][side]
            if session.get("barrier"):
                armed=raw["armed"][side]
                if (armed[0]!=spec["id"] or not _uint(armed[1])
                        or armed[1]>=raw["clocks"][side]["before"][0][1]
                        or armed[1]>=reply["ticks"][0]):
                    raise ValueError("invalid pre-work acknowledgement")
            values[side]=evaluate(reply,spec,states[side],session["receivers"][side]["pid"])
            clock=raw["clocks"][side]
            if (reply["ticks"][0]<=last[side] or (expected["observe"] and (
                    raw["threads_before"]["controller_ns"][1] > clock["before"][0][0]
                    or raw["threads_after"]["controller_ns"][0] < clock["after"][-1][2]))):
                raise ValueError("unbound thread bracket")
            last[side]=reply["ticks"][-1]
            if not clock["before"][-1][2]<=raw["release_ns"]<clock["after"][0][0]:
                raise ValueError("release outside bracket")
            _bounds(clock,reply["ticks"][0],reply["ticks"][-1])
            if "planned_start_ns" in raw or "not_before_ns" in reply:
                target = raw["planned_start_ns"]
                start,remote,finish=min(clock["before"],key=lambda t:t[2]-t[0])
                scheduled=target+remote-(start+finish)//2 if target else 0
                if (target != (raw['release_ns']+200000000 if expected.get('simultaneous') else 0)
                        or raw['targets'][side]!=scheduled or reply['not_before_ns']!=scheduled
                        or reply['ticks'][0]<scheduled):
                    raise ValueError("invalid scheduled start")
            if ("actual_cpu" in reply or session.get("barrier")) and reply.get("actual_cpu")!=spec["cpu"]:
                raise ValueError("wrong CPU")
        network=[s for s in expected["requests"].values() if s["op"]=="network"]
        if network and (len(network)!=2 or {s["b"] for s in network}!={0,1}
                        or len({s["a"] for s in network})!=1 or not 1024<=network[0]["a"]<=65535):
            raise ValueError("unmatched transfer")
        record=dict(name=raw["name"],roles=values)
        if expected.get('simultaneous'):
            record['overlap']=common(raw['replies'],raw['clocks'],values)
            record['release_to_finish_upper_ns']=max(
                reply["ticks"][-1]+_bounds(raw['clocks'][r],reply["ticks"][0],reply["ticks"][-1])[1]
                for r,reply in raw['replies'].items())-raw['release_ns']
            if raw.get("planned_start_ns"):
                record["scheduled_to_finish_upper_ns"]=record["release_to_finish_upper_ns"]-(raw["planned_start_ns"]-raw["release_ns"])
        records.append(record)
    if any(states.values()):
        raise ValueError("unreleased mapping")
    return records
