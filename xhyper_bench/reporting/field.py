"""Portable replay for paired local probe receipts, synthetic rendering and media."""
import argparse
import json
import re
from pathlib import Path
from statistics import median

from ..files import read_json, encoded, digest
from ..workloads import field
from .replication import distribution
from .field_environment import describe


def render(record):
    """Count only actual completed glFinish/readback cycles; presentation is separate."""
    if (record["mode"] not in ("visible","offscreen") or record["role"] not in field.ROLES
            or not re.fullmatch("[0-9a-f]{64}",record["digest"])
            or record["before"]!=record["after"] or record["exit"] or record["gone"] is not True
            or record["pid"]<2 or record["ticks"]<=0 or not record["started"] < record["end"] < record["deadline"]):
        raise ValueError("renderer identity")
    lines=record["lines"]
    visible=record["mode"]=="visible"
    if len(lines)!=(65 if visible else 63) or lines[-1]!="DONE":
        raise ValueError("missing render tail")
    info,vendor,renderer,version=lines[0].split("\t")
    init,t1,t2=lines[1].split()
    if info!="INFO" or init!="INIT" or min(int(t1),int(t2))<=0 or not all((vendor,renderer,version)):
        raise ValueError("renderer initialization")
    cpu_end=[]
    completions=[]
    last=0
    for i,line in enumerate(lines[2:62]):
        tag,number,begin,end,shown=line.split()
        a,b,c=map(int,(begin,end,shown))
        if tag!="FRAME" or int(number)!=i or not last<a<b<=c:
            raise ValueError("invalid frame sequence")
        last=c
        cpu_end.append(b-a)
        completions.append(c-a)
    answer=dict(vendor=vendor,renderer=renderer,version=version,init_ns=int(t1),
                setup_ns=int(t2),render_readback_ns=distribution(cpu_end),
                first_frame_ns=cpu_end[0],warm_median_ns=median(cpu_end[1:]),
                present_check_ns=distribution(completions) if visible else None)
    if visible:
        window=lines[62].split()
        event,received,confirmed=lines[63].split()
        if (len(window)!=2 or window[0]!="INPUT_READY" or event!="CLICK"
                or "WINDOW="+window[1] not in record["geo"].splitlines()
                or not last<=int(received)<int(confirmed)
                or record["input_start_ns"]>=record["click_received_ns"]):
            raise ValueError("input not bound")
        answer["injected_guest_event_to_verified_buffer_ns"]=int(confirmed)-int(received)
        answer["controller_upper_ns"]=record["click_received_ns"]-record["input_start_ns"]
        def ids(key):
            result={}
            rows=record[key]
            if not isinstance(rows,list):return result
            for i,row in enumerate(rows[:-1]):
                layer=re.search(r"Layer \[(\d+)\].*SurfaceView\[com.android.virtualization.vmlauncher/",row)
                number=re.search(r"visible .*frame=(\d+)",rows[i+1])
                if layer and number:result[layer[1]]=int(number[1])
            return result
        first,end=ids("sf_before"),ids("sf_after")
        answer["surface_progress"]={k:end[k]-n for k,n in first.items() if k in end and end[k]>n}
        answer["layer_observed"]=bool(answer["surface_progress"])
    return answer


def media(record):
    if (record["before"]!=record["after"] or record["data"]["boot"]!=record["before"]["nodes"]["guest"]["boot"]
            or not record["started"] < record["ended"] < record["deadline"]):
        raise ValueError("media identity")
    results={}
    for trial in record["data"]["records"]:
        kind=trial["kind"]
        key=f'{kind}-{trial["rep"]}'
        checks=trial["reference"],trial["encode"],trial["decode"]
        if (key in results or any(c['pid']<=1 or c['start_ticks']<=0 or c["status"]!=0
                or c["end"]<=c["begin"] or c["bytes"]<=0 for c in checks)
                or checks[0]["bytes"]!={"video":20736000,"audio":480000}[kind]
                or checks[2]["bytes"]!=checks[0]["bytes"] or checks[2]["out_sha256"]!=checks[0]["out_sha256"]):
            raise ValueError("unverified decode")
        results[key]=dict(encode_ns=checks[1]["end"]-checks[1]["begin"],
                          decode_ns=checks[2]["end"]-checks[2]["begin"],bytes=checks[1]['bytes'])
    if set(results)!={f"{k}-{n}" for k in ("audio","video") for n in range(3)}:
        raise ValueError("incomplete media cases")
    return results


def paired(session):
    results=field.replay(session)
    singles={}
    for task,raw,r in zip(session["plan"],session["receipts"],results,strict=True):
        if task["observe"]:
            r["environment"]=describe(raw)
        if "-solo-" in r["name"]:
            group,role=r["name"].rsplit("-solo-",1)
            if (group,role) in singles or set(r["roles"])!={role}:
                raise ValueError("ambiguous solo")
            singles[group,role]=r["roles"][role],task["requests"][role],r.get("environment")
        if not r["name"].endswith("-dual") or not r["overlap"]["eligible"]:
            continue
        group=r['name'][:-5]
        for role,values in r["roles"].items():
            single,spec,conditions=singles.pop((group,role))
            if any(task["requests"][role][k]!=spec[k] for k in ("op","cpu","a","b")):
                raise ValueError("incomparable solo")
            if single["work"]!=values["work"] or single["unit"]!=values["unit"]:
                raise ValueError("unmatched solo denominator")
            p=r["overlap"]["roles"][role]
            current = r.get("environment")
            p["context"]="unobserved"
            if conditions and current:
                groups = conditions["process_cpuset"] + current["process_cpuset"]
                p["context"]="process_only"
                if None in groups or len(set(groups)) != 1:
                    p["context"]="changed_or_unknown"
                    continue
                if role=="guest":
                    cpu = str(spec["cpu"])
                    pair = [env["vcpus"][cpu] for env in (conditions,current)]
                    if any(x["host_cpu"] is None for x in pair) or pair[0]["host_cpu"]!=pair[1]["host_cpu"]:
                        p["context"]="changed_or_unknown"
                        continue
                    if any(x["placement"][0] for x in pair):
                        if (not all(x["placement_matched"] for x in pair)
                                or pair[0]["placement"]!=pair[1]["placement"]):
                            p["context"]="changed_or_unknown"
                            continue
                        p["context"]="vcpu_matched"
            p["retention_lower"]=p["rate_lower"]/single["units_per_s"]
            p["solo_ns"]=single["ns"]
            p["solo_wait_ns"]=single["wait_ns"]
    return results


def replay(path):
    file=Path(path)
    data=read_json(file)
    if "lines" in data:result=render(data)
    elif "data" in data:result=media(data)
    else:result=paired(data)
    return dict(schema=1,source_sha256=digest(file.read_bytes()),measurements=result)


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("session",type=Path)
    print(json.dumps(replay(parser.parse_args().session),indent=2))
