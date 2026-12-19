"""Node automation CRs for the POV kickoff page: PerfectScale bin-packing and Karpenter automation.

Both live in the same two custom resources of the psc-autoscaler chart (v1.0.89,
charts/psc-autoscaler/crds), so they are generated as one set:

  ClusterNodeGroupAutomationConfig  cluster-scoped, exactly one per cluster. Holds the bin-packing
                                    safety settings every node group shares (a node group cannot
                                    lift a block set here) and the kill switches. Bin packing and
                                    Karpenter automation are Disabled at this scope, so nothing
                                    drains or changes outside the node groups with their own file.
  NodeGroupAutomationConfig         cluster-scoped, one per node group (targetRef kind NodePool on
                                    Karpenter, NodeGroup otherwise). Turns bin packing on for that
                                    group (DryRun by default) and, for a Karpenter NodePool,
                                    Karpenter automation with the restrictions ticked on the page:
                                    PerfectScale's "selected NodePools only" setup.

Semantics follow docs.perfectscale.io (bin-packing automation, Karpenter automation): bin packing
needs agent v1.0.77+; Karpenter automation needs agent v1.0.84+, exporter v1.1.31+ and
karpenter.sh/v1 NodePools; restrictions are opt-in and a NodePool's set replaces the cluster's;
instance family and generation changes work only with an AWS EC2NodeClass.

Same contract as pov.py: Python renders every YAML piece (comments wrapped to WIDTH), the browser
only reassembles them. node_bundle() and JS_NODE's psNode() assemble the same pieces the same way;
a test runs both under node and compares them byte-for-byte across many settings. Pieces are
arrays of lines, and JS newlines come from String.fromCharCode(10), never an escaped newline after a
key (verify.py's leak scanner reads that as a drive path).
"""
import re

from .pov import API, _cm, _kv, _para, q
from .util import plural, slug, usd

BP_AGENT, K_AGENT, K_EXPORTER = "1.0.77", "1.0.84", "1.1.31"
SUPPORTED = {"karpenter": "Karpenter", "cluster_autoscaler": "cluster autoscaler"}
# The four restrictions PerfectScale documents for Karpenter automation, in the order the docs list
# them. The CRD carries three more (consolidateAfter, instanceTypes, terminationGracePeriod) that the
# docs do not describe yet; they are left out rather than guessed at.
RESTR = ("disruptionBudgets", "consolidationPolicy", "instanceFamilies", "instanceGenerations")
AWS_ONLY = ("instanceFamilies", "instanceGenerations")
RESTR_NOTE = {"disruptionBudgets": "the NodePool's disruption budgets",
              "consolidationPolicy": "WhenEmpty or WhenEmptyOrUnderutilized",
              "instanceFamilies": "instance families (AWS EC2NodeClass only)",
              "instanceGenerations": "instance generations (AWS EC2NodeClass only)"}
# Which restriction lets PerfectScale act on each kind of recommendation model.diff_karpenter_config
# finds. Kinds with no restriction (limits, consolidateAfter, instance types) stay a hand edit.
REC_RESTR = {"consolidation_policy": "consolidationPolicy", "instance_family_modernization": "instanceFamilies",
             "instance_generation_flexibility": "instanceGenerations"}
REC_LABEL = {"consolidation_policy": "consolidationPolicy", "consolidate_after": "consolidateAfter",
             "limits_cpu": "limits.cpu", "limits_memory": "limits.memory",
             "instance_family_modernization": "instance families", "instance_category_change": "instance categories",
             "instance_generation_flexibility": "instance generations", "instance_type_pinning_prevention": "instance types",
             "static_nodepool_detection": "instance types", "instance_type_values_changed": "instance types"}

# Conservative POV defaults. Where they differ from PerfectScale's own default the page says so:
# evictBarePods (PerfectScale: true, which deletes ownerless pods for good) and the three blocks
# (PerfectScale: all false).
DEFAULTS = {"bp": True, "karp": True, "mode": "DryRun", "pools": [], "kpools": [],
            "evict": False, "hostpath": False, "jobs": False, "minsize": False, "ann": True,
            "ks": True, "gpu": True, "ed": True, "pdb": False, "cp": True, "protect": [], "nodes": [],
            "dnd": "30m", "freq": "", "restr": ["disruptionBudgets", "consolidationPolicy"], "xpools": []}

L = lambda s: s.rstrip("\n").split("\n")  # noqa: E731

# The spec fields of both CRDs, from the psc-autoscaler chart v1.0.89 (smartHeadroom left out: never
# generated here). Leaves are "str", "bool", "int"; [x] is a list of x; {"*": x} a map; "object" an
# opaque object (a label selector). schema_errors() checks generated files against it, so tests and
# verify.py need no chart download. Re-derive it from charts/psc-autoscaler/crds on a chart upgrade.
_TC = {"consolidationMaxAutomationFrequency": "str",
       "maintenanceWindow": {d: ["str"] for d in ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")}}
_LS = [{"key": "str", "value": "str", "allowAutomation": "bool"}]
_RS = {r: {"enabled": "bool"} for r in ("consolidateAfter", "consolidationPolicy", "disruptionBudgets", "instanceFamilies",
                                        "instanceGenerations", "instanceTypes", "terminationGracePeriod")}
_BP = {"operational": {"automationMode": "str", "evictBarePods": "bool", "labelSelectors": _LS},
       "karpenter": {"doNotDisruptFor": "str"},
       "safety": {"allowHostPath": "bool", "allowRunningJobs": "bool", "allowAtMinSize": "bool", "blockOnPodAnnotations": {"*": "str"},
                  "block": {"kubeSystemPods": "bool", "gpuNodes": "bool", "diskEmptyDirPods": "bool"},
                  "pdbOverride": {"enabled": "bool", "respectGracePeriod": "bool"},
                  "protectedPodSelectors": ["object"], "excludedNodeSelectors": ["object"]}}
SCHEMA = {
    "ClusterNodeGroupAutomationConfig": {"automation": {
        "operational": {"cleanUpAutomation": "bool", "timeConstraints": _TC, "labelSelectors": _LS,
                        "stopAllAutomation": "bool", "maxConcurrentApplies": "int"},
        "karpenter": {"operational": {"automationMode": "str", "cleanUpAutomation": "bool", "timeConstraints": _TC,
                                      "labelSelectors": _LS, "stopAllAutomation": "bool", "restrictions": _RS}},
        "binpacking": _BP}},
    "NodeGroupAutomationConfig": {"targetRef": {"kind": "str", "name": "str"}, "automation": {
        "operational": {"timeConstraints": _TC, "labelSelectors": _LS},
        "karpenter": {"operational": {"automationMode": "str", "timeConstraints": _TC, "labelSelectors": _LS, "restrictions": _RS}},
        "binpacking": _BP}},
}
MODES = {"Enabled", "Disabled", "DryRun"}


def schema_errors(doc):
    """Every field of a parsed document that the CRD does not define or types differently, plus the
    two rules the schema states in prose: one targetRef with kind and name, and a known mode."""
    errs = []
    kind = (doc or {}).get("kind")
    if doc.get("apiVersion") != API or kind not in SCHEMA:
        return [f"not a node automation CR: {doc.get('apiVersion')} {kind}"]

    def walk(v, t, path):
        if isinstance(t, dict):
            if not isinstance(v, dict):
                return errs.append(f"{path}: expected a map")
            for k, x in v.items():
                if k in t:
                    walk(x, t[k], f"{path}.{k}")
                elif "*" in t:
                    walk(x, t["*"], f"{path}.{k}")
                else:
                    errs.append(f"{path}.{k}: not in the CRD")
        elif isinstance(t, list):
            if not isinstance(v, list):
                return errs.append(f"{path}: expected a list")
            for i, x in enumerate(v):
                walk(x, t[0], f"{path}[{i}]")
        else:
            ok = {"str": isinstance(v, str), "bool": isinstance(v, bool), "int": isinstance(v, int) and not isinstance(v, bool),
                  "object": isinstance(v, dict)}[t]
            if not ok:
                errs.append(f"{path}: expected {t}, got {v!r}")
            if path.endswith("automationMode") and v not in MODES:
                errs.append(f"{path}: {v!r} is not Enabled, Disabled or DryRun")
    walk(doc.get("spec") or {}, SCHEMA[kind], kind + ".spec")
    if kind == "NodeGroupAutomationConfig":
        tr = (doc.get("spec") or {}).get("targetRef") or {}
        if not tr.get("name") or tr.get("kind") not in ("NodePool", "NodeGroup"):
            errs.append("targetRef needs kind NodePool or NodeGroup and a name")
    return errs


def _vt(v):
    return tuple(int(x) for x in re.findall(r"\d+", v or ""))


def k8s_name(s):
    """A metadata.name (DNS subdomain) from a node group id: lowercase, [a-z0-9.-], 200 at most."""
    return re.sub(r"[^a-z0-9.-]+", "-", str(s).lower()).strip("-.")[:200].strip("-.") or "nodegroup"


def _b(ind, key, off, on):
    """Both renderings of one boolean line: [false, true], each (value, comment) -> lines."""
    out = []
    for v, c in ((False, off), (True, on)):
        if isinstance(c, tuple):                     # (comment above, inline comment)
            out.append(L(_cm(ind, c[0]) + _kv(ind, f"{key}: {'true' if v else 'false'}", c[1])))
        else:
            out.append(L(_kv(ind, f"{key}: {'true' if v else 'false'}", c)))
    return out


def pieces(cluster, prepared, karp_present):
    gen = f"# Cluster: {cluster}\n# From the POV automation kickoff page prepared {prepared}.\n"
    tail = ("# Nothing has been applied. Review, then apply with:\n#   kubectl apply -f <this file>\n")
    P = {
        "chead": L("# PerfectScale node automation - cluster settings\n# Bin packing: __BP__\n"
                   + ("# Karpenter automation: __KARP__\n" if karp_present else "") + gen
                   + _para("Required once per cluster, and only one is allowed per cluster. If the cluster already "
                           "has one (kubectl get clusternodegroupautomationconfig), merge these settings into it "
                           "instead: applying this file replaces a config of the same name.",
                           "Nothing drains or changes from this file alone. Bin packing"
                           + (" and Karpenter automation are Disabled here and run" if karp_present else " is Disabled here and runs")
                           + " only on the node groups that have their own file under "
                           "nodegroups/. Apply this file first, then those.")
                   + tail),
        "ctop": L(f"---\napiVersion: {API}\nkind: ClusterNodeGroupAutomationConfig\nmetadata:\n"
                  "  name: cluster-nodegroup-automation\nspec:\n  automation:\n    operational:\n"
                  + _kv(6, "stopAllAutomation: false", "kill switch: true pauses all node automation")
                  + _kv(6, "cleanUpAutomation: false", "true stops node automation and reverts it")),
        "ckarp": L("    karpenter:\n"
                   + _cm(6, "Disabled at cluster scope: PerfectScale's \"selected NodePools only\" setup. Each "
                            "NodePool ticked on the kickoff page has its own file with automationMode: Enabled.")
                   + "      operational:\n        automationMode: Disabled\n        stopAllAutomation: false\n"
                   + _kv(8, "cleanUpAutomation: false", "true reverts every NodePool it changed")),
        "cbpoff": L("    binpacking:\n      operational:\n"
                    + _kv(8, "automationMode: Disabled", "bin packing not included from the kickoff page")),
        "cbp": L("    binpacking:\n"
                 + _cm(6, "Disabled at cluster scope on purpose: a node group's own setting takes precedence, so "
                          "bin packing runs only on the node groups with a file under nodegroups/. The safety "
                          "settings below apply to every node group, and a node group cannot lift a block set here.")
                 + "      operational:\n        automationMode: Disabled\n"),
        "safety": ["      safety:"],
        "ann": L(_cm(8, "A node running a pod with one of these annotations is skipped.")
                 + "        blockOnPodAnnotations:\n          karpenter.sh/do-not-disrupt: \"true\"\n"
                 + "          cluster-autoscaler.kubernetes.io/safe-to-evict: \"false\"\n"),
        "block": L(_kv(8, "block:", "a node group cannot lift a block set here")),
        "prot": L(_cm(8, "A node running a pod with these labels is skipped.") + "        protectedPodSelectors:\n"),
        "excl": L(_cm(8, "A node with these labels is never drained.") + "        excludedNodeSelectors:\n"),
        "cp": L("          - matchExpressions:\n              - key: node-role.kubernetes.io/control-plane\n"
                "                operator: Exists\n"),
        "ghead": L("# PerfectScale node automation - one node group\n# Node group: __NG__\n# Autoscaler: __AS__\n"
                   "# Bin packing: __BP__\n"),
        "gheadk": ["# Karpenter automation: __KA__"],
        "ggen": L(gen + _para("Apply the cluster settings file first: this node group inherits its safety "
                              "settings. targetRef.name must match the Node Group column of PerfectScale's Node "
                              "group view.")),
        "gdry": L(_para("DryRun: PerfectScale records what it would drain and moves nothing. Read its decisions "
                        "with kubectl get nodeautomationstatuses, then set automationMode to Enabled.")),
        "gen": L(_para("Enabled: PerfectScale moves pods off underused nodes in this group so the autoscaler can "
                       "remove them, within the cluster file's safety settings.")),
        "gk": L(_para("Karpenter automation patches this NodePool, and PerfectScale then owns the fields it "
                      "automates. If Argo CD or Flux manages NodePools, ignore /spec/disruption/budgets, "
                      "/spec/disruption/consolidationPolicy and /spec/template/spec/requirements there, or they "
                      "will be reverted. To undo: cleanUpAutomation: true in the cluster settings file.")),
        "gtail": L(tail),
        # Explicit exclusion of a node group: Disabled at node group scope, which takes precedence over
        # the cluster settings (docs: "automationMode: Disabled  # stops draining this node group").
        "gxhead": L("# PerfectScale node automation - node group exclusion\n# Node group: __NG__\n"
                    "# Autoscaler: __AS__\n" + gen
                    + _para("targetRef.name must match the Node Group column of PerfectScale's Node group view.")),
        "gxn": L(_para("Keeps bin packing off this node group whatever the cluster settings say: PerfectScale "
                       "never drains its nodes. Delete this config to hand the group back to the cluster settings.")),
        "gxk": L(_para("Keeps PerfectScale node automation off this NodePool whatever the cluster settings say: "
                       "bin packing never drains its nodes and Karpenter automation never patches it. Delete this "
                       "config to hand it back to the cluster settings.")),
        "gxbp": L("    binpacking:\n      operational:\n"
                  + _kv(8, "automationMode: Disabled", "never drain this node group")),
        "gxka": L("    karpenter:\n      operational:\n"
                  + _kv(8, "automationMode: Disabled", "never patch this NodePool")),
        "gbp": ["    binpacking:", "      operational:"],
        "gmode": {"DryRun": L(_kv(8, "automationMode: DryRun", "records decisions, moves nothing")),
                  "Enabled": L(_kv(8, "automationMode: Enabled", "drains underused nodes in this group"))},
        "gdnd": L("      karpenter:\n"
                  + _cm(8, "Marks a node karpenter.sh/do-not-disrupt while PerfectScale drains it, so Karpenter "
                           "does not act on it mid-drain. Any non-empty value turns it on; PerfectScale's example "
                           "uses 30m.")),
        "gka": L("    karpenter:\n      operational:\n"
                 + _kv(8, "automationMode: Enabled", "PerfectScale may patch this NodePool")),
        "gfreq": L("        timeConstraints:\n"
                   + _cm(10, "At most one change to this NodePool per interval (PerfectScale's default: 30m).")),
        "grestr": L(_cm(8, "Only the fields set to true are automated. These replace any restrictions in the "
                           "cluster file.") + "        restrictions:\n"),
        "r": {r: [L(_kv(10, f"{r}:", RESTR_NOTE[r]) + f"            enabled: {v}\n") for v in ("false", "true")]
              for r in RESTR},
        "b": {
            "evict": _b(8, "evictBarePods", "pods with no controller are skipped",
                        ("WARNING: pods with no controller are deleted for good, not recreated.", None)),
            "hostpath": _b(8, "allowHostPath", "skip nodes running pods with hostPath volumes",
                           "nodes running hostPath pods may be drained"),
            "jobs": _b(8, "allowRunningJobs", "skip nodes running Job pods",
                       "nodes running Job pods may be drained"),
            "minsize": _b(8, "allowAtMinSize", "cluster autoscaler: skip a group at its minimum",
                          "cluster autoscaler: drain a group at its minimum"),
            "ks": _b(10, "kubeSystemPods", "kube-system pods may be moved", "skip nodes running kube-system pods"),
            "gpu": _b(10, "gpuNodes", "GPU nodes may be drained", "never drain GPU nodes"),
            "ed": _b(10, "diskEmptyDirPods", "emptyDir pods may be moved", "skip nodes running emptyDir pods"),
            "pdb": [L("        pdbOverride:\n" + _kv(10, "enabled: false", "PodDisruptionBudgets are respected")
                      + _kv(10, "respectGracePeriod: true", "pods keep their termination grace period")),
                    L("        pdbOverride:\n"
                      + _cm(10, "WARNING: deletes pods despite their PodDisruptionBudget once eviction stays "
                                "refused for 2 minutes.")
                      + "          enabled: true\n"
                      + _kv(10, "respectGracePeriod: true", "pods keep their termination grace period"))],
        },
    }
    return P


def node_data(cfg, f):
    """What the node section and psNode need for one cluster: the long-lived node groups with their
    idle, blockers and Karpenter recommendations, the pieces, and the prerequisites the cluster
    snapshot confirms."""
    T = cfg["thresholds"]
    thr = T["pool_idle_min_usd"]
    pools = (f.get("pools") or {}).get("long_lived") or []
    unev = f.get("unevictable") or {}
    codes = unev.get("codes") or {}
    by_pool = unev.get("by_pool") or {}
    sn = f.get("snapshot") or {}
    karp_snap = bool((sn.get("summary") or {}).get("karpenter"))
    karp_present = karp_snap or any(p.get("autoscaler") == "karpenter" for p in pools)
    cloud = (f.get("cloud") or cfg.get("cloud") or "").lower()
    seen, out = set(), []
    for p in pools:
        nm = k8s_name(p["id"])
        while nm in seen:
            nm = (nm + "-x")[:200]
        seen.add(nm)
        a = p.get("autoscaler") or "unknown"
        karp = a == "karpenter"
        kind = "NodePool" if karp else "NodeGroup"
        bl = sorted(((codes.get(c) or {}).get("label") or c.replace("_", " "), n) for c, n in (by_pool.get(p["id"]) or {}).items())
        kch = p.get("karpenter_changes") or []
        recs = [f"{REC_LABEL.get(c['kind'], c['kind'])}: {c.get('from')} -> {c.get('to')}" for c in kch]
        if p.get("rec"):
            recs.append(f"instance type {p['machine']} -> {p['rec']['to']} (saves about {usd(p['rec']['save'])}/mo)")
        need = sorted({REC_RESTR[c["kind"]] for c in kch if c["kind"] in REC_RESTR}, key=RESTR.index)
        top = (f"---\napiVersion: {API}\nkind: NodeGroupAutomationConfig\nmetadata:\n  name: {q(nm)}\nspec:\n"
               "  targetRef:\n"
               + _kv(4, f"kind: {kind}", "a Karpenter NodePool" if karp else "a node group, not Karpenter")
               + _kv(4, f"name: {q(p['id'])}", "as PerfectScale shows it")
               + "  automation:\n")
        idle_pct = (p["idle_o"] / p["cost_o"]) if p.get("cost_o") else 0
        out.append({
            "id": p["id"], "name": nm, "file": f"nodegroups/{nm}-nodegroup-automation-config.yaml",
            "autoscaler": a, "as_label": SUPPORTED.get(a, a.replace("_", " ") or "unknown"),
            "supported": a in SUPPORTED, "karp": karp, "kind": kind, "machine": p.get("machine"),
            "spot": bool(p.get("spot")), "gpu": bool(p.get("gpu")), "flexed": bool(p.get("flexed")),
            "nodes": [p.get("nodes_min"), p.get("nodes_avg"), p.get("nodes_max")],
            "idle": p["idle"], "cost": p["cost"], "idle_pct": idle_pct, "blockers": bl, "recs": recs, "need": need,
            "bp_default": a in SUPPORTED and p["idle"] >= thr and not p.get("gpu"),
            "k_default": karp and (bool(need) or p["idle"] >= thr),
            "top": L(top),
            "rec_lines": (L("# PerfectScale recommends for this node group:\n"
                            + "".join(f"#   {x}\n" for x in recs)) if recs else []),
        })
    pr = sn.get("prerequisites") or {}
    agent, exp = pr.get("agent"), pr.get("exporter")
    return {
        "slug": slug(f["name"]), "cloud": cloud, "aws": cloud == "aws", "karp_present": karp_present,
        "karp_snapshot": karp_snap, "thr": thr, "pools": out, "restr": list(RESTR), "aws_only": list(AWS_ONLY),
        "prereq": {"snapshot": sn.get("latest"), "agent": agent, "exporter": exp,
                   "bp_agent": bool(agent) and _vt(agent) >= _vt(BP_AGENT),
                   "k_agent": bool(agent) and _vt(agent) >= _vt(K_AGENT),
                   "k_exporter": bool(exp) and _vt(exp) >= _vt(K_EXPORTER)},
        "defaults": dict(DEFAULTS, pools=[p["id"] for p in out if p["bp_default"]],
                         kpools=[p["id"] for p in out if p["k_default"]]),
        "P": pieces(f["name"], cfg["prepared"], karp_present),
    }


def _pl(n, w):
    return f"{n} {w}{'' if n == 1 else 's'}"


def node_bundle(D, S):
    """[(file name, documents, text)]: the cluster settings file, then one file per node group with
    bin packing or Karpenter automation ticked, or excluded (S["xpools"]: a Disabled config at the
    same path; an exclusion wins over a tick and needs no prerequisite). Mirrors JS_NODE's psNode()
    line for line."""
    P = D["P"]
    b = lambda k: P["b"][k][1 if S[k] else 0]  # noqa: E731
    J = lambda a: "\n".join(a) + "\n"  # noqa: E731
    rep = lambda a, m: [_rep(x, m) for x in a]  # noqa: E731
    bp = set(S["pools"]) if S["bp"] else set()
    kp = set(S["kpools"]) if S["karp"] else set()
    xp = set(S.get("xpools") or ())
    bp, kp = bp - xp, kp - xp
    ps = [p for p in D["pools"] if p["id"] in xp or (p["id"] in bp and p["supported"]) or (p["id"] in kp and p["karp"])]
    nb = sum(1 for p in ps if p["id"] in bp and p["supported"])
    nk = sum(1 for p in ps if p["id"] in kp and p["karp"])
    lab = lambda xs: [y for k, v in xs for y in ("          - matchLabels:", "              " + q(k) + ": " + q(v))]  # noqa: E731
    c = rep(P["chead"], {"__BP__": (S["mode"] + " on " + _pl(nb, "node group") + " (their own files)") if S["bp"] and nb else "not included",
                         "__KARP__": ("Enabled on " + _pl(nk, "NodePool") + " (their own files)") if S["karp"] and nk else "not included"})
    c += P["ctop"] + (P["ckarp"] if D["karp_present"] else [])
    if S["bp"]:
        c += P["cbp"] + b("evict") + P["safety"] + b("hostpath") + b("jobs") + b("minsize") + (P["ann"] if S["ann"] else [])
        c += P["block"] + b("ks") + b("gpu") + b("ed") + b("pdb")
        if S["protect"]:
            c += P["prot"] + lab(S["protect"])
        if S["cp"] or S["nodes"]:
            c += P["excl"] + (P["cp"] if S["cp"] else []) + lab(S["nodes"])
    else:
        c += P["cbpoff"]
    out = [(D["slug"] + "-cluster-nodegroup-automation-config.yaml", 1, J(c))]
    for p in ps:
        if p["id"] in xp:
            g = rep(P["gxhead"], {"__NG__": p["id"], "__AS__": p["as_label"]}) + (P["gxk"] if p["karp"] else P["gxn"])
            g += P["gtail"] + p["top"] + P["gxbp"] + (P["gxka"] if p["karp"] else [])
            out.append((p["file"], 1, J(g)))
            continue
        ob, ok = p["id"] in bp and p["supported"], p["id"] in kp and p["karp"]
        g = rep(P["ghead"], {"__NG__": p["id"], "__AS__": p["as_label"], "__BP__": S["mode"] if ob else "not included for this node group"})
        if p["karp"]:
            g += rep(P["gheadk"], {"__KA__": "Enabled" if ok else "not included for this NodePool"})
        g += P["ggen"] + p["rec_lines"] + ((P["gdry"] if S["mode"] == "DryRun" else P["gen"]) if ob else []) + (P["gk"] if ok else [])
        g += P["gtail"] + p["top"]
        if ob:
            g += P["gbp"] + P["gmode"][S["mode"]] + b("evict")
            if p["karp"]:
                g += P["gdnd"] + ["        doNotDisruptFor: " + q(S["dnd"])]
        if ok:
            g += P["gka"]
            if S["freq"]:
                g += P["gfreq"] + ["          consolidationMaxAutomationFrequency: " + q(S["freq"])]
            g += P["grestr"]
            for r in D["restr"]:
                g += P["r"][r][1 if (r in S["restr"] and (D["aws"] or r not in D["aws_only"])) else 0]
        out.append((p["file"], 1, J(g)))
    return out


def _rep(s, m):
    for k, v in m.items():
        s = s.replace(k, v)
    return s


JS_NODE = """function psNode(D,S){var P=D.P,NL=String.fromCharCode(10);
function J(a){return a.join(NL)+NL}
function rep(a,m){return a.map(function(x){Object.keys(m).forEach(function(k){x=x.split(k).join(m[k])});return x})}
function pl(n,w){return n+' '+w+(n===1?'':'s')}
function b(k){return P.b[k][S[k]?1:0]}
function lab(xs){var o=[];xs.forEach(function(kv){o.push('          - matchLabels:');o.push('              '+JSON.stringify(kv[0])+': '+JSON.stringify(kv[1]))});return o}
var xp={};(S.xpools||[]).forEach(function(i){xp[i]=1});
var bp={},kp={};if(S.bp)S.pools.forEach(function(i){if(!xp[i])bp[i]=1});if(S.karp)S.kpools.forEach(function(i){if(!xp[i])kp[i]=1});
var ps=D.pools.filter(function(p){return xp[p.id]||(bp[p.id]&&p.supported)||(kp[p.id]&&p.karp)});
var nb=ps.filter(function(p){return bp[p.id]&&p.supported}).length,nk=ps.filter(function(p){return kp[p.id]&&p.karp}).length;
var c=rep(P.chead,{'__BP__':S.bp&&nb?S.mode+' on '+pl(nb,'node group')+' (their own files)':'not included',
 '__KARP__':S.karp&&nk?'Enabled on '+pl(nk,'NodePool')+' (their own files)':'not included'});
c=c.concat(P.ctop,D.karp_present?P.ckarp:[]);
if(S.bp){c=c.concat(P.cbp,b('evict'),P.safety,b('hostpath'),b('jobs'),b('minsize'),S.ann?P.ann:[]);
 c=c.concat(P.block,b('ks'),b('gpu'),b('ed'),b('pdb'));
 if(S.protect.length)c=c.concat(P.prot,lab(S.protect));
 if(S.cp||S.nodes.length)c=c.concat(P.excl,S.cp?P.cp:[],lab(S.nodes))}
else c=c.concat(P.cbpoff);
var out=[{name:D.slug+'-cluster-nodegroup-automation-config.yaml',docs:1,text:J(c)}];
ps.forEach(function(p){if(xp[p.id]){out.push({name:p.file,docs:1,text:J(rep(P.gxhead,{'__NG__':p.id,'__AS__':p.as_label}).concat(p.karp?P.gxk:P.gxn,P.gtail,p.top,P.gxbp,p.karp?P.gxka:[]))});return}
 var ob=!!(bp[p.id]&&p.supported),ok=!!(kp[p.id]&&p.karp);
 var g=rep(P.ghead,{'__NG__':p.id,'__AS__':p.as_label,'__BP__':ob?S.mode:'not included for this node group'});
 if(p.karp)g=g.concat(rep(P.gheadk,{'__KA__':ok?'Enabled':'not included for this NodePool'}));
 g=g.concat(P.ggen,p.rec_lines,ob?(S.mode==='DryRun'?P.gdry:P.gen):[],ok?P.gk:[],P.gtail,p.top);
 if(ob){g=g.concat(P.gbp,P.gmode[S.mode],b('evict'));if(p.karp)g=g.concat(P.gdnd,['        doNotDisruptFor: '+JSON.stringify(S.dnd)])}
 if(ok){g=g.concat(P.gka);if(S.freq)g=g.concat(P.gfreq,['          consolidationMaxAutomationFrequency: '+JSON.stringify(S.freq)]);
  g=g.concat(P.grestr);D.restr.forEach(function(r){var on=S.restr.indexOf(r)>=0&&(D.aws||D.aws_only.indexOf(r)<0);g=g.concat(P.r[r][on?1:0])})}
 out.push({name:p.file,docs:1,text:J(g)})});
return out}"""

# Runs inside JS_UI's closure (pov.js_ui() splices it in), so it shares D, show(), key(), OUT, pl()
# and m(). Settings come from the node section's controls; prerequisites gate each half.
JS_NODE_UI = """var NR=document.getElementById('nodesec');
var KEYRX=/^([a-z0-9]([-a-z0-9.]*[a-z0-9])?\\/)?[A-Za-z0-9]([-A-Za-z0-9_.]*[A-Za-z0-9])?$/,VALRX=/^([A-Za-z0-9]([-A-Za-z0-9_.]*[A-Za-z0-9])?)?$/;
function nodeLabels(t,what,errs){var o=[];t.split(/[,\\s]+/).map(function(x){return x.trim()}).filter(Boolean).forEach(function(x){
 var i=x.indexOf('='),k=i<0?x:x.slice(0,i).trim(),v=i<0?'':x.slice(i+1).trim();
 if(i<0||!KEYRX.test(k)||k.length>253||!VALRX.test(v)||v.length>63)errs.push(what+': "'+x+'" is not key=value with a valid label key and value.');else o.push([k,v])});return o}
function nodeOn(id){var el=document.getElementById(id);return !!(el&&el.checked&&!el.disabled)}
function nodeVal(id){var el=document.getElementById(id);return el?el.value.trim():''}
function nodeTicked(cls){return [].slice.call(document.querySelectorAll('input.'+cls)).filter(function(c){return c.checked&&!c.disabled}).map(function(c){return c.value})}
function nodeS(){if(!NR)return null;var errs=[],N=D.node;
 var S={bp:nodeOn('nbon')&&nodeOn('nbagent'),karp:!!N.karp_present&&nodeOn('nkon')&&nodeOn('nkagent')&&nodeOn('nkexp')&&nodeOn('nkv1'),
  mode:nodeVal('nbmode')==='Enabled'?'Enabled':'DryRun',pools:nodeTicked('nbck'),kpools:nodeTicked('nkck'),xpools:nodeTicked('nxck'),
  evict:nodeOn('nbevict'),hostpath:nodeOn('nbhost'),jobs:nodeOn('nbjobs'),minsize:nodeOn('nbmin'),ann:nodeOn('nbann'),
  ks:nodeOn('nbks'),gpu:nodeOn('nbgpu'),ed:nodeOn('nbed'),pdb:nodeOn('nbpdb'),cp:nodeOn('nbcp'),
  protect:nodeLabels(nodeVal('nbprot'),'Protected pods',errs),nodes:nodeLabels(nodeVal('nbnodes'),'Excluded nodes',errs),
  dnd:nodeVal('nbdnd')||'30m',freq:nodeVal('nkfreq'),restr:nodeTicked('nkr')};
 if(!/^[0-9A-Za-z]{1,16}$/.test(S.dnd))errs.push('doNotDisruptFor: letters and digits only, such as 30m.');
 if(S.freq&&!/^([0-9]+(h|m|s))+$/.test(S.freq))errs.push('Change frequency: a duration such as 30m or 1h.');
 S.errs=errs;return S}
function nodeArg(){var S=nodeS();if(!S)return null;var o={};Object.keys(S).forEach(function(k){if(k!=='errs')o[k]=S[k]});return o}
function nodeUpd(){if(!NR)return;var S=nodeS(),N=D.node,st=document.getElementById('nodestate'),er=document.getElementById('nodeerr');
 er.textContent=S.errs.join(' ');
 var nb=S.bp?N.pools.filter(function(p){return p.supported&&S.pools.indexOf(p.id)>=0}).length:0,
  nk=S.karp?N.pools.filter(function(p){return p.karp&&S.kpools.indexOf(p.id)>=0}).length:0,msg=[];
 msg.push(S.bp?('Bin packing: '+S.mode+' on '+pl(nb,'node group')+'.'):(nodeOn('nbon')?'Bin packing is not included until the agent prerequisite is ticked.':'Bin packing: not included.'));
 if(N.karp_present)msg.push(S.karp?('Karpenter automation: Enabled on '+pl(nk,'NodePool')+'.'):(nodeOn('nkon')?'Karpenter automation is not included until all three of its prerequisites are ticked.':'Karpenter automation: not included.'));
 var nx=S.xpools.length;if(nx)msg.push('Excluded: '+pl(nx,'node group')+' (a Disabled config each).');
 st.textContent=msg.join(' ');document.getElementById('gennode').disabled=!!S.errs.length||!(nb+nk+nx);stale()}
// Include and Exclude are mutually exclusive on a row: ticking one clears the other.
function nodeRow(c){var tr=c.closest('tr');if(!tr||!c.checked)return;var other=c.classList.contains('nxck')?'input.nbck,input.nkck':'input.nxck';
 [].slice.call(tr.querySelectorAll(other)).forEach(function(o){o.checked=false})}
if(NR){[].slice.call(NR.querySelectorAll('input,select')).forEach(function(el){el.addEventListener(el.type==='checkbox'||el.tagName==='SELECT'?'change':'input',function(){if(el.type==='checkbox')nodeRow(el);nodeUpd()})});
 [['nbpall','nbck',1],['nbpnone','nbck',0],['nkpall','nkck',1],['nkpnone','nkck',0]].forEach(function(x){var bt=document.getElementById(x[0]);if(bt)bt.addEventListener('click',function(){
  [].slice.call(document.querySelectorAll('input.'+x[1])).forEach(function(c){var xc=c.closest('tr').querySelector('input.nxck');if(!c.disabled&&!(x[2]&&xc&&xc.checked))c.checked=!!x[2]});nodeUpd()})});
 document.getElementById('gennode').addEventListener('click',function(){var S=nodeS();if(!S||S.errs.length)return;var fs=psNode(D.node,S);if(fs.length<2)return;
  show('node',fs,'The cluster settings file plus '+pl(fs.length-1,'node group file')+'. Apply the cluster settings file first.'+(S.bp?' Bin packing starts in '+S.mode+'.':''),D.slug+'-node-automation-crds.zip')});
 nodeUpd()}"""


def _chk(on, disabled=False):
    return (" checked" if on else "") + (" disabled" if disabled else "")


def render_section(cfg, f, N):
    """The node automation section of the kickoff page."""
    from .render import e
    pools = N["pools"]
    head = "<h2>Node automation: bin packing and Karpenter</h2>"
    if not pools:
        return head + ("<p class=mut>No long-lived node group in this cluster, so there is nothing for bin packing or "
                       "Karpenter automation to act on here.</p>")
    idle = sum(p["idle"] for p in pools)
    sup = [p for p in pools if p["supported"]]
    kp = [p for p in pools if p["karp"]]
    P = [head, "<div id=nodesec>",
         f"<p>Right-sizing frees pod requests, but the bill falls only when nodes leave. This cluster has "
         f"{plural(len(pools), 'long-lived node group')} carrying {usd(idle)}/mo of idle capacity. PerfectScale's "
         "<b>bin packing</b> moves pods off underused nodes so the autoscaler can remove them: on Karpenter it deletes "
         "the NodeClaim, and on the cluster autoscaler it leaves the node cordoned for the autoscaler to remove. "
         "Other setups get detection only."
         + (" <b>Karpenter automation</b> patches the NodePools you tick, within the restrictions you allow: "
            "disruption budgets, consolidation policy and, on AWS, instance families and generations." if N["karp_present"] else "")
         + "</p><p class=mut>Generated as one set: a single cluster settings file (one is allowed per cluster) and "
         "one file per ticked node group. Bin packing starts in DryRun, so PerfectScale records what it would drain "
         "and moves nothing until you switch a group to Enabled.</p>"]
    pr = N["prereq"]
    sn = pr.get("snapshot")
    when = f"{sn[:10]} {sn[11:13]}:{sn[14:16]} UTC" if sn else ""
    if sn:
        a = (f"automation agent {pr['agent']}" if pr.get("agent") else "no PerfectScale automation agent found")
        x = (f"exporter {pr['exporter']}" if pr.get("exporter") else "no PerfectScale exporter found")
        k = ("Karpenter NodeClaims found" if N["karp_snapshot"] else "no Karpenter NodeClaims found")
        P.append(f"<p class=snapnote>From the cluster snapshot of {e(when)}: {e(a)}; {e(x)}; {e(k)}.</p>")
    P.append("<h3>Prerequisites</h3><p class=mut>"
             + ("Boxes the snapshot confirms start ticked; ask about the rest. " if sn else "Ask the customer, then tick. ")
             + "Each half is generated only once its boxes are ticked.</p><div class=hpapre>"
             f"<label><input type=checkbox id=nbagent{_chk(pr['bp_agent'])}> PerfectScale automation agent v{BP_AGENT} "
             "or later (required for bin packing)</label>")
    if N["karp_present"]:
        P.append(f"<label><input type=checkbox id=nkagent{_chk(pr['k_agent'])}> Automation agent v{K_AGENT} or later "
                 "(required for Karpenter automation)</label>"
                 f"<label><input type=checkbox id=nkexp{_chk(pr['k_exporter'])}> PerfectScale exporter v{K_EXPORTER} or "
                 "later (required for Karpenter automation)</label>"
                 "<label><input type=checkbox id=nkv1> NodePools use the karpenter.sh/v1 API (required for Karpenter "
                 "automation; kubectl get nodepools.v1.karpenter.sh)</label>")
    P.append("</div>")
    # ---- node groups
    rows = []
    for p in pools:
        n = p["nodes"]
        nodes = "/".join("-" if v is None else (f"{v:.0f}" if isinstance(v, (int, float)) else str(v)) for v in n)
        bl = ", ".join(f"{c} {lbl}" for lbl, c in p["blockers"]) or "-"
        rec = "; ".join(p["recs"]) or "-"
        if p["need"]:
            rec += " (needs " + ", ".join(p["need"]) + ")"
        why = "" if p["supported"] else " title='Detection only: bin packing acts on Karpenter or the cluster autoscaler'"
        cells = (f"<td><input type=checkbox class=nbck value='{e(p['id'])}'{_chk(p['bp_default'], not p['supported'])}{why}></td>")
        if N["karp_present"]:
            cells += (f"<td><input type=checkbox class=nkck value='{e(p['id'])}'{_chk(p['k_default'], not p['karp'])}></td>"
                      if p["karp"] else "<td class=mut>-</td>")
        flags = [x for x, on in (("GPU", p["gpu"]), ("spot", p["spot"]), ("never scaled", not p["flexed"])) if on]
        rows.append(f"<tr{' class=ndet' if not p['supported'] else ''}>{cells}<td><b>{e(p['id'])}</b>"
                    + (f" <span class=mut>{e(', '.join(flags))}</span>" if flags else "")
                    + f"</td><td>{e(p['as_label'])}{'' if p['supported'] else ' (detection only)'}</td><td>{e(p['machine'] or '-')}</td>"
                    f"<td class=num>{e(nodes)}</td><td class=num data-v='{p['idle']:.2f}'>{usd(p['idle'])}/mo "
                    f"<span class=mut>({p['idle_pct'] * 100:.0f}%)</span></td><td>{e(bl)}</td><td>{e(rec)}</td>"
                    f"<td><input type=checkbox class=nxck value='{e(p['id'])}' aria-label='Exclude {e(p['id'])}'></td></tr>")
    kh = "<th>Karpenter</th>" if N["karp_present"] else ""
    P.append("<h3>Node groups</h3><p class=mut>Ticked by default: node groups on a supported autoscaler with at least "
             f"{usd(N['thr'])}/mo of idle, GPU groups left for you to decide"
             + ("; Karpenter automation on NodePools with that much idle or a recommendation one of the restrictions below "
                "lets PerfectScale apply" if N["karp_present"] else "")
             + ". Blockers are the pods PerfectScale found that stop a node from draining: bin packing skips those "
             "nodes until they are fixed. Nodes are min/average/max over the window. <b>Exclude</b> writes a Disabled "
             "config for the group, so no cluster-wide setting can ever drain or change it.</p>"
             "<p><button type=button id=nbpall>Tick all for bin packing</button> <button type=button id=nbpnone>Untick all</button>"
             + (" <button type=button id=nkpall>Tick all for Karpenter</button> <button type=button id=nkpnone>Untick all</button>"
                if N["karp_present"] else "")
             + "</p><div class=tw><table class=sort id=nodetbl><thead><tr><th>Bin packing</th>" + kh
             + "<th>Node group</th><th>Autoscaler</th><th>Machine</th><th>Nodes</th><th>Idle</th><th>Blockers</th>"
             "<th>PerfectScale recommendation</th><th>Exclude</th></tr></thead><tbody>" + "".join(rows) + "</tbody></table></div>")
    # ---- bin-packing settings
    d = DEFAULTS
    any_ca = any(p["autoscaler"] == "cluster_autoscaler" for p in sup)

    def cb(id_, on, text, note=""):
        return (f"<label><input type=checkbox id={id_}{_chk(on)}> {text}"
                + (f" <span class=mut>{note}</span>" if note else "") + "</label>")
    P.append("<h3>Bin packing settings</h3><div class=hpapre>"
             + cb("nbon", d["bp"], "<b>Include bin packing</b>")
             + "<label>Mode <select id=nbmode><option value=DryRun selected>DryRun: record decisions, move nothing"
               "</option><option value=Enabled>Enabled: drain underused nodes</option></select></label></div>"
             "<p class=mut>Safety settings go in the cluster file and apply to every node group. The starting values "
             "are conservative POV choices; where PerfectScale's own default differs, it is noted.</p><div class=hpapre>"
             + cb("nbevict", d["evict"], "Evict pods with no controller",
                  "(PerfectScale's default is on. Such pods are deleted for good, not recreated.)")
             + cb("nbks", d["ks"], "Skip nodes running kube-system pods", "(PerfectScale's default: off)")
             + cb("nbgpu", d["gpu"], "Never drain GPU nodes", "(PerfectScale's default: off)")
             + cb("nbed", d["ed"], "Skip nodes running pods with emptyDir volumes", "(PerfectScale's default: off)")
             + cb("nbann", d["ann"], "Skip nodes running pods annotated karpenter.sh/do-not-disrupt or "
                  "cluster-autoscaler.kubernetes.io/safe-to-evict: \"false\"")
             + cb("nbcp", d["cp"], "Never drain control-plane nodes")
             + cb("nbhost", d["hostpath"], "Allow draining nodes with hostPath pods", "(default: off)")
             + cb("nbjobs", d["jobs"], "Allow draining nodes running Job pods", "(default: off)")
             + (cb("nbmin", d["minsize"], "Cluster autoscaler: drain node groups at their minimum size", "(default: off)")
                if any_ca else f"<input type=checkbox id=nbmin hidden{_chk(d['minsize'])}>")
             + cb("nbpdb", d["pdb"], "Override PodDisruptionBudgets",
                  "(WARNING: deletes pods despite their PDB after 2 minutes of refused eviction. Default: off.)")
             + "</div><div class=hpagrid>"
             "<label class=hpaf><span>Protected pods (label key=value, comma-separated)</span>"
             "<input type=text id=nbprot placeholder='app=payments'></label>"
             "<label class=hpaf><span>Excluded nodes (label key=value, comma-separated)</span>"
             "<input type=text id=nbnodes placeholder='workload-tier=critical'></label>"
             + ("<label class=hpaf><span>Karpenter: doNotDisruptFor while draining</span>"
                f"<input type=text id=nbdnd value='{e(d['dnd'])}'></label>" if any(p["karp"] for p in sup) else "")
             + "</div>")
    if N["karp_present"]:
        rb = "".join(
            f"<label><input type=checkbox class=nkr value={r}{_chk(r in d['restr'] and (N['aws'] or r not in AWS_ONLY), r in AWS_ONLY and not N['aws'])}> "
            f"{r}: {RESTR_NOTE[r]}</label>" for r in RESTR)
        P.append("<h3>Karpenter automation settings</h3><div class=hpapre>"
                 + cb("nkon", d["karp"], "<b>Include Karpenter automation</b> on the ticked NodePools")
                 + "</div><p class=mut>Restrictions are opt-in: PerfectScale changes only the fields ticked here, on "
                 "each ticked NodePool. Instance family and generation changes need an AWS EC2NodeClass"
                 + ("" if N["aws"] else f"; this cluster runs on {e(N['cloud'] or 'an unknown cloud')}, so they stay off")
                 + ". If Argo CD or Flux manages NodePools, the customer must ignore the automated fields there, or they "
                 "will be reverted.</p><div class=hpapre>" + rb + "</div><div class=hpagrid>"
                 "<label class=hpaf><span>Change frequency per NodePool (blank: PerfectScale's 30m)</span>"
                 "<input type=text id=nkfreq placeholder='30m'></label></div>")
    P.append("<div class=ctl><button type=button id=gennode class=go>Generate node automation CRDs</button>"
             "<span id=nodestate class=mut></span></div><p id=nodeerr class=warn></p></div>")
    return "".join(P)
