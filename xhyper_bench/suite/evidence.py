"""Translate raw dual receipts into diagnostic observations, never substitute missing work."""
from ..reporting.field import paired
from ..workloads.coexistence import _bounds
from .catalog import phases
from .runner import check_env


def metric(role,unit,component,clock="monotonic",direction="lower"):
    return dict(metric_version=1,unit=unit,direction=direction,role=role,
                required_components=[component],clock_type=role+"."+clock,
                allowed_observation_kinds=["point"])


def metrics(slot):
    result={}
    for i,task in enumerate(phases(slot)):
        if not task["observe"]:
            continue
        for role,action in task["requests"].items():
            key=f'{role}.{i}.{task["name"]}'
            def add(label,unit="ns",direction="lower"):
                result[key+"."+label]=metric(role,unit,"field_probe",direction=direction)
            add("elapsed")
            if action["op"] in ("futex","pipe","timer","pipebusy","futexbusy"):
                add("median")
                if action["b"]>=500:
                    add("p99")
            if task['simultaneous']:
                add("common_rate","units/s","higher")
                if task["name"].endswith("-dual"):
                    add("retained","ratio","higher")
    return result


def participants(reply,receiver):
    cpus=[reply["cpu"]]
    if reply["op"]=="compute":
        cpus.extend(range(cpus[0],cpus[0]+reply["a"]))
    elif reply["op"].startswith(("futex","pipe")):
        cpus.extend([reply["a"]]*(2 if reply["op"].endswith("busy") else 1))
    records=reply["participants"]
    if (len(records)!=len(cpus) or records[0]["tid"]!=receiver["pid"]
            or len({r["tid"] for r in records})!=len(cpus)):
        raise ValueError("unbound participants")
    rows=[]
    for rec,cpu in zip(records,cpus):
        if (rec["cpu"]!=cpu or rec["mask"]!=1<<cpu or rec["tid"]<=1 or rec["cpu_ns"]<0
                or not rec["group"] or rec["policy"]<0):
            raise ValueError("participant CPU or scheduler")
        left,right=rec["schedstat"]
        row={k:v for k,v in rec.items() if k!="schedstat"}
        for k,a,b in zip(("runtime_ns","wait_ns","migrations"),left,right,strict=True):
            if type(a) is not int or type(b) is not int or a< -1 or b<a or (a==-1)!=(b==-1):
                raise ValueError("participant accounting")
            row[k]=b-a if a>=0 else None
        rows.append(row)
    return rows


def decode(slot,raw):
    s=raw["session"]
    if (s["plan"]!=phases(slot) or s["before"]!=raw["snapshot"] or not s["barrier"]
            or s["binary"]!=slot["artifact"]["components"]["field_probe"]
            or s["budget_s"]!=slot["timeout_s"]):
        raise ValueError("unbound field protocol")
    for k in ("before","after"):
        check_env(s["environment_"+k])
    if slot["case_id"].endswith(".tcp") and s["data_link"]!=slot["artifact"]["components"]["data_link"]:
        raise ValueError("unbound TCP pair")
    scores=paired(s)
    result={}
    end_release=None
    for i,(phase,record,score) in enumerate(zip(s["plan"],s["receipts"],scores,strict=True)):
        if phase["observe"]:
            for k in ("before","after"):
                check_env(record["environment_"+k])
                if not record["placement_"+k]:
                    raise ValueError("missing task group")
        for role,reply in record["replies"].items():
            point=score["roles"][role]
            point["participants"]=participants(reply,s["receivers"][role])
            if not phase["observe"]:
                continue
            name=phase["name"]
            ticks=reply["ticks"]
            lo,hi=_bounds(record["clocks"][role],ticks[0],ticks[-1])
            if name.startswith("free-peer"):
                end_release=(ticks[-1]+lo,ticks[-1]+hi)
            if name.startswith("recover"):
                point["since_release_ns"]=[ticks[0]+lo-end_release[1],ticks[0]+hi-end_release[0]]
            key=f'{role}.{i}.{name}.'
            proof=score.get("overlap")
            ok=not proof or proof["eligible"]
            result[key+"elapsed"]=point["ns"] if ok else None
            if "median_ns" in point:
                if reply.get("progress_version")!=2:
                    raise ValueError("no exchange boundaries")
                result[key+"median"]=point["median_ns"] if ok else None
                if reply["b"]>=500:
                    result[key+"p99"]=point["p99_ns"] if ok else None
            if proof:
                detail=proof["roles"][role] if ok else {}
                result[key+"common_rate"]=detail.get("rate_lower")
                if name.endswith("-dual"):
                    result[key+"retained"]=detail.get("retention_lower")
    return result,scores
