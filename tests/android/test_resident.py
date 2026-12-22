"""A running Linux guest, an EFI host, and both sides of the measured protocol."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from copy import deepcopy
from uuid import uuid4

from xhyper_bench.android import accounting, design, plugin, pd2508
from xhyper_bench.android.experiment import experiment
from xhyper_bench.engine import Engine
from xhyper_bench.export import export_snapshot
from xhyper_bench.files import digest, encoded, read_json
from xhyper_bench.planning import Registry, resolve_plan, PlanError
from xhyper_bench.reporting import resident
from xhyper_bench.workloads import probes
from .fixture import REPO, setup


class ResidentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        src = Path(tmp.name)/"linux"
        shutil.copytree(REPO/"probes/linux",src)
        subprocess.run(["make","xhb-node"],cwd=src,check=True,capture_output=True)
        cls.binary = src/"xhb-node"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        base = setup(self.root,self.binary)
        self.inv = read_json(REPO/"examples/android/n80-v10.inventory.example.json")
        self.inv["android"] = {"example-tablet":dict(base["android"]["illustration-only"],product="pd2508")}
        self.registry = Registry()
        plugin.register(self.registry,state_root=self.root,inventory=self.inv)
        self.adapter = self.registry.adapters["android"]
        artifact = self.inv["artifact_sets"]["installed"]
        parts = artifact["components"]
        sha = digest(self.binary.read_bytes())
        parts.update(system=digest(b"build"),host_probe=sha,guest_probe=sha)
        artifact["sha256"] = digest(encoded(parts))
        self.record = dict(target_id="example-tablet",components=parts,host_boot_id=str(uuid4()),ram_gib=16,
            evidence_sha256=digest(b"illustration"),
            efi=dict(entry="/xhyper.img", **{k:parts[k] for k in
                     ("boot","kernel","kernel_notes","xhyper","manager","grub","fat")}),
            guest=dict(pid=123,start_ticks=5678,boot_id=str(uuid4()),vcpus=8,
                configuration=dict(vcpus=8,ram_mib=6144,page_policy="request_hugepages",cid=2050,release="example-v10")))
        self.stage()

    def stage(self,**faults):
        (self.root/"phone.json").write_bytes(encoded(faults))
        (self.root/"launch.json").write_bytes(encoded(self.record))

    def author(self,scene=design.RESIDENT):
        return experiment(self.inv,"tablet",["installed"],scene,blocks=1,workload="cpu.integer",
                          parameters=dict(cpu=0,peer_cpu=1,warmup=0,repetitions=2))

    def plan(self,scene=design.RESIDENT):
        return resolve_plan(self.author(scene),self.inv,self.registry)

    def test_profiles_and_two_states(self):
        for key,scene in (("primary",design.RESIDENT),("secondary",design.SECONDARY)):
            author=read_json(REPO/f"examples/android/n80-v10-{key}.json")
            plan=resolve_plan(author,self.inv,self.registry)
            self.assertEqual(plan["scenario"],scene)
            self.assertEqual(len(plan["slots"]),20)
            for s in plan["slots"]:
                self.assertEqual(s["profiles"]["host"]["id"],"android.n80")
                self.assertEqual(s["profiles"]["guest"]["id"],"guest.v10")
                self.assertIn(design.roles(s)[2],("idle","memory"))
                self.assertFalse(s["missing_capabilities"])
        invalid = self.author()
        invalid["variants"]["installed-memory"]["variant_conditions"]["guest.mode"]="absent"
        with self.assertRaises(PlanError):
            resolve_plan(invalid,self.inv,self.registry)
        self.assertEqual({design.roles(s)[2] for s in self.plan(design.COEXIST)["slots"]},set(design.MODES))

    def test_identity_rejects_stale_receipts(self):
        slot=self.plan()["slots"][0]
        self.assertTrue(self.adapter.probe(slot)["ready"])
        for key in ("disk","cmdline","cid","release"):
            self.stage(**{key:"different"})
            self.assertFalse(self.adapter.probe(slot)["ready"])
        self.record["efi"]["entry"]="/Image_a"
        self.stage()
        self.assertFalse(self.adapter.probe(slot)["ready"])

    def test_placement_and_counter_integrity(self):
        rows=[f"core {i} 0x70 0x862" for i in range(8)]+["cache 3 0-7"]
        self.assertEqual(len(pd2508.layout(rows)["parts"]),8)
        with self.assertRaises(ValueError):
            pd2508.layout(rows[1:])
        left=dict(controller_ns=[0,1],hz=100,threads={"0":dict(tid=7,start=4,allowed="1",
                   **dict.fromkeys(accounting.COUNTERS,0))})
        right=deepcopy(left)
        right["controller_ns"]=[5,7]
        right["threads"]["0"].update(utime=9,guest_time=5,stime=2)
        self.assertEqual(accounting.delta(left,right)["0"]["utime"],9)
        for change in (dict(start=10),dict(tid=1),dict(runtime_ns=-1),dict(allowed="2")):
            r=deepcopy(right)
            r["threads"]["0"].update(change)
            with self.assertRaises(ValueError):
                accounting.delta(left,r)

    def test_actual_integer_and_fault_receipts(self):
        for name,options in ((probes.INTEGER,{}),(probes.TOUCH_BASE,dict(size_kib=1024)),
                             ("host.memory.first-touch",dict(size_kib=1024))):
            args=probes.validate(name,dict(cpu=min(os.sched_getaffinity(0)),warmup=0,repetitions=2,**options))
            run=subprocess.run([self.binary,"0"*64,"measure",*probes.invocation(name,args)[1:]],
                    input=b"GO\nQUIT\n",capture_output=True,timeout=15,check=True)
            line=run.stdout.splitlines()[1].decode()
            self.assertTrue(probes.parse(name,args,line))
            data=json.loads(line)
            if name==probes.INTEGER:
                data["checksum"]+=1
            else:
                self.assertEqual(len(data["faults"]),2)
                data["page_policy"]="invalid"
            with self.assertRaises(ValueError):
                probes.parse(name,args,json.dumps(data))

    def test_bounded_batch_reaps_children(self):
        args=["0"*64,"measure","host.cpu.integer",str(min(os.sched_getaffinity(0))),"0","1"]
        line=" ".join(args)+"\nPING\nGO\nQUIT\n"
        out=subprocess.run([self.binary,"--batch","10"],input=(line+line.replace("0"*64,"1"*64)+"END\n").encode(),
                           capture_output=True,timeout=15,check=True).stdout.splitlines()
        self.assertEqual([x.split()[0] for x in out if x.startswith(b"EXIT2")],[b"EXIT2",b"EXIT2"])
        pids=[int(r.split()[-1]) for r in out if r.startswith(b"HELLO2")]
        self.assertEqual(len(set(pids)),2)
        bad=subprocess.run([self.binary,"--batch","10"],input=line.replace("cpu.integer","cpu.fixed").encode(),
                           capture_output=True,timeout=15)
        self.assertNotEqual(bad.returncode,0)

    def test_session_transport_exit_and_wrong_binary(self):
        endpoint = self.root/"channel"
        config = self.root/"session.json"
        config.write_bytes(encoded(dict(guest_batch_socket=str(endpoint),guest_probe=str(self.binary),
                                        guest_shell=["sh","-c"])))
        command = [sys.executable,"-B","-m","xhyper_bench.android.batch"]
        sha = digest(self.binary.read_bytes())
        with subprocess.Popen([*command,"serve",config,sha,"15"],stdout=subprocess.PIPE,stderr=subprocess.PIPE) as srv:
            try:
                self.assertTrue(srv.stdout.readline().startswith(b"BATCH2 "))
                children=[]
                for index in range(2):
                    token=str(index)*64
                    with subprocess.Popen([*command,"client",endpoint,sha,token,"measure","host.cpu.integer",
                                           str(min(os.sched_getaffinity(0))),"0","1"],
                                          stdin=subprocess.PIPE,stdout=subprocess.PIPE) as proc:
                        hello=proc.stdout.readline().split()
                        self.assertEqual(hello[1],token.encode())
                        children.append(hello[-1])
                        proc.stdin.write(b"PING\nGO\nQUIT\n")
                        proc.stdin.flush()
                        self.assertTrue(proc.stdout.readline().startswith(b"PONG "))
                        self.assertTrue(proc.stdout.read().splitlines()[-1].startswith(b"DONE "+token.encode()))
                        self.assertEqual(proc.wait(timeout=5),0)
                self.assertNotEqual(children[0],children[1])
                subprocess.run([*command,"end",endpoint],check=True,timeout=10)
                self.assertEqual(srv.wait(timeout=10),0)
                self.assertFalse(endpoint.exists())
            finally:
                if srv.poll() is None:
                    srv.kill()
        proc = subprocess.run([*command,"serve",config,"0"*64,"10"],timeout=15,capture_output=True)
        self.assertNotEqual(proc.returncode,0)
        self.assertFalse(endpoint.exists())

    def test_real_stream_and_moved_snapshot(self):
        if not {0,1} <= os.sched_getaffinity(0):
            self.skipTest("fixture needs CPUs 0 and 1")
        plan=self.plan()
        engine=Engine(self.root/"state")
        snap=engine.run(plan,self.registry.adapters)
        self.assertEqual(snap["state"],"closed")
        self.assertEqual(len(snap["attempts"]),2)
        export_snapshot(snap,engine.evidence_root(plan["plan_id"]),self.root/"export")
        path=(self.root/"export").rename(self.root/"moved")
        result=resident.analyze([path])
        self.assertEqual(result["independent_boot_count"],1)
        self.assertTrue(all(r["cleanup"]=="verified" for r in result["attempts"]))
        self.assertTrue(result["metrics"])
        with self.assertRaises(ValueError):
            resident.analyze([path,path])
