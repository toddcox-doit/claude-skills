"""Explicit exclusions (workload, namespace, node group) and the consolidated one-file output on the
POV kickoff page: what the builders write, that the browser builders match them byte-for-byte, and
that merging files changes nothing kubectl would end up with."""
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent)); sys.path.insert(0, str(HERE))
import fixtures  # noqa: E402
from psplan import model, nodeauto, pov  # noqa: E402
from psplan.config import Config  # noqa: E402

try:
    import yaml
except ImportError:
    yaml = None

NODE = shutil.which("node")
C, P = "prod-a", "2026-11-20"


def run_node(src):
    r = subprocess.run([NODE, "-e", src], capture_output=True, text=True, timeout=60)
    if r.returncode:
        raise AssertionError(r.stderr)
    return json.loads(r.stdout)


def objs(text):
    """{(kind, namespace, name): spec} for every document of a YAML text."""
    out = {}
    for d in yaml.safe_load_all(text):
        if d:
            m = d["metadata"]
            out[(d["kind"], m.get("namespace"), m["name"])] = d["spec"]
    return out


class T(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.cfg = Config.load(fixtures.make(cls.tmp))
        cls.F = model.load_all(cls.cfg, parallel=False)
        cls.prod = next(f for f in cls.F if f["name"] == C)
        cls.rows = cls.prod["pov"]["rows"]
        ws = []
        for name, typ, lane, jvm, pot in (("api", "Deployment", "controller", False, 40), ("hold", "Deployment", "held_out", False, 30),
                                           ("db", "StatefulSet", "stateful", False, 20), ("ds", "DaemonSet", "controller", False, 3)):
            x = fixtures.wl(name, "shop", typ, 100, pot, pot, 30); x.update(_lane=lane, _jvm=jvm, _hpa=None); ws.append(x)
        x = fixtures.wl("coredns", "kube-system", "Deployment", 10, 5, 5, 30); x.update(_lane="managed", _jvm=False, _hpa=None); ws.append(x)
        x = fixtures.wl("only-held", "vault", "Deployment", 10, 5, 5, 30); x.update(_lane="held_out", _jvm=False, _hpa=None); ws.append(x)
        cls.nss = model.pov_namespaces(ws, lambda v: v)["namespaces"] + cls.prod["pov"]["namespaces"]
        cls.D = pov.page_data(C, P, cls.rows, cls.nss)
        cls.M = cls.D["merge"]
        cls.types = list(model.POV_CR_TYPES)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    # ------------------------------------------------------------ exclusions
    @unittest.skipIf(yaml is None, "PyYAML not installed")
    def test_workload_exclusion_is_a_disabled_config_at_the_same_path(self):
        r1, r2 = self.rows[0], self.rows[1]
        files = {n: t for n, _, t in pov.bundle(C, P, self.rows, self.types, {r1["rank"], r2["rank"]}, excluded={r2["rank"]})}
        self.assertEqual(len(files), 3)                                   # prerequisite + include + exclusion
        t = files[pov.wl_file(r2)]
        self.assertTrue(t.startswith("# PerfectScale automation - workload exclusion\n"))
        (k, ns, nm), spec = next(iter(objs(t).items()))
        self.assertEqual((k, ns, nm), ("WorkloadAutomationConfig", r2["ns"], pov.cr_name(r2)))   # same object as enabling
        self.assertEqual(spec, {"targetRef": {"kind": r2["type"], "name": r2["name"]},
                                "automation": {"operational": {"automationMode": "Disabled"}}})
        self.assertNotIn("Enabled", t)
        # An excluded row needs no tick, and a type filtered out of scope is never written.
        only_x = pov.bundle(C, P, self.rows, self.types, set(), excluded={r1["rank"]})
        self.assertEqual(len(only_x), 2)
        self.assertEqual(len(pov.bundle(C, P, self.rows, ["NoSuchType"], None, excluded={r1["rank"]})), 1)

    @unittest.skipIf(yaml is None, "PyYAML not installed")
    def test_namespace_exclusion_covers_managed_and_held_namespaces(self):
        files = dict((n, t) for n, _, t in pov.bundle_ns(C, P, self.nss, ["shop"], self.types, excluded=["shop", "kube-system", "vault"]))
        self.assertEqual(sorted(files), sorted([f"{C}-cluster-automation-config.yaml", "namespaces/shop-namespace-automation-config.yaml",
                                                "namespaces/kube-system-namespace-automation-config.yaml",
                                                "namespaces/vault-namespace-automation-config.yaml"]))
        for ns in ("shop", "kube-system", "vault"):
            t = files[f"namespaces/{ns}-namespace-automation-config.yaml"]
            self.assertTrue(t.startswith("# PerfectScale automation - namespace exclusion\n"))     # exclusion beat the tick on shop
            self.assertEqual(objs(t), {("NamespaceAutomationConfig", ns, "namespace-automation-config"):
                                       {"automation": {"operational": {"automationMode": "Disabled"}}}})

    @unittest.skipIf(NODE is None, "node not installed")
    def test_browser_builders_with_exclusions_match_python(self):
        ranks = [r["rank"] for r in self.rows]
        wl = [(self.types, ranks[:5], ranks[3:8]), (["Deployment"], None, ranks[:2]), (self.types, [], ranks[-1:])]
        src = (pov.JS_BUILD + ";var D=" + json.dumps(self.D) + ";process.stdout.write(JSON.stringify(" + json.dumps(wl)
               + ".map(function(c){return psBuild(D,c[0],c[1],null,c[2])})))")
        for (s, tk, x), js in zip(wl, run_node(src)):
            py = pov.bundle(C, P, self.rows, s, None if tk is None else set(tk), excluded=set(x))
            self.assertEqual([[f["name"], f["docs"], f["text"]] for f in js], [list(v) for v in py])
        allns = [n["ns"] for n in self.nss if not n["managed"] and not n.get("held")]
        ns = [(allns, self.types, ["shop", "kube-system"]), (["shop"], ["Deployment"], ["vault"]), ([], self.types, [])]
        src = (pov.JS_BUILD_NS + ";var D=" + json.dumps(self.D) + ";process.stdout.write(JSON.stringify(" + json.dumps(ns)
               + ".map(function(c){return psBuildNs(D,c[0],c[1],null,c[2])})))")
        for (ck, s, x), js in zip(ns, run_node(src)):
            py = pov.bundle_ns(C, P, self.nss, ck, s, excluded=x)
            self.assertEqual([[f["name"], f["docs"], f["text"]] for f in js], [list(v) for v in py])

    @unittest.skipIf(yaml is None, "PyYAML not installed")
    def test_node_group_exclusion(self):
        N = nodeauto.node_data(self.cfg, self.prod)
        S = dict(N["defaults"], xpools=["karp-general", "karp-unknown-pinned"], bp=False, karp=False)   # no prerequisite needed
        files = dict((n, t) for n, _, t in nodeauto.node_bundle(N, S))
        g = yaml.safe_load(files["nodegroups/karp-general-nodegroup-automation-config.yaml"].split("---\n", 1)[1])
        self.assertEqual(g["spec"]["automation"], {"binpacking": {"operational": {"automationMode": "Disabled"}},
                                                   "karpenter": {"operational": {"automationMode": "Disabled"}}})
        u = yaml.safe_load(files["nodegroups/karp-unknown-pinned-nodegroup-automation-config.yaml"].split("---\n", 1)[1])
        self.assertEqual(u["spec"]["automation"], {"binpacking": {"operational": {"automationMode": "Disabled"}}})
        self.assertEqual(nodeauto.schema_errors(g) + nodeauto.schema_errors(u), [])
        # An exclusion wins over a tick on the same group.
        S2 = dict(N["defaults"], xpools=["karp-general"])
        t = dict((n, t) for n, _, t in nodeauto.node_bundle(N, S2))["nodegroups/karp-general-nodegroup-automation-config.yaml"]
        self.assertIn("node group exclusion", t); self.assertNotIn("DryRun", t)

    # ------------------------------------------------------------ consolidated file
    @unittest.skipIf(yaml is None, "PyYAML not installed")
    def test_merge_keeps_every_object_and_note(self):
        files = pov.bundle(C, P, self.rows, self.types, None, excluded={self.rows[2]["rank"]})
        n, text = pov.merge_files(self.M, files, "workload CRDs")
        self.assertEqual(n, sum(d for _, d, _ in files))
        want = {}
        for _, _, t in files:
            want.update(objs(t))
        self.assertEqual(objs(text), want)
        self.assertTrue(text.startswith("# PerfectScale automation - workload CRDs, one file\n"))
        self.assertIn(f"# Documents: {n}\n# Merged from: {len(files)} files\n", text)
        self.assertIn("---\n# PerfectScale automation - workload exclusion\n", text)       # notes travel with their document
        self.assertNotIn("# Replaced:", text)
        self.assertNotIn("__", text)

    @unittest.skipIf(yaml is None, "PyYAML not installed")
    def test_merge_all_sets_dedupes_like_applying_in_order(self):
        ns = pov.bundle_ns(C, P, self.nss, ["shop"], self.types)            # keeps 'hold' out with a Disabled config
        hold = {"rank": 1, "ns": "shop", "name": "hold", "type": "Deployment", "hpa_class": None}
        wl = pov.bundle(C, P, [hold], self.types)                             # ...and the table ticks it
        N = nodeauto.node_data(self.cfg, self.prod)
        node = nodeauto.node_bundle(N, N["defaults"])
        n, text = pov.merge_files(self.M, ns + wl + node, "all automation CRDs")
        o = objs(text)
        self.assertEqual(o[("WorkloadAutomationConfig", "shop", "deployment-hold")]["automation"]["operational"]["automationMode"], "Enabled")
        self.assertEqual(sum(1 for k in o if k[0] == "ClusterAutomationConfig"), 1)
        self.assertIn("# Replaced: 1\n", text)
        self.assertEqual(text.count("\nkind: ClusterAutomationConfig\n"), 1)
        self.assertEqual(n, len(o))

    @unittest.skipIf(NODE is None, "node not installed")
    def test_browser_merge_matches_python(self):
        ns = pov.bundle_ns(C, P, self.nss, ["shop"], self.types, excluded=["kube-system"])
        hold = {"rank": 1, "ns": "shop", "name": "hold", "type": "Deployment", "hpa_class": None}
        wl = pov.bundle(C, P, [hold] + self.rows[:3], self.types, excluded={self.rows[1]["rank"]})
        N = nodeauto.node_data(self.cfg, self.prod)
        node = nodeauto.node_bundle(N, dict(N["defaults"], xpools=["karp-batch"]))
        cases = [(wl, "workload CRDs"), (ns, "namespace CRDs"), (node, "node automation CRDs"), (ns + wl + node, "all automation CRDs")]
        js_in = [[[{"name": a, "docs": b, "text": c} for a, b, c in fs], t] for fs, t in cases]
        src = (pov.JS_MERGE + ";var D=" + json.dumps(self.D) + ";process.stdout.write(JSON.stringify(" + json.dumps(js_in)
               + ".map(function(c){return psMerge(D,c[0],c[1])})))")
        for (fs, t), js in zip(cases, run_node(src)):
            n, text = pov.merge_files(self.M, fs, t)
            self.assertEqual([js["docs"], js["text"]], [n, text], t)

    def test_page_has_exclude_columns_and_one_file_download(self):
        t = pov.render_pov_html(self.cfg, self.prod)
        self.assertEqual(t.count("class=wlx value="), len(self.rows))
        self.assertIn("<th>Exclude</th></tr></thead>", t)
        listed = [n["ns"] for n in self.prod["pov"]["namespaces"]]
        self.assertEqual(t.count("class=nsx value="), len(listed))           # managed and held ones too
        self.assertIn("class=nxck value=", t)
        self.assertIn("id=zipone", t)
        self.assertIn("function psMerge(", t)


if __name__ == "__main__":
    unittest.main()
