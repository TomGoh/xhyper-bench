"""Positive and negative coverage for bounded, simultaneous guest work."""
import json
import os
import shutil
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

from xhyper_bench.workloads import field, tools
from xhyper_bench import resident_tools


class EvidenceTests(unittest.TestCase):
    def test_only_complete_shared_steps_count(self):
        replies=dict(host=dict(op="copy",ticks=list(range(100,1100,100))),
                     guest=dict(op="copy",ticks=list(range(200,1200,100))))
        clocks={side:dict(before=[[0,0,1]],after=[[2000,2000,2001]]) for side in field.ROLES}
        values={side:dict(unit="bytes",work=9000) for side in field.ROLES}
        proof=field.common(replies,clocks,values)
        self.assertTrue(proof["eligible"])
        self.assertLess(proof["roles"]["guest"]["work"],9000)
        self.assertGreater(proof["combined_Bps_lower"],0)
        replies["guest"]["op"]="touch"
        self.assertNotIn("combined_Bps_lower",field.common(replies,clocks,values))
        replies["guest"]["ticks"]=[995,1100,1200]
        self.assertFalse(field.common(replies,clocks,values)["eligible"])
        replies.pop("host")
        with self.assertRaises(ValueError):field.common(replies,clocks,values)

    def test_foreign_and_incomplete_work(self):
        state={}
        def run(op,count,work,checksum=0):
            spec=dict(cpu=0,a=4,b=1,id=1,op=op)
            reply=dict(spec,ticks=list(range(100,101+count)),work=work,checksum=checksum,wait_ns=0,
                       cpu_ns=20,rss_kib=[100,100],faults=[count,0])
            return field.evaluate(reply,spec,state,77)
        run("map",1,4*field.MIB)
        with self.assertRaises(ValueError):run("touch",3,1024)
        with self.assertRaises(ValueError):run("copy",4,4*field.MIB)
        expected=4*sum(1+i%251 for i in range(256))
        run("touch",4,1024,expected)
        run("drop",1,2*field.MIB)
        with self.assertRaises(ValueError):run("touch",4,1024,expected)
        run("refault",2,512,expected)
        run("release",1,4*field.MIB)
        self.assertFalse(state)
        with self.assertRaises(ValueError):run("release",1,4*field.MIB)

    def test_external_commands_come_from_pinned_cases(self):
        for case in tools.CASES:
            a=resident_tools.tool_args(case,tools.validate(case,{}))
            self.assertNotIn("/",a[0])
        with self.assertRaises(ValueError):resident_tools.tool_args("host.cpu.float",dict(copies=2))

    @unittest.skipUnless(shutil.which('cc') and hasattr(os,'sched_getaffinity'),"requires native Linux")
    def test_bounded_native_field(self):
        cpus=sorted(os.sched_getaffinity(0))
        if cpus[0]>=8:self.skipTest("need a supported logical CPU")
        with TemporaryDirectory() as tmp:
            src=Path(tmp)/"src"
            shutil.copytree(Path(__file__).resolve().parents[2]/"probes/linux",src)
            subprocess.run(["make","xhb-field","CC=cc","CFLAGS=-O2 -ffp-contract=off"],cwd=src,
                           check=True,capture_output=True,timeout=40)
            specs=[("map",8,1),("touch",0,0),("copy",16,0),("drop",0,0),("refault",0,0),
                   ("prepare",0,0),("walk",2,0),("release",0,0),("syscall",2,0),("compute",1,1)]
            requests=[dict(id=i,cpu=cpus[0],op=o,a=a,b=b)for i,(o,a,b)in enumerate(specs,1)]
            text="".join("{id} {cpu} {op} {a} {b}\n".format(**s)for s in requests)+"END\n"
            result=subprocess.run([src/"xhb-field","--field","12"],cwd=tmp,check=True,
                                  capture_output=True,text=True,input=text,timeout=20)
            hello,*rest=result.stdout.splitlines()
            state={}
            for spec,line in zip(requests,rest,strict=True):
                field.evaluate(json.loads(line),spec,state,int(hello.split()[-1]))
            self.assertFalse(state)


class SessionTests(unittest.TestCase):
    def trace(self):
        from xhyper_bench.field_session import number
        planes = number([dict(name=op, requests=dict(host=dict(cpu=0, op=op, a=a, b=1)),
                              simultaneous=False, observe=False)
                         for op, a in (("map", 4), ("release", 0))])
        nodes = {r: dict(boot=r, pid=3, start_ticks=45, exit=0, gone=True) for r in field.ROLES}
        state = dict(nodes=nodes)
        env = dict(host=["power mWakefulness=Awake"])
        doc = dict(schema=1, start=2, end=5, stop_epoch=10, budget_s=4, plan=planes,
                   receivers=nodes, receipts=[], before=state, after=state, binary="1"*64,
                   environment_before=env, environment_after=env, barrier=True)
        for i, phase in enumerate(planes):
            t = (i+1)*100
            sample = dict(phase["requests"]["host"], work=4*field.MIB, checksum=0, wait_ns=2,
                          cpu_ns=3, faults=[1, 0], rss_kib=[1, 1], ticks=[t+3, t+7],
                          actual_cpu=0, not_before_ns=0)
            times = dict(before=[[t, t, t+1]], after=[[t+9, t+9, t+10]])
            doc["receipts"].append(dict(name=sample["op"], clocks=dict(host=times),
                replies=dict(host=sample), armed=dict(host=[i+1,t-1]), release_ns=t+2,
                planned_start_ns=0, targets=dict(host=0)))
        return doc

    def test_missing_release(self):
        doc = self.trace()
        self.assertEqual(len(field.replay(doc)), 2)
        doc["receipts"].pop()
        doc["plan"].pop()
        with self.assertRaisesRegex(ValueError, "unreleased"):
            field.replay(doc)

    def test_foreign_boot_bad_arm_and_late_exit(self):
        for key in ("boot", "armed", "deadline", "clock", "cpu", "schedule", "gone", "order"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                doc = self.trace()
                rec = doc["receipts"][1]
                if key == "boot":
                    doc["receivers"] = dict(doc["receivers"], guest=dict(doc["receivers"]["guest"],boot="other"))
                if key == "armed":
                    rec["armed"]["host"][0]=1
                if key == "deadline":
                    doc["end"]=10
                if key == "clock":
                    rec["clocks"]["host"]["before"][0][1]=0
                if key == "cpu":
                    rec["replies"]["host"]["actual_cpu"]=1
                if key == "schedule":
                    rec["targets"]["host"]=100
                if key == "gone":
                    doc["receivers"]["host"]["gone"]=False
                if key == "order":
                    rec["replies"]["host"]["id"]=1
                field.replay(doc)

    def test_repeat_does_not_rewrite_prior_request(self):
        from xhyper_bench.field_session import number
        phase = dict(requests=dict(host=dict(cpu=0, op="sample", a=0, b=0)), simultaneous=False)
        plan = number([phase,phase])
        self.assertEqual([r["requests"]["host"]["id"] for r in plan], [1,2])
        self.assertNotIn("id",phase["requests"]["host"])
        phase["simultaneous"]=True
        with self.assertRaises(ValueError):
            number([phase])

    def test_frame_requires_complete_tail(self):
        from xhyper_bench.reporting.field import render
        data = dict(before={}, after={}, started=1, end=2, deadline=3, role="guest",
                    pid=3, ticks=2, exit=0, gone=True, mode="offscreen",digest="6"*64,
                    lines=["INFO\ttest\timpl\t1", "INIT 1 1"] +
                          [f"FRAME {i} {4*i+1} {4*i+2} {4*i+3}" for i in range(60)] + ["DONE"])
        self.assertEqual(render(data)["warm_median_ns"], 1)
        data["lines"].pop()
        with self.assertRaisesRegex(ValueError,"tail"):
            render(data)

    @unittest.skipUnless(shutil.which("cc") and hasattr(os,"sched_getaffinity"),"requires native Linux")
    def test_scheduled_release(self):
        from xhyper_bench.field_session import number, exchange
        cpus = sorted(os.sched_getaffinity(0))
        if cpus[0] >= 8:
            self.skipTest("need a supported logical CPU")
        spec = dict(op="integer", cpu=cpus[0], a=0, b=0)
        phase, = number([dict(name="pair", requests=dict(host=spec, guest=spec), simultaneous=True)])
        from contextlib import ExitStack
        with TemporaryDirectory() as tmp, ExitStack() as stack:
            src = Path(tmp)/"src"
            shutil.copytree(Path(__file__).resolve().parents[2]/"probes/linux",src)
            subprocess.run(["make", "xhb-field"], cwd=src, check=True, capture_output=True, timeout=40)
            streams = {}
            states = []
            for role in field.ROLES:
                proc = stack.enter_context(subprocess.Popen(
                    [src/"xhb-field","--field","10"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    env=dict(os.environ, XHB_ARMED="1")))
                self.assertTrue(proc.stdout.readline().startswith(b"FIELD1 "))
                streams[role] = proc
            raw = exchange(streams, phase, lambda label, task: states.append(label))
            self.assertEqual(states, ["prepared","issued"])
            for role, proc in streams.items():
                proc.stdin.write(b"END\n")
                proc.stdin.flush()
                self.assertEqual(proc.wait(timeout=3),0)
                reply = raw["replies"][role]
                self.assertGreaterEqual(reply["ticks"][0], raw["targets"][role])
                field.evaluate(reply, phase["requests"][role], {}, proc.pid)

    def test_foreground_process_is_not_vcpu_placement(self):
        from xhyper_bench.reporting.field_environment import describe
        raw = dict(deltas={"2":dict(migrations=0, wait_ns=14)})
        for side in ("before","after"):
            raw["environment_"+side]=dict(host=["cpuset /top-app"])
            raw["threads_"+side]=dict(threads={"2":dict(tid=45,start=1,last=5,allowed="5")})
            raw["placement_"+side]="vcpu 2 45 1 5 0 0\n2:cpu:/background\nCpus_allowed_list: 5"
        context=describe(raw)
        vcpu=context["vcpus"]["2"]
        self.assertEqual(context["process_cpuset"],["/top-app"]*2)
        self.assertEqual(vcpu["placement"][0]["cpu_group"],"/background")
        self.assertTrue(vcpu["placement_matched"])
        self.assertEqual(vcpu["host_cpu"],5)
        raw["deltas"]["2"]["migrations"]=1
        self.assertIsNone(describe(raw)["vcpus"]["2"]["host_cpu"])
        raw["placement_after"]=raw["placement_after"].replace("45 1","48 1")
        with self.assertRaises(ValueError):
            describe(raw)


class InstalledTests(unittest.TestCase):
    def make_command(self, case):
        name = "host."+case
        params = tools.validate(name,{})
        cmd = resident_tools.tool_args(name,params)
        slot = dict(roles=["guest","host"],case_id="installed.guest."+case,
                    parameters=dict(params,cpu=2,peer_cpu=5),
                    artifact=dict(components={"tool_"+cmd[0].replace("-","_"):"8"*64}))
        state = dict(nodes=dict(guest=dict(boot="one")))
        env = dict(host=["power mWakefulness=Awake"])
        raw = dict(args=cmd, role="guest", mask=4, digest="8"*64, exit=0, ticks=90, pid=5, cpu=2,
                   snapshot=state, after=state, guest=dict(boot="one"), boot="one", start_s=1, end_s=3,
                   before_env=env, after_env=env, peer=dict(mode="resident"))
        return slot,raw

    def test_pinned_command_and_display(self):
        slot,raw = self.make_command("syscall")
        raw.update(output="Simple syscall: 0.2000 microseconds")
        self.assertEqual(resident_tools.values(slot,raw),{"guest.syscall.null_us":0.2})
        for key,value in [("exit",1),("digest","9"*64),("mask",1),("cpu",True),("boot","two"),
                          ("args",["invalid"]),("after_env",dict(host=[]))]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                resident_tools.values(slot,dict(raw,**{key:value}))

    def test_bind_private_cyclictest_binary(self):
        from .test_tools import cyclictest
        from xhyper_bench.files import digest
        slot,raw = self.make_command("timer.latency")
        path="/tmp/example/cyclictest"
        cmd=cyclictest()
        cmd["cmdline:"]=" ".join([path,*raw["args"][1:]])
        raw.update(output=json.dumps(cmd),path_sha256=digest(path.encode()))
        self.assertEqual(resident_tools.values(slot,raw)["guest.timer.cycles"],10000)
        with self.assertRaises(ValueError):
            resident_tools.values(slot,dict(raw,path_sha256="f"*64))
