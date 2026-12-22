"""Transport unit tests with simulated attested inputs, never device measurements."""
from copy import deepcopy
from pathlib import Path
import struct
from tempfile import TemporaryDirectory
import unittest
import zlib

from xhyper_bench.files import digest, encoded
from xhyper_bench.reporting import admission, desktop, display_evidence, frame_content, imported
from .test_memory_baseline import positive


def png(i):
    """Small distinct byte streams exercise binding to a simulated pixel classifier."""
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))
    header = struct.pack(">IIBBBBB", 32, 32, 8, 2, 0, 0, 0)
    pixels = b"".join(b"\0" + b"".join(bytes([(x*9 + (y+i*4)*17) % 256]*3)
                                             for x in range(32)) for y in range(32))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
            + chunk(b"IDAT", zlib.compress(pixels)) + chunk(b"IEND", b""))


class PixelTests(unittest.TestCase):
    def test_independent_pixels_and_crc(self):
        a, b = frame_content.body(png(0)), frame_content.body(png(1))
        delta = frame_content.transition(a, b)
        self.assertEqual(delta["vertical_offset"], -4)
        self.assertGreaterEqual(delta["matched_rows"], 3)
        with self.assertRaisesRegex(ValueError,"unchanged_body"):
            frame_content.transition(a,a)
        bad = bytearray(png(0))
        bad[18] ^= 1
        with self.assertRaisesRegex(ValueError,"png_crc"):
            frame_content.body(bytes(bad))
        for val in (b"", png(0)[:-1], png(0)+b"trailing bytes"):
            with self.assertRaises(ValueError):
                frame_content.body(val)


class VerdictTests(unittest.TestCase):
    def test_raw_digest_before_mapping(self):
        for version, values in (("1.0.0", [("YES",True),("NO",False),("UNVERIFIED",None)]),
                                ("1.1.0", [(True,True),(False,False),(None,None)])):
            for original, expected in values:
                raw = encoded(dict(schema=2, interface_version=version, surface_bound=original))
                doc = display_evidence.normalize(raw, digest(raw))
                self.assertIs(doc["surface_bound"], expected)
                if version == "1.0.0":
                    self.assertEqual(doc["adapted_from"]["sha256"], digest(raw))
                with self.assertRaisesRegex(ValueError, "verdict_digest"):
                    display_evidence.normalize(raw+b" ", digest(raw))
        for version in ("1.0.0","1.1.0","9.0.0",None):
            for bad in ("false","NOPE",0,1,"yes","1","UNKNOWN",{},[]):
                raw = encoded(dict(schema=2,interface_version=version,surface_bound=bad))
                with self.assertRaises(ValueError):
                    display_evidence.normalize(raw,digest(raw))
        for version, bad in (("1.0.0",True),("1.1.0","YES"),("1.1.0","NO"),("1.0.0",None)):
            raw = encoded(dict(schema=2,interface_version=version,surface_bound=bad))
            with self.assertRaises(ValueError):
                display_evidence.normalize(raw,digest(raw))
        for doc in (dict(schema=2,interface_version="1.1.0"),dict(schema=2,surface_bound=True),
                    dict(schema=1,interface_version="1.1.0",surface_bound=True)):
            raw = encoded(doc)
            with self.assertRaises(ValueError):
                display_evidence.normalize(raw,digest(raw))


class DesktopImportTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.row, self.policy = positive(self.root)
        self.binding = self.policy["bindings"]["first"]
        self.controls = self.binding["conditions"]
        self.package = "com.android.virtualization.vmlauncher"
        self.instance = dict(vm_instance_id="instance", vm_fd_verified=True, crosvm_pid=10,
                             crosvm_starttime_ticks=15, cid=2049)
        self.controls.update(frontend_group="system_vmlauncher")
        self.controls["components"].update({k:digest(k.encode()) for k in
                                           ("frontend_apk","crosvm","vm_config","guest","guest_probe")})
        for obj in (self.row, self.binding):
            obj.update(instance=self.instance, case="vm.openharmony.desktop")
        for key in ("before","after"):
            self.row[key].update(frontend_group=self.controls["frontend_group"])
        self.row.update(frontend_group=self.controls["frontend_group"], scenario="openharmony.vm",
                        condition_sha256=digest(encoded(self.controls)),
                        desktop_interaction_verdict="CONFIRMED_NATURAL")
        self.identity = {key:self.row[key] for key in ("operation_id","round_id","boot_id","kernel",
                         "batch_id","attempt_index","boot_sha256","frontend_group","instance","case",
                         "source","provenance")}
        self.bundle = dict(self.identity, schema=2, interface_version="1.1.0", assistance_records=[],
            boot_load_seq=1,same_boot_retry=False,guest_processes=dict(exact_names=["com.ohos.launcher"]),
            components=dict(frontend_package=self.package, crosvm_sha256=digest(b"crosvm"),
                            kernel_commit=self.row["kernel"],boot_sha256=self.row["boot_sha256"],
                            kernel_sha256=self.row["kernel_sha256"],
                            frontend_apk_sha256=digest(b"frontend_apk")),
            display_binding=dict(window_launch_state="COLD", display_service_registered=True,
                viewer_or_surface_attached=True, surface_bound_to_instance=True, disconnected_text_seen=False,
                focused_window=self.package, reused_prior_instance_window=False),
            independent=dict(resource_recovery_verdict="CLEAN",pin_net_after=0,isolated_pages_after=0,crosvm_exit_code=0))
        self.judge = dict(self.identity, schema=2, interface_version="1.1.0", surface_bound=True,
            natural_scoring_eligible=True, is_synthetic_sample=False, assisted=False,assistance_count=0,
            per_frame_sf_number_present=True,guest_foreground_credential_present=True,
            bundle_interface_version="1.1.0",
            input_sources=["host_input_inject"], input_verdict="OK", correlation_verdict="OK",
            display_connection_verdict="CONNECTED", frames_verdict="NEW_VALID",
            kept_independent_verdicts=dict(self.bundle["independent"], resource_recovery_clean=True),
            desktop_interaction_verdict="CONFIRMED_NATURAL", scroll_verified=True,
            exact_launcher_verified=True,render_service_verified=True)
        self.configure(terminal=False)

    def write(self,name,data):
        (self.root/name).write_bytes(data)
        return dict(file=name,sha256=digest(data))

    def configure(self,terminal):
        steps,states = (desktop.SYSTEM_STEPS, desktop.SYSTEM_CONTENT) if terminal else (desktop.STEPS,desktop.CONTENT)
        self.bundle.update(frames=[],actions=[])
        self.judge.pop("source_bundle_sha256",None)
        self.judge.update(frames_detail=[], frame_count_total=len(states), frame_count_valid_new=len(states),
            matched_topology="settings_apps_list_6step" if terminal else "direct_settings_4step")
        for i,state in enumerate(states):
            ref = self.write(f"{i}.png",png(i))
            self.bundle["frames"].append(dict(ref,frame_id=str(i),new=True,instance_id="instance",
                semantic_state=state,host_monotonic_s=3*i,sf_frame_number=i+1,roi_content_changed=True))
            self.judge["frames_detail"].append(dict(frame_id=str(i),semantic_state=state,own_new=True,
                host_monotonic_s=3*i,sf_frame_number=i+1,
                unchanged=False,clock_only=False,roi_content_changed=True,kind="app",
                pixel_metrics=dict(sha256=ref["sha256"],auto_classification="valid_content",non_black_ratio=1)))
        for i,step in enumerate(steps):
            app="launcher" if step in ("unlock","return_desktop") else "settings"
            self.bundle["actions"].append(dict(step=step,before_frame=str(i),after_frame=str(i+1),
                host_monotonic_start_s=3*i+1,host_monotonic_end_s=3*i+2,rc=0,
                input_source="host_input_inject",cmd="input swipe 1 9 1 3 100",
                focused_window_before=f"mCurrentFocus=Window{{dead u0 {self.package}/.MainActivity}}, [type=1]",
                foreground_ability_after="com.ohos."+app+".MainAbility"))

    def export(self):
        b = self.write("bundle.json",encoded(self.bundle))
        self.judge.setdefault("source_bundle_sha256", b["sha256"])
        j = self.write("judge.json",encoded(self.judge))
        self.binding.update(desktop=dict(bundle=b, judge=j, strict_exit=0))
        fields = list(self.row["evidence_map"])
        key="desktop_interaction_verdict"
        if key not in fields:
            fields.append(key)
        events=[]
        for k in fields:
            event=dict(self.identity,field=k,value=self.row[k],unit="ns",clock="process_cpu" if k=="cpu_ns" else "monotonic")
            if k==key:
                event.update(unit="verdict",judge_sha256=j["sha256"],bundle_sha256=b["sha256"])
            events.append(encoded(event))
        ref=self.write("events.jsonl",b"".join(events))
        self.row["evidence_map"]={k:dict(ref,line=i) for i,k in enumerate(fields,1)}
        self.row["evidence"]=self.row["evidence_map"]["before"]
        self.write("rows",encoded(self.row))
        self.write("manifest",encoded(self.policy))

    def result(self):
        self.export()
        return admission.admit([self.row],self.root,self.policy)[0]

    def test_both_exact_sequences_through_relocated_import(self):
        for i in range(2):
            self.configure(bool(i))
            self.export()
            path=self.root/str(i)
            result=imported.pack(self.root/"rows",self.root/"manifest",self.root,path)
            self.assertEqual(len(result["scores"]),3,result["decisions"][0]["reasons"])
            moved=path.rename(self.root/f"moved-{i}")
            self.assertEqual(imported.replay(moved),result)
            (moved/"inputs/0.png").write_bytes(b"changed")
            with self.assertRaises(ValueError):
                imported.replay(moved)

    def test_display_only_exclusions_leave_independent_timing(self):
        self.configure(True)
        initial=deepcopy((self.bundle,self.judge))
        for mutate in (lambda b,j:b["actions"].pop(2),lambda b,j:b["actions"].append(b["actions"][1]),
                       lambda b,j:b["actions"][1].update(input_source="guest_uinput_inject"),
                       lambda b,j:b["actions"][1].update(focused_window_before="other/.Activity"),
                       lambda b,j:b["actions"][2].update(instance_id="other"),
                       lambda b,j:b["actions"][2].update(host_monotonic_start_s=0),
                       lambda b,j:b["actions"][4].update(cmd="input text 123"),
                       lambda b,j:b["frames"][3].update(boot_id="other"),
                       lambda b,j:b["frames"][3].update(file="missing.png"),
                       lambda b,j:b["display_binding"].update(reused_prior_instance_window=True),
                       lambda b,j:j.update(scroll_verified=False),
                       lambda b,j:j.update(source_bundle_sha256="0"*64),
                       lambda b,j:j.update(bundle_interface_version="1.0.0"),
                       lambda b,j:j.update(guest_foreground_credential_present=False),
                       lambda b,j:j.update(evidence_degradations=["partial_foreground"]),
                       lambda b,j:j["frames_detail"][1].update(host_monotonic_s=1000),
                       lambda b,j:j["frames_detail"][1].update(clock_only=True),
                       lambda b,j:j["frames_detail"][1]["pixel_metrics"].update(auto_classification="android_overlay_on_black"),
                       lambda b,j:j.update(surface_bound="false"),lambda b,j:j.update(surface_bound=None),
                       lambda b,j:j.update(interface_version="1.0.0",surface_bound="YES"),
                       lambda b,j:j.update(is_synthetic_sample=True),lambda b,j:j.update(natural_scoring_eligible=False)):
            self.bundle,self.judge=deepcopy(initial)
            mutate(self.bundle,self.judge)
            d=self.result()
            self.assertTrue(d["metrics"]["elapsed_ns"]["eligible"])
            self.assertFalse(d["metrics"]["desktop_interaction_verdict"]["eligible"],d["display"])

    def test_rehashed_unverified_judge_cannot_replace_raw_proof(self):
        self.export()
        path=self.root/"judge.json"
        path.write_bytes(path.read_bytes()+b" ")
        one,=admission.admit([self.row],self.root,self.policy)
        self.assertEqual(one["display"]["reasons"],["verdict_missing_or_changed"])
        self.assertTrue(one["metrics"]["elapsed_ns"]["eligible"])
        self.assertFalse(one["metrics"]["desktop_interaction_verdict"]["eligible"])

    def test_synthetic_and_legacy_are_audit_only(self):
        for field, value, issue in (("provenance", "synthetic_sample", "non_scoring_source"),
                                    ("interface_version", "1.0.0", "legacy_audit_only")):
            original = self.row[field]
            self.row[field] = value
            result = self.result()
            self.assertIn(issue, result["reasons"])
            self.assertFalse(any(m["eligible"] for m in result["metrics"].values()))
            self.row[field] = original

    def test_recovery_is_independent(self):
        self.bundle["independent"]["resource_recovery_verdict"]="LOCKED_BY_UI"
        d=self.result()
        self.assertEqual(d["display"]["recovery"],"LOCKED_BY_UI")
        self.assertIn("resource_not_recovered",d["reasons"])
        self.assertTrue(d["display"]["verified"])
        self.assertEqual(d["metrics"]["elapsed_ns"]["value"],360)
        self.assertFalse(any(m["eligible"] for m in d["metrics"].values()))

    def test_preserve_mismatched_original_instead_of_reporting_missing(self):
        original = dict(file="2.png", sha256=digest(png(2)))
        self.bundle["frames"][2]["sha256"]="0"*64
        self.export()
        self.binding["desktop"]["captures"]={"2":original}
        self.write("manifest",encoded(self.policy))
        result = imported.pack(self.root/"rows",self.root/"manifest",self.root,self.root/"sealed")
        display = result["decisions"][0]["display"]
        self.assertEqual(display["verdict"],"CORRELATION_FAILED")
        self.assertIn("frame_digest_or_path",display["reasons"])
        self.assertEqual(imported.replay(self.root/"sealed"),result)

    def test_reconnection_after_new_window(self):
        window=self.bundle["display_binding"]
        window.update(window_launch_state="RECONNECTED_SAME_INSTANCE")
        self.assertEqual(desktop.sequence(self.bundle)[1],"reconnect_no_counters")
        window.update(surfaceflinger_frame_start=1,surfaceflinger_frame_end=1)
        self.assertEqual(desktop.sequence(self.bundle),("CORRELATION_FAILED","reconnect_no_progress"))
        window.update(surfaceflinger_frame_start=1,surfaceflinger_frame_end=5)
        self.assertEqual(desktop.sequence(self.bundle)[1],"reconnect_stale_frames")
        window.update(surfaceflinger_frame_start=0)
        self.assertTrue(self.result()["display"]["natural"])


class RawExportTests(unittest.TestCase):
    def test_value_correspondence_and_frozen_membership(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp)
            raw=b"WORKLOAD\tcopy\tPASS\t5\t0\t1\t600\t400\t50\t70\t80\t90\t0\t0\t-\n"
            (root/"source.tsv").write_bytes(raw)
            ref=dict(file="source.tsv",line=1,sha256=digest(raw))
            row=dict(interface_version="1.1.0",schema=2,case="workload.copy",operation_id="one",
                     provenance="archived_20261221",source="clean_boot",scenario="android.host-only",
                     rounds=5,attempts=5,succeeded=5,rc=0,content_ok=True,elapsed_ns=600,cpu_ns=400,
                     p50_ns=50,p95_ns=70,p99_ns=80,max_ns=90,residual_pin_pages=0,residual_vmlck_kb=0,
                     evidence_map=dict(workload_row=ref))
            policy=dict(operations=["one"],tail="one",record_audit=dict(one=dict(origin=row["evidence_map"])))
            result,=admission.admit([row],root,policy)
            self.assertFalse(result["source_check"]["errors"])
            self.assertFalse(result["metrics"]["elapsed_ns"]["eligible"])
            for key in ("elapsed_ns","cpu_ns","p99_ns","rc","attempts","succeeded"):
                changed=dict(row,**{key:row[key]+100})
                result,=admission.admit([changed],root,policy)
                self.assertIn("raw_mismatch:"+key,result["source_check"]["errors"])
                self.assertNotIn(key,result["source_check"]["verified"])
            changed=dict(row,operation_id="two")
            result,=admission.admit([changed],root,policy)
            self.assertIn("unplanned_operation",result["source_check"]["errors"])
            self.assertIn("missing_extra_or_reordered",result["reasons"])
            result,=admission.admit([dict(row,elapsed_ns=700)],root)
            self.assertIn("raw_mismatch:elapsed_ns",result["source_check"]["errors"])
            self.assertIn("unplanned_operation",result["source_check"]["errors"])

    def test_rebuild_diagnostic_times_from_named_sources(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp)
            samples = [f"# CMA10_SAMPLE round={i} pin_ret=1 pin_elapsed_us={v}" for i,v in enumerate((8,4,5),1)]
            samples.append("CASE\tcma_10_delay\tverdict=SUCCESS\tok_rounds=3/3")
            samples.extend(["# PIN_FAST_BENCHMARK: Time: get:3 put:2 us", "ok 1 ioctl status 0"])
            raw = "\n".join(samples).encode()
            (root/"raw").write_bytes(raw)
            for field, line, case, rc in (("race_runner_case",4,"kmod.cma_10_delay",1),
                                          ("gup_test_tap",6,"gup_test.pin_fast_benchmark",0)):
                ref = dict(file="raw",sha256=digest(raw),line=line)
                row = dict(operation_id="one",case=case,elapsed_ns=5100,attempts=1,rc=rc,evidence_map={field:ref})
                result,=admission.admit([row],root)
                self.assertIn("raw_mismatch:elapsed_ns",result["source_check"]["errors"])
                result,=admission.admit([dict(row,elapsed_ns=5000)],root)
                self.assertEqual(result["source_check"]["verified"]["elapsed_ns"],5000)

    def test_cold_boot_reuse_is_not_a_new_attempt(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp)
            row,policy=positive(root)
            retry=dict(row, operation_id="second",round_id="new-boot")
            decisions=admission.admit([row,retry],root,policy)
            self.assertTrue(all("repeated_boot" in d["reasons"] for d in decisions))

    def test_original_json_bytes_are_pinned(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp)
            row,policy=positive(root)
            for key in ("records.jsonl","manifest.json"):
                (root/"source").write_bytes(encoded(row))
                (root/"policy").write_bytes(encoded(policy))
                path=root/("new-"+key)
                imported.pack(root/"source",root/"policy",root,path)
                file=path/key
                file.write_bytes(file.read_bytes()+b" ")
                with self.assertRaisesRegex(ValueError,"evidence_digest"):
                    imported.replay(path)
