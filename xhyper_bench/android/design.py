"""将公共探针绑定到角色，区分同版干扰、内核交叉和 Guest 前台实验。"""
from collections import defaultdict
from itertools import product

from ..files import digest, encoded
from ..planning import PlanError
from ..workloads import coexistence, probes

HOST = "android.host-only"
RESIDENT = "android.resident"
COEXIST = "android.coexistence"
CROSS = "android.kernel-matrix"
SECONDARY = "android.secondary"
MODES = ("absent", "idle", "memory")
VARIABLE = ("kernel", "boot", "kernel_notes")
COMMON = ("xhyper", "manager", "config", "toolchain", "system", "host_probe")
GUEST = ("guest", "guest_probe", "guest_notes", "vm_config", "crosvm")


def roles(slot):
    role = slot["roles"][0]
    other = "guest" if role == "host" else "host"
    return role, other, slot["variant_conditions"].get(other + ".mode", "absent")


def workload(slot):
    name = "host." + slot["case_id"].split(".", 2)[2]
    params = {k: v for k, v in slot["parameters"].items() if not k.startswith("peer_") and k != "baseline"}
    return name, probes.validate(name, params)


def register(registry):
    for key, match in (("android", {}), ("android.d52", dict(platform_family="ums9632", model="d52")),
                       ("android.n80", dict(platform_family="pd2508", model="n80"))):
        settings = {}
        if match:
            settings["host.page_bytes"] = dict(type="integer", values=[4096], default=4096, enforcement="required")
        registry.profiles[key] = dict(version=1, match=dict(role="host", os="android", **match), settings=settings)
    registry.profiles["guest.openharmony"] = dict(version=1, match=dict(role="guest", os="openharmony"), settings={})
    registry.profiles["guest.v10"] = dict(version=1, match=dict(role="guest", os="linux", model="v10"), settings={})
    for scene in (HOST, COEXIST, RESIDENT, CROSS, SECONDARY):
        factors = {}
        if scene == SECONDARY:
            factors["host.mode"] = dict(type="enum", values=["idle", "memory"])
        elif scene != HOST:
            factors["guest.mode"] = dict(type="enum", values=list(MODES[1:] if scene == RESIDENT else MODES))
        if scene in (CROSS, HOST):
            factors.update({"host." + k: dict(type="string") for k in VARIABLE})
        controls = ["host.fixed", "host.page_bytes", "host.online", "host.ram_class", "host.product", "host.layout"]
        if scene not in (CROSS, HOST):
            controls.extend("host." + k for k in VARIABLE)
        if scene in (SECONDARY, RESIDENT):
            controls.extend(("guest.page_bytes", "guest.online"))
        policy = dict.fromkeys(controls, "must_match")
        window = "guest.window_verified" if scene == SECONDARY else "host.window_verified"
        policy[window] = "record_only"
        registry.scenarios[scene] = dict(
            roles=["host"] if scene == HOST else ["host", "guest"],
            independent_unit="guest_instance" if scene == SECONDARY else "host_boot",
            condition_policy={**policy, **dict.fromkeys(factors, "allowed_to_vary")},
            variant_conditions=factors)
    for namespace, role, scenes in (("host", "host", [HOST]), ("primary", "host", [COEXIST, RESIDENT, CROSS]),
                                    ("guest", "guest", [SECONDARY])):
        suite = []
        for name in coexistence.CASES:
            if name in probes.DIAGNOSTICS and namespace != "host":
                continue
            case = coexistence.descriptor(name, role)
            case_id = "android." + name.replace("host.", namespace + ".", 1)
            case["parameters"].update(peer_cpu=dict(type="integer", minimum=0, maximum=1023, default=1),
                                      peer_mib=dict(type="integer", minimum=1, maximum=128, default=8))
            case["parameters"]["baseline"] = dict(type="string", required=False)
            caps = {role: ["memory-probe" if ".memory." in name else "cpu-probe"]}
            if name in probes.DIAGNOSTICS:
                caps = {"host": ["gup-test-exclusive" if name == probes.PIN else
                                 "move-pages" if name == probes.MOVE else "io-uring-fixed"]}
                del case["parameters"]["peer_cpu"], case["parameters"]["peer_mib"]
            if role == "guest":
                caps["host"] = ["memory-progress"]
            if namespace == "primary":
                caps["guest"] = ["memory-progress"]
            for metric in case["metrics"].values():
                required = list(COMMON + VARIABLE + (GUEST if role == "guest" else ()))
                if name == "host.cpu.fixed":
                    required.append(role + "_hash_tool")
                metric["required_components"] = required
            case.update(adapter="android", roles=list(caps), capabilities=caps, scenarios=scenes)
            registry.cases[case_id, 1] = case
            if ".memory." in name and name not in probes.NODE_CASES and name not in probes.ACCOUNTED:
                suite.append(dict(case_id=case_id, case_version=1))
        registry.suites["android." + namespace + ".memory", 1] = suite


def validate_plan(plan):
    from .campaign import check_plan
    check_plan(plan)
    scene = plan["scenario"]
    unit = ("guest_instance" if scene == SECONDARY and "baseline" not in plan["slots"][0]["parameters"]
            else "host_boot")
    if plan["independent_unit"] != unit or plan["pairing"] != "paired":
        raise PlanError("expected same-device paired " + unit)
    modes = MODES if scene == CROSS else ()
    cells, fixed, builds = {}, set(), {}
    blocks = defaultdict(set)
    for slot in plan["slots"]:
        name, _ = workload(slot)
        if name in probes.DIAGNOSTICS and (scene != HOST or plan["analysis_set"] != "diagnostic"):
            raise PlanError("pin tests require a host-only diagnostic plan")
        if slot["profiles"]["host"]["id"] not in ("android", "android.d52", "android.n80"):
            raise PlanError("expected Android host")
        if slot["timeout_s"] > 120:
            raise PlanError("node observation budget exceeds 120s")
        artifact = slot["artifact"]
        parts = artifact.get("components", {})
        required = set(COMMON + VARIABLE + (() if scene == HOST else GUEST))
        role, _, mode = roles(slot)
        if slot["profiles"]["host"]["id"] == "android.n80":
            required.update(("host_cmdline","grub","fat"))
            if scene != HOST and slot["profiles"]["guest"]["id"] != "guest.v10":
                raise PlanError("expected a V10 launch record")
        if slot["profiles"].get("guest",{}).get("id") == "guest.v10":
            required.update(("guest_os","guest_cmdline","vm_args","vm_file","work_disk"))
        if name == "host.cpu.fixed":
            required.add(role + "_hash_tool")
        if not required <= parts.keys() or digest(encoded(parts)) != artifact["sha256"]:
            raise PlanError("missing components or invalid Android bundle")
        if any(slot["variant_conditions"].get("host." + k, parts[k]) != parts[k] for k in VARIABLE):
            raise PlanError("kernel factor differs from component")
        if scene == CROSS and "kernel" not in artifact.get("commits", {}):
            raise PlanError("matrix requires full kernel commits")
        commit = artifact.get("commits", {}).get("kernel")
        binding = (parts["kernel_notes"], parts["boot"], commit)
        if builds.setdefault(parts["kernel"], binding) != binding:
            raise PlanError("conflicting kernel identity")
        fixed.add((slot["target_id"], digest(encoded({k:v for k,v in parts.items() if k not in VARIABLE}))))
        variant = slot["variant_id"]
        cells[variant] = (parts["kernel"], mode)
        blocks[slot["block_id"]].add(variant)
    if len(fixed) != 1 or any(v != set(cells) for v in blocks.values()):
        raise PlanError("keep target and non-kernel components fixed and include every variant")
    if scene == RESIDENT and (len(cells) != 2 or {m for _,m in cells.values()} != {"idle","memory"}):
        raise PlanError("resident controls require idle and memory")
    if scene in (SECONDARY, RESIDENT, COEXIST) and len(builds) != 1:
        raise PlanError("interference requires one build")
    if scene == CROSS:
        if (len(builds) != 3 or any(len(set(col)) != 3 for col in zip(*builds.values()))
                or len(cells) != 9 or set(cells.values()) != set(product(builds, modes))):
            raise PlanError("expected three distinct kernels crossed with absent, idle and memory")
