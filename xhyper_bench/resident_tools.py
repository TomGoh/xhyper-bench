"""Pinned Linux suites on an already running Android/Linux pair.

Load as an optional plugin. The ordinary Android snapshot, checkpoints,
release checks and export lifecycle also apply to an external tool process.
Clocked tests are measured by their own clocks. Never divide operations by
the SSH round trip, session startup or authorization delay.
"""
from copy import deepcopy
from pathlib import Path
import json
import shlex
import subprocess
import time

from xhyper_bench.android import accounting, design
from xhyper_bench.android.adapter import AndroidAdapter, _identity, _observations, code_identity
from xhyper_bench.android.device import _path
from xhyper_bench.files import digest, encoded, read_json
from xhyper_bench.planning import PlanError
from xhyper_bench.workloads import tools
from xhyper_bench.workloads.coexistence import object_json

EXTENSION_NAME = "xhyper-bench-installed-tools"
EXTENSION_VERSION = "1.0.0"
SCENE = "android.installed-tools"


def tool_args(case, params):
    """Restrict the executable to a single validated, pinned upstream command."""
    if params.get("copies",1) != 1:
        raise ValueError("use a separate parallel workload")
    argv = shlex.split(tools.invocation(case, params))
    if (argv[0] != "LC_ALL=C" or argv[-1] != "2>&1" or
            not argv[1].startswith("/opt/xhyper-bench/bin/")):
        raise ValueError("unsupported suite invocation")
    return [Path(argv[1]).name, *argv[2:-1]]


def resolve(slot):
    role = slot["roles"][0]
    case = "host." + slot["case_id"].split(".",2)[2]
    params = {k:v for k,v in slot["parameters"].items() if k not in ("cpu","peer_cpu")}
    return role,case,params,tool_args(case,params)


def executor():
    return digest(encoded([code_identity(),digest(Path(__file__).read_bytes()),
                           digest(Path(tools.__file__).read_bytes())]))


def affinity(case, slot):
    mask = 1 << slot["parameters"]["cpu"]
    if case.startswith("host.scheduler."):
        mask |= 1 << slot["parameters"]["peer_cpu"]
    return mask


def values(slot, raw):
    role, case, params, argv = resolve(slot)
    if (raw["mask"] != affinity(case,slot) or raw[role]["boot"] != raw["boot"]
            or raw["peer"] != {"mode":"resident"}
            or not all(type(raw[k]) is int for k in ("pid","ticks","exit","cpu","mask"))
            or raw["args"] != argv or raw["role"] != role or raw["exit"] != 0
            or raw["digest"] != slot["artifact"]["components"]["tool_"+argv[0].replace("-","_")]
            or raw["snapshot"] != raw["after"] or raw["boot"] != raw["snapshot"]["nodes"][role]["boot"]
            or raw["ticks"] < 1 or raw["pid"] < 2 or raw["cpu"] != slot["parameters"]["cpu"]):
        raise ValueError("external receipt mismatch")
    for phase in ("before_env","after_env"):
        if "power mWakefulness=Awake" not in raw[phase]["host"]:
            raise ValueError("missing display condition")
    if case == "host.cpu.integer" and role == "guest":
        raise ValueError("guest authorization is inside the Dhrystone process interval")
    elapsed = round((raw["end_s"]-raw["start_s"])*100)*10_000_000
    if elapsed < 0:
        raise ValueError("negative elapsed time")
    output = raw["output"]
    if case == "host.timer.latency":
        # The shared parser expects its fixed initrd path. Bind the real path
        # first and normalize only argv[0], preserving every option.
        payload = object_json(output[output.index("{"):])
        path, *options = payload["cmdline:"].split()
        if (digest(_path(path).encode()) != raw["path_sha256"] or Path(path).name != argv[0]
                or options != argv[1:]):
            raise ValueError("unexpected cyclictest path or arguments")
        payload["cmdline:"] = " ".join(["/opt/xhyper-bench/bin/cyclictest", *options])
        output = json.dumps(payload)
    result = tools.parse(case,params,output,elapsed_ns=elapsed)
    return {k.replace("host.",role+".",1):v for k,v in result.items()}


class SuiteAdapter(AndroidAdapter):
    def __init__(self, configs):
        super().__init__(configs)
        self.executor_sha256 = executor()

    @staticmethod
    def validate_plan(plan):
        if plan["analysis_set"]!="diagnostic" or plan["scenario"]!=SCENE:
            raise PlanError("diagnostic suite only")
        for slot in plan["slots"]:
            if slot["adapter"]!="installed":
                continue
            role,_,_,argv=resolve(slot)
            if (slot["profiles"]["guest"]["id"]!="guest.v10" or slot["profiles"]["host"]["id"]!="android.n80"
                    or slot["case_id"].split(".")[1]!=role or slot["parameters"]["cpu"]>=8
                    or slot["parameters"]["peer_cpu"]>=8
                    or slot["timeout_s"]>300 or "tool_"+argv[0].replace("-","_") not in slot["artifact"]["components"]):
                raise PlanError("missing installed suite or guest binding")

    def probe(self,slot):
        if slot["missing_capabilities"] or executor()!=slot["executor_sha256"]:
            return dict(ready=False,reason_code="unverified_tools")
        try:
            device=self.device(slot)
            if time.time()+slot["timeout_s"]+90 >= device.config["stop_epoch"]:
                raise ValueError("lease")
            state=device.snapshot(slot)
            return dict(ready=True,snapshot=state,**_identity(state))
        except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
            return dict(ready=False, reason_code="deployment_unconfirmed")

    def run_case(self,operation,state):
        slot=operation["slot"]
        role,case,params,argv=resolve(slot)
        device=self.device(slot)
        snapshot=state["snapshot"]
        if executor()!=slot["executor_sha256"]:
            raise ValueError("executor drift")
        expected=snapshot["components"]["tool_"+argv[0].replace("-","_")]
        folder=Path(device.executable(role)).parent
        binary=_path(str(folder/argv[0]))
        token=digest(encoded([operation["operation_id"],operation["payload_sha256"],role,argv]))
        raw=self.raw=dict(operation_id=operation["operation_id"],payload_sha256=operation["payload_sha256"],
                          executor=executor(),snapshot=snapshot,args=argv,role=role,token=token,
                          peer=dict(mode="resident"),path_sha256=digest(binary.encode()))
        raw["before_env"]=accounting.environment(device,snapshot,
            read_json(Path(device.config["launch_record"]))["guest"]["configuration"]["ram_mib"])
        raw["before_threads"]=accounting.capture(device,snapshot)
        cpu=slot["parameters"]["cpu"]
        mask=affinity(case,slot)
        limit=min(slot["timeout_s"]-10,60)
        if not 3<limit<device.config["stop_epoch"]-time.time()-15:
            raise ValueError("expired lease")
        # Only prevalidated arguments and executable paths enter the remote shell.
        begin = ('set -eu; boot=$(cat /proc/sys/kernel/random/boot_id); '
                 'test "$boot" = '+snapshot["nodes"][role]["boot"]+'; '
                 'h=$(sha256sum '+binary+'); test "${h%% *}" = '+expected+'; '
                 'read -r start rest < /proc/uptime; '
                 'echo HELLO '+token+' "$boot" $$ "$(awk \'{print $22}\' /proc/$$/stat)" "${h%% *}" "$start"; '
                 'read -r go; test "$go" = GO; export LC_ALL=C; '
                 'exec taskset '+format(mask,"x")+' '+shlex.join([binary,*argv[1:]])+' 2>&1')
        script = ('timeout -k 2 '+str(limit)+' sh -c '+shlex.quote(begin)+
                  '; status=$?; read -r stop rest < /proc/uptime; echo; echo END '+token+' "$status" "$stop"; exit "$status"')
        command=device.command(role,script)
        if role=="host":
            command[-1]='sh -c '+shlex.quote(script)
        with subprocess.Popen(command,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL) as proc:
            try:
                label, ident, boot, pid, ticks, sha, start=proc.stdout.readline(512).decode().split()
                if label!="HELLO" or ident!=token or sha!=expected or boot!=snapshot["nodes"][role]["boot"]:
                    raise ValueError("wrong receiver")
                raw[role]=dict(boot=boot)
                raw.update(pid=int(pid),ticks=int(ticks),digest=sha,boot=boot,start_s=float(start),cpu=cpu,mask=mask)
                self.checkpoint({"receivers":{role:dict(boot=boot,pid=int(pid),token=token)}})
                proc.stdin.write(b"GO\n")
                proc.stdin.flush()
                if role=="guest" and getattr(self,"on_launch",None):
                    self.on_launch(argv[0])
                blob=proc.stdout.read(2**20)
                raw["exit"]=proc.wait(timeout=3)
                output, tail=blob.decode().rsplit("\nEND ",1)
                echoed,status,end=tail.split()
                if echoed!=token or int(status)!=raw["exit"]:
                    raise ValueError("wrong terminal status")
                raw.update(output=output,end_s=float(end))
            finally:
                if proc.poll() is None:
                    proc.kill()
        raw["after_threads"]=accounting.capture(device,snapshot)
        raw["thread_deltas"]=accounting.delta(raw["before_threads"],raw["after_threads"])
        raw["after"]=device.snapshot(slot)
        raw["after_env"]=accounting.environment(device,snapshot,
            read_json(Path(device.config["launch_record"]))["guest"]["configuration"]["ram_mib"])
        outcome=dict(completed=False,start_state="confirmed",observation_end="target_exit",target_state="exited",
                     target_exit=raw["exit"],**_identity(snapshot))
        try:
            parsed=values(slot,raw)
        except (ValueError,KeyError,TypeError,AttributeError,OverflowError) as e:
            raw["rejection"]=str(e)
            return dict(outcome,reason_code="unverified_measurement")
        outcome.update(_observations(slot,raw,parsed))
        outcome["checks"].append(dict(key=role+".mode",value="resident",status="verified",evidence_refs=["measurement.json"]))
        return dict(outcome,completed=True,observation_end="endpoint",reason_code="observed")


def register(registry, *, state_root, inventory=None):
    design.register(registry)
    registry.adapters["installed"]=SuiteAdapter((inventory or {}).get("android",{}))
    modes={role+".mode":dict(type="enum",values=["resident"])for role in ("host","guest")}
    controls={s:"must_match" for s in ("host.product","host.fixed","host.online","host.layout","host.page_bytes",
                                       "guest.page_bytes","guest.online","host.ram_class")}
    registry.scenarios[SCENE]=dict(roles=["host","guest"],independent_unit="host_boot",
        condition_policy={**controls, **dict.fromkeys(modes,"allowed_to_vary")},variant_conditions=modes)
    for role in ("host","guest"):
        for name,descriptor in tools.CASES.items():
            key="installed."+role+"."+name[5:]
            case=deepcopy(descriptor)
            case.pop("tool")
            binary=tool_args(name,tools.validate(name,{}))[0]
            if "copies" in case["parameters"]:
                case["parameters"]["copies"]["values"]=[1]
            case["parameters"].update(cpu=dict(type="integer",minimum=0,maximum=63,default=2),
                                      peer_cpu=dict(type="integer",minimum=0,maximum=63,default=5))
            metrics={}
            for k,m in case["metrics"].items():
                m.update(role=role,required_components=["tool_"+binary.replace("-","_")],
                         allowed_observation_kinds=["point"])
                m["clock_type"]=m["clock_type"].replace("host.",role+".")
                metrics[k.replace("host.",role+".")]=m
            case.update(metrics=metrics,adapter="installed",scenarios=[SCENE],roles=[role,"guest" if role=="host" else "host"],
                        capabilities={role:["suite-"+binary]})
            registry.cases[key,1]=case


    from xhyper_bench.suite.catalog import compose
    registry.suites["installed.all",1]=compose(["installed"])["cases"]


def audit(snap, directory):
    """Recheck the measured command, its owner, time bounds, output and every point."""
    bad={}
    slots={s["slot_id"]:s for s in snap["slots"]}
    attempts={a["attempt_id"]:a for a in snap["attempts"]}
    ops={o["attempt_id"]:o for o in snap["operations"]}
    for metric in snap["metrics"]:
        aid=metric["attempt_id"]
        a=attempts[aid]
        slot=slots[a["slot_id"]]
        if slot["adapter"]!="installed":
            continue
        try:
            op=ops[aid]
            role,case,params,args=resolve(slot)
            file=f"attempts/{aid}/raw/measurement.json"
            raw=read_json(Path(directory)/file)
            released=read_json(Path(directory)/f"attempts/{aid}/raw/released.json")
            if (released!={role:dict(boot=raw["boot"],pid=raw["pid"],token=raw["token"])}
                    or raw["operation_id"]!=op["operation_id"] or raw["payload_sha256"]!=op["payload_sha256"]
                    or raw["token"]!=digest(encoded([op["operation_id"],op["payload_sha256"],role,args]))
                    or raw["executor"]!=slot["executor_sha256"] or raw["snapshot"]["target"]!=slot["target_id"]
                    or raw["snapshot"]["components"]!=slot["artifact"]["components"]
                    or not a['completed'] or a['cleanup_state']!='verified' or file not in metric['evidence_refs']
                    or a["host_boot_id"]!=raw["snapshot"]["nodes"]["host"]["boot"]
                    or a["guest_instance_id"]!=raw["snapshot"]["nodes"]["guest"]["boot"]
                    or accounting.delta(raw["before_threads"],raw["after_threads"])!=raw["thread_deltas"]
                    or encoded(values(slot,raw)[metric["metric_id"]])!=encoded(metric["value"])):
                raise ValueError("unverified installed tool")
        except (KeyError,ValueError,IndexError,TypeError,AttributeError,OSError,OverflowError):
            bad[aid,metric["metric_id"]]=["invalid_installed_receipt"]
    return bad
