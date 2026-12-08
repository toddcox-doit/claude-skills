#!/usr/bin/env python3
"""Port a PerfectScale automation CR file written for one cluster to another cluster.

  python3 crd_port.py SOURCE.yaml --to-cluster B --tenant-dir <tenant folder> [--out B.yaml]
  python3 crd_port.py SOURCE.yaml --to-cluster B --inventory snapshot.zip|workloads.jsonl|workloads.json
  ... --map events/StatefulSet/old-name=new-name     # adopt a renamed workload instead of commenting it out
  ... --map events/StatefulSet/old-name=new-0,new-1  # ...or several: one CR per workload

Every document is checked against the target cluster's workload inventory:

  ClusterAutomationConfig    carried over; comments that state a fact about the source cluster
                             (versions, "installed") are flagged, and the HPA block is checked against
                             the PerfectScale agent the target's snapshot shows
  NamespaceAutomationConfig  kept when the namespace exists on the target, else commented out
  WorkloadAutomationConfig   kept when the target has the same namespace / kind / name, else commented
                             out with the reason and any likely match (a renamed StatefulSet, the other
                             colour of a blue/green pair, the same name in another namespace). --map
                             adopts a match: targetRef and metadata.name are rewritten, the doc stays live.

Present workloads with siblings the source never mentioned (web-blue excluded, web-green also
running) are listed for a decision, never changed. Cluster names and UIDs in comments are rewritten
to the target's. The output is re-parsed before it is written, and a Markdown report goes beside it.

Inventory, newest first when --tenant-dir is given: the latest cluster snapshot zip in
<tenant>/data/snapshots/<cluster>/ (complete: Deployments, StatefulSets, DaemonSets, CronJobs, the
PerfectScale components), else a pscli/plan workloads-all.jsonl under <tenant>/data/*/<cluster>/.
"""
import argparse
import difflib
import json
import re
import sys
import zipfile
from datetime import date, datetime, timezone
from pathlib import Path

KINDS = {"deployments": "Deployment", "statefulSets": "StatefulSet", "daemonSets": "DaemonSet",
         "cronJobs": "CronJob", "rollouts": "Rollout", "jobs": "Job"}
COLOUR_RX = re.compile(r"-(blue|green|canary)$")
FACT_RX = re.compile(r"\bv?\d+\.\d+\.\d+\b|\binstalled\b|\bin the UI\b|\bon (one|a single) [A-Z]+ node\b", re.I)
NAME_RX = re.compile(r"^[a-z0-9]([-a-z0-9.]*[a-z0-9])?$")
STALE_DAYS = 7


# ------------------------------------------------------------------ inventory

class Inventory:
    def __init__(self, workloads, namespaces, source, taken=None, ps_components=None):
        self.w = workloads                      # {(ns, kind): {names}}
        self.ns = namespaces
        self.source, self.taken = source, taken
        self.ps = ps_components                 # {component: version} or None when unknown

    def has(self, ns, kind, name):
        return name in self.w.get((ns, kind), set())

    def matches(self, ns, kind, name):
        """Likely counterparts of a missing workload: same namespace and kind, close name; the other
        blue/green colour; the same name in another namespace or under another kind."""
        pool = sorted(self.w.get((ns, kind), set()))
        base = COLOUR_RX.sub("", name)
        out = [n for n in pool if COLOUR_RX.sub("", n) == base and n != name]
        out += [n for n in difflib.get_close_matches(name, pool, n=4, cutoff=0.6) if n not in out]
        # e.g. chi-clickhouse-events-0-0 -> chi-events-default-0-0 and -0-1: shares the distinctive tokens
        want = {t for t in re.split(r"[-.]", name) if len(t) > 2 and not t.isdigit()}
        scored = sorted(((len(want & set(re.split(r"[-.]", n))), n) for n in pool), key=lambda x: (-x[0], x[1]))
        out += [n for sc, n in scored if sc >= max(1, len(want) - 1) and n not in out]
        out = out[:4]
        elsewhere = sorted(f"{n2}/{k2}" for (n2, k2), names in self.w.items() if name in names and (n2, k2) != (ns, kind))
        return out, elsewhere

    def siblings(self, ns, kind, name, covered=()):
        base = COLOUR_RX.sub("", name)
        pool = self.w.get((ns, kind), set()) - set(covered)
        return sorted(n for n in pool if n != name and (COLOUR_RX.sub("", n) == base
                                                         or (len(base) > 4 and n.startswith(base.rsplit("-", 1)[0] + "-")
                                                             and difflib.SequenceMatcher(None, n, name).ratio() > 0.6)))


def _from_snapshot(doc, source, taken):
    c = doc.get("cluster") or doc
    w = {}
    for key, kind in KINDS.items():
        for o in c.get(key) or []:
            w.setdefault((o["namespace"], kind), set()).add(o["name"])
    ns = {p["namespace"] for p in c.get("pods") or []} | {n for n, _ in w}
    ps = {}
    for p in c.get("pods") or []:
        for x in p.get("containers") or []:
            img = x.get("image") or ""
            if "perfectscale" in img.lower():
                last = img.rsplit("/", 1)[-1]
                ps[last.split(":")[0]] = last.split(":")[1] if ":" in last else None
    return Inventory(w, ns, source, taken, ps)


def load_inventory(path):
    p = Path(path)
    if p.suffix == ".zip":
        with zipfile.ZipFile(p) as z:
            js = [i for i in z.infolist() if i.filename.endswith(".json")]
            if len(js) != 1:
                raise SystemExit(f"{p.name}: expected one snapshot JSON inside")
            doc = json.loads(z.read(js[0]))
        m = re.search(r"(\d{4}-\d{2}-\d{2})-(\d{2})-(\d{2})", p.name)
        taken = datetime.strptime(f"{m.group(1)} {m.group(2)}:{m.group(3)}", "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc) if m else None
        return _from_snapshot(doc, f"cluster snapshot {p.name}", taken)
    text = p.read_text()
    if p.suffix == ".jsonl":
        rows = [json.loads(l) for l in text.splitlines() if l.strip()]
    else:
        doc = json.loads(text)
        if isinstance(doc, dict) and "cluster" in doc:
            return _from_snapshot(doc, f"cluster snapshot {p.name}", None)
        rows = doc if isinstance(doc, list) else doc.get("data") or doc.get("items") or doc.get("workloads") or []
    w = {}
    for r in rows:
        ns, kind, name = r.get("namespace"), r.get("type") or r.get("kind"), r.get("name")
        if ns and kind and name and not ns.startswith("__"):
            w.setdefault((ns, kind), set()).add(name)
    taken = datetime.fromtimestamp(p.stat().st_mtime, timezone.utc)
    return Inventory(w, {n for n, _ in w}, f"workload list {p.name}", taken, None)


def find_inventory(tenant_dir, cluster):
    t = Path(tenant_dir).expanduser()
    zips = sorted((t / "data" / "snapshots" / cluster).glob("*_v*.zip"))
    if zips:
        return zips[-1]
    lists = sorted(t.glob(f"data/*/{cluster}/workloads-all.jsonl"), key=lambda q: q.stat().st_mtime)
    if lists:
        return lists[-1]
    raise SystemExit(f"no inventory for {cluster} under {t}/data: pull snapshots (snapshots.py) or collect first")


def cluster_uid(tenant_dir, cluster):
    for c in sorted(Path(tenant_dir).expanduser().glob("config/*.tenant.json")):
        try:
            for cl in json.loads(c.read_text()).get("clusters") or []:
                if cl.get("name") == cluster:
                    return cl.get("uid")
        except (OSError, ValueError):
            pass
    return None


# ------------------------------------------------------------------ documents

def split_docs(text):
    """(header, [doc text]) - header is whatever precedes the first '---'."""
    parts = re.split(r"(?m)^---[ \t]*\n", text)
    head, docs = parts[0], [d for d in parts[1:] if d.strip()]
    if not docs and head.strip():          # no separators at all: one document
        head, docs = "", [head]
    return head, docs


def fields(doc):
    """kind, metadata.name/namespace, targetRef kind/name from the layout the PerfectScale CRs use."""
    g = lambda rx: (m.group(1) if (m := re.search(rx, doc, re.M)) else None)  # noqa: E731
    meta = doc.split("\nmetadata:", 1)[1] if "\nmetadata:" in doc else ""
    meta = re.split(r"(?m)^\S", meta, maxsplit=1)[0]
    tr = doc.split("targetRef:", 1)[1] if "targetRef:" in doc else ""
    tr = "\n".join(l for l in tr.splitlines()[1:4] if l.startswith("      ") or l.startswith("    "))
    return {"kind": g(r"^kind:\s*(\S+)"),
            "name": (m.group(1) if (m := re.search(r'^  name:\s*"?([^"\s#]+)', meta, re.M)) else None),
            "namespace": (m.group(1) if (m := re.search(r'^  namespace:\s*"?([^"\s#]+)', meta, re.M)) else None),
            "t_kind": (m.group(1) if (m := re.search(r"^\s+kind:\s*(\S+)", tr, re.M)) else None),
            "t_name": (m.group(1) if (m := re.search(r'^\s+name:\s*"?([^"\s#]+)', tr, re.M)) else None)}


def comment_out(doc, why):
    lines = [f"# {l}" if l.strip() else "#" for l in doc.rstrip("\n").splitlines()]
    return "".join(f"# {w}\n" for w in why) + "\n".join(lines) + "\n"


def adopt(doc, old, new):
    """Point a WorkloadAutomationConfig at a renamed workload: targetRef.name and metadata.name."""
    doc = re.sub(rf'(?m)^(\s+name:\s*"?){re.escape(old)}("?\s*(#.*)?)$', rf"\g<1>{new}\g<2>", doc)
    return re.sub(rf'(?m)^(  name:\s*"?\S*?){re.escape(old)}', rf"\g<1>{new}", doc, count=1)


def facts_to_check(doc):
    return [l.strip() for l in doc.splitlines() if "#" in l and FACT_RX.search(l.split("#", 1)[1])]


# ------------------------------------------------------------------ port

def port(text, inv, to_cluster, from_cluster=None, to_uid=None, from_uid=None, maps=None, today=None):
    maps = maps or {}
    today = today or date.today().isoformat()
    head, docs = split_docs(text)
    rows, out_docs = [], []
    maps = {k: ([x.strip() for x in v.split(",") if x.strip()] if isinstance(v, str) else list(v)) for k, v in maps.items()}
    used_maps = set()
    snap = f"{inv.source}" + (f", {inv.taken:%Y-%m-%d %H:%M} UTC" if inv.taken else "")
    covered = {(f["namespace"], f["t_kind"]): set() for f in map(fields, docs)}
    for f in map(fields, docs):
        covered[(f["namespace"], f["t_kind"])].add(f["t_name"])
    for doc in docs:
        f = fields(doc)
        kind = f["kind"]
        if kind == "ClusterAutomationConfig":
            notes = [f"source-cluster fact to re-check: {x}" for x in dict.fromkeys(facts_to_check(doc))]
            hb = re.search(r"(?ms)^(\s+)hpa:\n(.*?)(?=^\1\S|\Z)", doc)
            hpa_on = bool(hb and re.search(r"automationMode:\s*Enabled", hb.group(2)))
            agent = None if inv.ps is None else next((v for k, v in inv.ps.items() if "autoscaler" in k or "agent" in k), None)
            if inv.ps is not None and agent is None:
                notes.append("no PerfectScale automation agent in the target's snapshot: automation (and HPA automation) "
                             "cannot run until it is installed" + (" - but this file enables HPA automation" if hpa_on else ""))
            elif agent:
                notes.append(f"PerfectScale automation agent {agent} found on the target")
            rows.append(("ClusterAutomationConfig", "-", "kept", notes))
            pre = "".join(f"# CHECK on {to_cluster}: " + (n.split(": ", 1)[1] + f"   <- written for {from_cluster or 'the source'}"
                                                          if n.startswith("source-cluster") else n) + "\n"
                          for n in notes if "re-check" in n or "agent" in n)
            out_docs.append(pre + doc)
            continue
        if kind == "NamespaceAutomationConfig":
            ns = f["namespace"]
            if ns in inv.ns:
                rows.append((kind, ns, "kept", []))
                out_docs.append(doc)
            else:
                why = [f"NOT ON {to_cluster}: namespace {ns} does not exist ({snap}) - commented out"]
                rows.append((kind, ns, "commented out", why))
                out_docs.append(comment_out(doc, why))
            continue
        if kind != "WorkloadAutomationConfig" or not f["t_kind"] or not f["t_name"]:
            rows.append((kind or "?", f.get("name") or "?", "kept (not checked)", ["not a workload-scoped CR"]))
            out_docs.append(doc)
            continue
        ns, tk, tn = f["namespace"], f["t_kind"], f["t_name"]
        ref = f"{ns}/{tk}/{tn}"
        if inv.has(ns, tk, tn):
            sib = inv.siblings(ns, tk, tn, covered.get((ns, tk), ()))
            notes = [f"also on {to_cluster}, not in the source file: {', '.join(sib)} - decide whether they get the same setting"] if sib else []
            rows.append(("WorkloadAutomationConfig", ref, "kept", notes))
            out_docs.append((f"# {to_cluster}: {ref} present ({snap})\n")
                            + "".join(f"# DECIDE: {n}\n" for n in notes) + doc)
            continue
        cand, elsewhere = inv.matches(ns, tk, tn)
        if ref in maps:
            used_maps.add(ref)
            for new in maps[ref]:
                if not inv.has(ns, tk, new):
                    raise SystemExit(f"--map {ref}={new}: {ns}/{tk}/{new} is not on {to_cluster} either")
            rows.append(("WorkloadAutomationConfig", ref, f"adapted -> {', '.join(maps[ref])}", [f"renamed on {to_cluster}"]))
            for new in maps[ref]:
                out_docs.append(f"# ADAPTED for {to_cluster}: {tn} is not there; {new} is ({snap})\n" + adopt(doc, tn, new))
            continue
        why = [f"NOT ON {to_cluster}: {ref} " + ("(namespace does not exist) " if ns not in inv.ns else "")
               + f"({snap}) - commented out"]
        if cand:
            why.append(f"possible match on {to_cluster}: {', '.join(cand)} - adopt with --map {ref}={','.join(cand)} "
                       "(keep only the names that should get this setting)")
        if elsewhere:
            why.append(f"the same name exists elsewhere on {to_cluster}: {', '.join(elsewhere)}")
        rows.append(("WorkloadAutomationConfig", ref, "commented out", why[1:] or ["not on the target"]))
        out_docs.append(comment_out(doc, why))
    head_out = head
    for a, b in ((from_cluster, to_cluster), (from_uid, to_uid)):
        if a and b:
            head_out = head_out.replace(a, b)
    unknown = set(maps) - used_maps
    if unknown:
        raise SystemExit(f"--map for workloads not missing from the file: {', '.join(sorted(unknown))}")

    live_w = sum(1 for d in out_docs if re.search(r"(?m)^kind:\s*WorkloadAutomationConfig", d))
    live = sum(1 for d in out_docs if re.search(r"(?m)^kind:\s*\S", d))
    # "then the 9 WorkloadAutomationConfigs": the count in a header comment follows what is live now
    head_out = re.sub(r"\b\d+(\s+WorkloadAutomationConfigs?)\b", lambda m: f"{live_w}{m.group(1)}", head_out)
    banner = (f"# Ported to {to_cluster} on {today} from the file written for {from_cluster or 'another cluster'}.\n"
              f"# Checked against {snap}: {live} live documents ({live_w} WorkloadAutomationConfigs), "
              f"{sum(1 for r in rows if r[2] == 'commented out')} source documents commented out (not on this cluster).\n")
    out = (head_out if head_out.endswith("\n") or not head_out else head_out + "\n") + banner + "".join(f"---\n{d if d.endswith(chr(10)) else d + chr(10)}" for d in out_docs)
    return out, rows


def check_output(text):
    """Every live document parses and none was lost in the rewrite."""
    try:
        import yaml
    except ImportError:
        return None
    docs = [d for d in yaml.safe_load_all(text) if d]
    for d in docs:
        if not isinstance(d, dict) or not d.get("kind") or not (d.get("metadata") or {}).get("name"):
            raise SystemExit(f"output has a malformed document: {str(d)[:120]}")
    return len(docs)


def report(rows, src, dst, to_cluster, inv):
    stale = inv.taken and (datetime.now(timezone.utc) - inv.taken).days > STALE_DAYS
    L = [f"# CRD port: {Path(src).name} -> {to_cluster}", "",
         f"Output: `{Path(dst).name}`. Inventory: {inv.source}"
         + (f", taken {inv.taken:%Y-%m-%d %H:%M} UTC" if inv.taken else "") + ".", ""]
    if stale:
        L += [f"**The inventory is {(datetime.now(timezone.utc) - inv.taken).days} days old.** Refresh it "
              "(`snapshots.py` in the tenant folder) and re-run before handing this over.", ""]
    L += ["| Document | Target | Result | Notes |", "|---|---|---|---|"]
    for k, ref, res, notes in rows:
        L.append(f"| {k} | `{ref}` | {res} | {'; '.join(notes) or '-'} |")
    dec = [(ref, n) for _, ref, _, notes in rows for n in notes if n.startswith(("also on", "possible match", "source-cluster", "no PerfectScale"))]
    if dec:
        L += ["", "## Decide before handing over", ""] + [f"- `{ref}`: {n}" for ref, n in dec]
    return "\n".join(L) + "\n"


def out_name(name, frm, to):
    """The source file name with the from-cluster's distinguishing token swapped for the target's
    (2026-12-02-east-enable-automation.yaml, prod-east-a1 -> prod-west-b2:
    <today>-west-enable-automation.yaml), else <stem>-<target>.yaml."""
    ft, tt = (frm or "").split("-"), to.split("-")
    out = None
    for i, tok in enumerate(ft):
        if i < len(tt) and tok != tt[i] and tok and re.search(rf"(^|[-_.]){re.escape(tok)}([-_.]|$)", name):
            out = re.sub(rf"(^|[-_.]){re.escape(tok)}(?=[-_.]|$)", lambda m: m.group(1) + tt[i], name, count=1)
            break
    out = out or f"{Path(name).stem}-{to}.yaml"
    return re.sub(r"^\d{4}-\d{2}-\d{2}", date.today().isoformat(), out)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("source")
    ap.add_argument("--to-cluster", required=True)
    ap.add_argument("--from-cluster", help="the cluster the source was written for (default: read from its first comment line)")
    ap.add_argument("--tenant-dir", help="tenant folder: inventory and cluster UIDs are found there")
    ap.add_argument("--inventory", help="snapshot .zip/.json or workloads .jsonl/.json for the target cluster")
    ap.add_argument("--map", action="append", default=[], metavar="NS/KIND/OLD=NEW")
    ap.add_argument("--out", help="default: <source with the from-cluster's short name replaced>, beside the source")
    a = ap.parse_args(argv)

    src = Path(a.source).expanduser()
    text = src.read_text()
    if not (a.inventory or a.tenant_dir):
        raise SystemExit("give --tenant-dir or --inventory")
    inv = load_inventory(a.inventory or find_inventory(a.tenant_dir, a.to_cluster))
    frm = a.from_cluster
    if not frm:
        m = re.search(r"\b([a-z0-9]+(?:-[a-z0-9]+){2,})\b", text.split("\n", 1)[0])
        frm = m.group(1) if m else None
    maps = {}
    for m in a.map:
        if "=" not in m or m.count("/") != 2:
            raise SystemExit(f"--map {m!r}: use NAMESPACE/KIND/OLD=NEW")
        k, v = m.split("=", 1)
        names = [x.strip() for x in v.split(",") if x.strip()]
        bad = [x for x in names if not NAME_RX.match(x)]
        if not names or bad:
            raise SystemExit(f"--map {m!r}: {bad or v!r} is not a Kubernetes name")
        maps[k] = names
    to_uid = cluster_uid(a.tenant_dir, a.to_cluster) if a.tenant_dir else None
    from_uid = cluster_uid(a.tenant_dir, frm) if a.tenant_dir and frm else None
    out, rows = port(text, inv, a.to_cluster, frm, to_uid, from_uid, maps)
    n = check_output(out)
    if a.out:
        dst = Path(a.out).expanduser()
    else:
        name = out_name(src.name, frm, a.to_cluster)
        dst = src.with_name(name)
    if dst.resolve() == src.resolve():
        raise SystemExit("refusing to overwrite the source file; pass --out")
    dst.write_text(out)
    rp = dst.with_suffix(".port-report.md")
    rp.write_text(report(rows, src, dst, a.to_cluster, inv))
    for k, ref, res, notes in rows:
        print(f"{res:<16} {k:<26} {ref}" + "".join(f"\n{'':<18}{x}" for x in notes))
    print(f"\nwrote {dst}" + (f" ({n} live documents, re-parsed OK)" if n is not None else ""))
    print(f"wrote {rp}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
