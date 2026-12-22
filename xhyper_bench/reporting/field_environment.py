"""Read observed scheduling context independently of the foreground app label."""
import re


def _one(lines, prefix):
    matches = [line[len(prefix):].strip() for line in lines if line.startswith(prefix)]
    if len(matches) > 1:
        raise ValueError("ambiguous scheduling state")
    return matches[0] if matches else None


def _groups(text, threads):
    """Bind optional per-task observations to the same vCPU accounting interval."""
    if text is None:
        return {}
    groups = {}
    for chunk in re.split(r"(?m)^vcpu ", text)[1:]:
        identity, *lines = chunk.splitlines()
        cpu, tid, birth, last, priority, policy = identity.split()
        thread = threads[cpu]
        mask = _one(lines, "Cpus_allowed_list:")
        if (cpu in groups or int(tid) != thread["tid"] or int(birth) != thread["start"]
                or mask != thread["allowed"]):
            raise ValueError("vCPU placement identity mismatch")
        cgroups = {}
        for line in lines:
            m = re.fullmatch(r"[0-9]+:([^:]*):(/.*)", line)
            if m:
                for group in m[1].split(","):
                    cgroups[group or "unified"] = m[2]
        groups[cpu] = dict(cpu=int(last), priority=int(priority), policy=int(policy),
                           cpuset=cgroups.get("cpuset"), cpu_group=cgroups.get("cpu"),
                           unified=cgroups.get("unified"))
    if groups.keys() != threads.keys():
        raise ValueError("incomplete thread placement")
    return groups


def describe(raw):
    """Two point checks are not a continuous trace. Unknown remains explicit."""
    labels = []
    observed = []
    for bracket in ("before", "after"):
        env = raw["environment_" + bracket]["host"]
        labels.append(_one(env, "cpuset "))
        threads = raw["threads_" + bracket]["threads"]
        observed.append(_groups(raw.get("placement_" + bracket), threads))
    vcpus = {}
    for cpu, delta in raw["deltas"].items():
        task = raw["threads_before"]["threads"][cpu]
        pair = [obs.get(cpu) for obs in observed]
        last = [raw["threads_" + side]["threads"][cpu]["last"] for side in ("before","after")]
        stable = (task["allowed"].isdigit() and not delta["migrations"]
                  and all(n == int(task["allowed"]) for n in last)
                  and all(row is None or row["cpu"] == last[0] for row in pair))
        vcpus[cpu] = dict(host_cpu=last[0] if stable else None, allowed=task["allowed"],
                          migrations=delta["migrations"], wait_ns=delta["wait_ns"],
                          placement=pair, placement_matched=bool(pair[0] and pair[0] == pair[1]))
    return dict(process_cpuset=labels, vcpus=vcpus, frequency_controlled=None,
                interconnect_counters=None)
