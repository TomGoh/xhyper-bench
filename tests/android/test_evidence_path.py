"""Evidence-level controls exercised independently of the fixture's reported verdict."""
from copy import deepcopy
from pathlib import Path
import unittest

from xhyper_bench.android import campaign, design, plugin
from xhyper_bench.files import read_json, digest, encoded
from xhyper_bench.planning import Registry, resolve_plan, PlanError
from xhyper_bench.reporting import admission, desktop

from .fixture import REPO


class CampaignTests(unittest.TestCase):
    def setUp(self):
        self.inv = read_json(REPO / "examples/android/inventory.example.json")
        self.registry = Registry()
        plugin.register(self.registry, state_root=Path("."))
        self.builds = list(self.inv["artifact_sets"])
        self.policy = read_json(REPO/"examples/android/cold-series.json")

    def test_permutation_coverage_and_diagnostic_only(self):
        author = campaign.generate(self.inv, **self.policy)
        plan = resolve_plan(author,self.inv,self.registry)
        self.assertEqual(len(plan["slots"]),54)
        for i,block in enumerate(author["blocks"]):
            versions = [author["variants"][k]["artifact_set"] for k in block["variant_order"]]
            self.assertEqual(versions[::3],self.builds[i:] + self.builds[:i])
            self.assertEqual(len(set(block["variant_order"])),9)
        author["analysis_set"]="primary"
        with self.assertRaises(PlanError):
            resolve_plan(author,self.inv,self.registry)

    def test_public_cold_receipts_survive_without_local_paths(self):
        rule = self.policy["policy"]
        rule["kind"] = "device"
        cold = dict(boot_id="f", block_id="b", batch_id=rule["batch_id"],
                    kernel="k", cold_boot=True, kind="device")
        case = dict(case_id="c", parameters={"seed": 42})
        docs = dict(cold_record=cold, release_manifest={k:rule[k] for k in ("images","conditions","releases")},
                    calibration=dict(source="device_measured", batch_id=rule["batch_id"], verified_cases=[case]))
        state = dict(cold, receipts={k:encoded(v).decode() for k,v in docs.items()},
                     cold_record_sha256=digest(encoded(cold)))
        for key in ("release_manifest", "calibration"):
            rule[key+"_sha256"] = digest(encoded(docs[key]))
        slot = dict(case_id="c", parameters=dict(seed=42, baseline=encoded(rule).decode()))
        campaign.verify_receipts(slot, state)
        with self.assertRaises(ValueError):
            campaign.verify_receipts(slot, dict(state,boot_id="stale"))
        for key in docs:
            with self.assertRaises(ValueError):
                campaign.verify_receipts(slot, dict(state, receipts=dict(state["receipts"], **{key:"{}"})))
        slot["parameters"]["seed"] += 1
        with self.assertRaises(ValueError):
            campaign.verify_receipts(slot, state)

    def test_wrong_frontend_or_image(self):
        for field in ("frontend", "image", "calibration"):
            spec = deepcopy(self.policy)
            rules = spec["policy"]
            if field=="frontend":
                rules["conditions"]["frontend_group"]="headless_minimal_linux"
            if field=="image":
                next(iter(rules["images"].values()))["boot"]="0"*64
            if field=="calibration":
                rules["calibration_sha256"]=None
            with self.subTest(field=field),self.assertRaises(PlanError):
                resolve_plan(campaign.generate(self.inv, **spec),self.inv,self.registry)

    def test_integrity_and_unconfirmed_content(self):
        log = {"event":dict(line=2,elapsed_us=34)}
        row = dict(kernel="a"*40,operation_id="a",case="kmod.event",evidence=dict(line=2),elapsed_ns=34000)
        self.assertEqual(admission.fixture([row], log, "a"*40, 1), "ACCEPT")
        self.assertEqual(admission.fixture([dict(row,elapsed_ns=34)],log,"a"*40,1),"REJECT_unit")
        self.assertEqual(admission.fixture([row,row],log,"a"*40,2),"REJECT_duplicate")
        self.assertIn("capacity_not_touched",admission.semantic_errors(
            dict(scenario="openharmony.vm",succeeded=524288,touched_pages=24576)))
        self.assertIn("unbound_drains",admission.semantic_errors(dict(drains=1,drains_source="kp")))
        self.assertIn("mixed_residual_units",admission.semantic_errors(dict(residual=3)))


class DesktopTests(unittest.TestCase):
    def setUp(self):
        package="com.android.virtualization.vmlauncher"
        self.bundle=dict(boot_id="one",operation_id="op",instance=dict(vm_instance_id="i",vm_fd_verified=True,
                         crosvm_pid=5,crosvm_starttime_ticks=1),assistance_records=[],
                         components=dict(frontend_package=package),frontend_group="system_vmlauncher",
                         guest_processes=dict(exact_names=["com.ohos.launcher"]),
                         display_binding=dict(window_launch_state="COLD",display_service_registered=True,viewer_or_surface_attached=True,
                         surface_bound_to_instance=True,disconnected_text_seen=False,focused_window=package),
                         frames=[dict(frame_id=str(i),instance_id="i",new=True,roi_content_changed=True,
                                      host_monotonic_s=i*3,sf_frame_number=i,semantic_state=value)
                                 for i,value in enumerate(desktop.CONTENT)],
                         actions=[dict(step=step,before_frame=str(i),after_frame=str(i+1),rc=0,
                                       input_source="host_input_inject",host_monotonic_start_s=i*3+1,
                                       host_monotonic_end_s=i*3+2,focused_window_before=package,
                                       foreground_ability_after="com.ohos."+("settings" if i in (1,2)
                                                                             else "launcher")+".MainAbility")
                                  for i,step in enumerate(desktop.STEPS)])

    def test_separate_assistance_and_input(self):
        self.assertEqual(desktop.check(self.bundle),"CONFIRMED_NATURAL")
        self.assertEqual(desktop.check(dict(self.bundle,assistance_records=["wake"])),"CONFIRMED_ASSISTED")
        self.bundle["actions"][1]["input_source"]="guest_uinput_inject"
        self.assertEqual(desktop.check(self.bundle),"MIXED_INPUT")
        for action in self.bundle["actions"]:
            action["input_source"] = "guest_uinput_inject"
        self.assertEqual(desktop.check(self.bundle),"CONFIRMED_GUEST_INJECT_ONLY")

    def test_negative_frames_and_commands(self):
        for key,patch in (("frames",dict(instance_id="other")),("actions",dict(rc=None)),
                          ("frames",dict(roi_content_changed=False)),("frames",dict(classification="black")),
                          ("frames",dict(sf_frame_number=0)),("actions",dict(rc=1)),
                          ("actions",dict(focused_window_before="other")),
                          ("actions",dict(foreground_ability_after="applauncher_service"))):
            bundle=deepcopy(self.bundle)
            bundle[key][2].update(patch)
            self.assertFalse(desktop.check(bundle).startswith("CONFIRMED"))

    def test_judged_frames_must_match_originals(self):
        from tempfile import TemporaryDirectory

        bundle = self.bundle
        bundle.update(round_id="round", provenance="device_measured")
        row = {k: bundle[k] for k in ("operation_id", "round_id", "boot_id", "frontend_group",
                                    "provenance", "instance")}
        row["before"] = dict(components=dict(crosvm="1"*64, frontend_apk="2"*64))
        bundle["components"].update(crosvm_sha256="1"*64, frontend_apk_sha256="2"*64)
        judge = dict(row, desktop_interaction_verdict="CONFIRMED_NATURAL", display_connection_verdict="CONNECTED",
                     correlation_verdict="OK", input_verdict="OK", frames_verdict="NEW_VALID", assisted=False,
                     surface_bound=True, frame_count_valid_new=5, frames_detail=[])
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for frame in bundle["frames"]:
                # Stand-ins test correlation with a trusted pixel verdict, not image classification.
                data = b"\x89PNG\r\n\x1a\n" + frame["frame_id"].encode()
                frame.update(sha256=digest(data), file=frame["frame_id"]+".png")
                (root/frame["file"]).write_bytes(data)
                judge["frames_detail"].append(dict(frame_id=frame["frame_id"], own_new=True,
                    unchanged=False, clock_only=False, pixel_metrics=dict(sha256=digest(data),non_black_ratio=1)))
            fact = dict(bundle=bundle, judge=judge)
            trusted = dict(desktop_judge_sha256=digest(encoded(judge)))
            # Embedded, unversioned producer claims have no raw document binding.
            self.assertFalse(admission._display(root, fact, row, trusted))
            judge["assisted"] = True
            self.assertFalse(admission._display(root, fact, row, trusted))
            judge["assisted"] = False
            (root/"3.png").write_bytes(b"changed")
            self.assertFalse(admission._display(root, fact, row, trusted))
