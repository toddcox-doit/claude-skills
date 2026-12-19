"""Node automation CRs (psplan/nodeauto.py): bin packing and Karpenter automation on the POV kickoff
page. Python and browser builders must agree byte-for-byte, every generated document must fit the
psc-autoscaler CRDs, and the defaults must be the safe ones."""
import copy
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
from psplan import crdstore, model, nodeauto, pov  # noqa: E402
from psplan.config import Config  # noqa: E402

try:
    import yaml
except ImportError:
    yaml = None

NODE = shutil.which("node")
YAMLLINT = shutil.which("yamllint")


class T(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.cfg = Config.load(fixtures.make(cls.tmp))
        cls.F = model.load_all(cls.cfg, parallel=False)
        cls.prod = next(f for f in cls.F if f["name"] == "prod-a")
        cls.D = nodeauto.node_data(cls.cfg, cls.prod)
        # The same cluster as a cluster-autoscaler pool set on GCP: no Karpenter anywhere.
        ca = copy.deepcopy(cls.prod)
        ca["cloud"] = "gcp"
        for p in ca["pools"]["long_lived"]:
            if p["autoscaler"] == "karpenter":
                p["autoscaler"] = "cluster_autoscaler"
            p["karpenter_changes"] = []
        cls.DCA = nodeauto.node_data(cls.cfg, ca)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def S(self, D, **kw):
        return dict(D["defaults"], **kw)

    def cases(self, D):
        allp = [p["id"] for p in D["pools"]]
        return [self.S(D), self.S(D, bp=False), self.S(D, karp=False), self.S(D, pools=[], kpools=[]),
                self.S(D, mode="Enabled", evict=True, hostpath=True, jobs=True, minsize=True, ann=False, ks=False,
                       gpu=False, ed=False, pdb=True, cp=False, protect=[["app", "payments"], ["app.kubernetes.io/name", "x"]],
                       nodes=[["workload-tier", "critical"]], dnd="true", freq="1h", restr=list(nodeauto.RESTR),
                       pools=allp, kpools=allp),
                self.S(D, cp=False, nodes=[["tier", "db"]], restr=[], pools=allp[:1], kpools=allp[-2:])]

    def docs(self, files):
        return [(n, d) for n, _, t in files for d in yaml.safe_load_all(t) if d]

    # ------------------------------------------------------------ data
    def test_pools_detection_and_defaults(self):
        by = {p["id"]: p for p in self.D["pools"]}
        self.assertTrue(self.D["karp_present"]); self.assertTrue(self.D["aws"])
        self.assertFalse(by["karp-unknown-pinned"]["supported"])           # unknown autoscaler: detection only
        self.assertNotIn("karp-unknown-pinned", self.D["defaults"]["pools"])
        self.assertNotIn("karp-gpu", self.D["defaults"]["pools"])           # GPU groups are left to the user
        self.assertIn("karp-general", self.D["defaults"]["pools"])
        self.assertEqual(by["karp-general"]["kind"], "NodePool")
        self.assertIn(("Over-restrictive PodDisruptionBudget", 9), [tuple(x) for x in by["karp-general"]["blockers"]])
        # A recommendation PerfectScale can apply pre-ticks Karpenter automation; one it cannot does not.
        self.assertEqual(by["karp-consolidation"]["need"], ["consolidationPolicy"])
        self.assertIn("karp-consolidation", self.D["defaults"]["kpools"])
        self.assertNotIn("karp-delay", self.D["defaults"]["kpools"])
        self.assertFalse(self.DCA["karp_present"])
        self.assertEqual({p["kind"] for p in self.DCA["pools"] if p["supported"]}, {"NodeGroup"})

    def test_k8s_names(self):
        self.assertEqual(nodeauto.k8s_name("Pool_A/1"), "pool-a-1")
        self.assertEqual(nodeauto.k8s_name("---"), "nodegroup")

    # ------------------------------------------------------------ generated files
    @unittest.skipIf(yaml is None, "PyYAML not installed")
    def test_every_document_fits_the_crds(self):
        for D in (self.D, self.DCA):
            for S in self.cases(D):
                for name, doc in self.docs(nodeauto.node_bundle(D, S)):
                    self.assertEqual(nodeauto.schema_errors(doc), [], name)

    @unittest.skipIf(yaml is None, "PyYAML not installed")
    def test_safe_defaults(self):
        files = nodeauto.node_bundle(self.D, self.D["defaults"])
        docs = self.docs(files)
        c = docs[0][1]["spec"]["automation"]
        self.assertEqual(docs[0][1]["kind"], "ClusterNodeGroupAutomationConfig")
        self.assertEqual(sum(1 for _, d in docs if d["kind"] == "ClusterNodeGroupAutomationConfig"), 1)
        self.assertEqual(c["binpacking"]["operational"]["automationMode"], "Disabled")   # nothing cluster-wide
        self.assertEqual(c["karpenter"]["operational"]["automationMode"], "Disabled")    # selected NodePools only
        sf = c["binpacking"]["safety"]
        self.assertFalse(c["binpacking"]["operational"]["evictBarePods"])
        self.assertFalse(sf["pdbOverride"]["enabled"])
        self.assertTrue(all(sf["block"].values()))
        self.assertEqual(sf["excludedNodeSelectors"][0]["matchExpressions"][0]["key"], "node-role.kubernetes.io/control-plane")
        groups = [d for _, d in docs if d["kind"] == "NodeGroupAutomationConfig"]
        self.assertTrue(groups)
        for g in groups:
            a = g["spec"]["automation"]
            if "binpacking" in a:
                self.assertEqual(a["binpacking"]["operational"]["automationMode"], "DryRun")
                self.assertNotIn("safety", a["binpacking"])                      # inherited from the cluster file
            if "karpenter" in a:
                r = a["karpenter"]["operational"]["restrictions"]
                self.assertEqual({k for k, v in r.items() if v["enabled"]}, {"disruptionBudgets", "consolidationPolicy"})
        self.assertEqual(len(files), 1 + len(set(self.D["defaults"]["pools"]) | set(self.D["defaults"]["kpools"])))

    @unittest.skipIf(yaml is None, "PyYAML not installed")
    def test_autoscaler_specific_fields(self):
        allp = [p["id"] for p in self.D["pools"]]
        docs = dict(self.docs(nodeauto.node_bundle(self.D, self.S(self.D, pools=allp, kpools=allp))))
        self.assertNotIn("nodegroups/karp-unknown-pinned-nodegroup-automation-config.yaml", docs)   # never generated
        g = docs["nodegroups/karp-general-nodegroup-automation-config.yaml"]["spec"]
        self.assertEqual(g["targetRef"], {"kind": "NodePool", "name": "karp-general"})
        self.assertEqual(g["automation"]["binpacking"]["karpenter"]["doNotDisruptFor"], "30m")
        ca = self.docs(nodeauto.node_bundle(self.DCA, self.S(self.DCA, pools=allp, kpools=allp)))
        self.assertNotIn("karpenter", ca[0][1]["spec"]["automation"])          # no Karpenter block without Karpenter
        for _, d in ca[1:]:
            self.assertEqual(d["spec"]["targetRef"]["kind"], "NodeGroup")
            self.assertNotIn("karpenter", d["spec"]["automation"]["binpacking"])
            self.assertNotIn("karpenter", d["spec"]["automation"])
        # Instance restrictions stay off away from AWS, even when ticked.
        D = dict(self.D, aws=False)
        k = dict(self.docs(nodeauto.node_bundle(D, self.S(D, restr=list(nodeauto.RESTR)))))
        r = k["nodegroups/karp-general-nodegroup-automation-config.yaml"]["spec"]["automation"]["karpenter"]["operational"]["restrictions"]
        self.assertFalse(r["instanceFamilies"]["enabled"]); self.assertFalse(r["instanceGenerations"]["enabled"])
        self.assertTrue(r["consolidationPolicy"]["enabled"])

    def test_headers_and_no_placeholders_left(self):
        for D in (self.D, self.DCA):
            for S in self.cases(D):
                for name, docs, text in nodeauto.node_bundle(D, S):
                    self.assertNotIn("__", text, name)
                    self.assertTrue(text.startswith("# PerfectScale node automation"), name)
        t = nodeauto.node_bundle(self.D, self.D["defaults"])[0][2]
        self.assertIn("# Bin packing: DryRun on 2 node groups (their own files)\n", t)
        self.assertIn("# Karpenter automation: Enabled on", t)
        self.assertNotIn("Karpenter", nodeauto.node_bundle(self.DCA, self.DCA["defaults"])[0][2])

    @unittest.skipIf(YAMLLINT is None, "yamllint not installed")
    def test_yamllint_clean(self):
        d = self.tmp / "lint"
        for i, S in enumerate(self.cases(self.D) + self.cases(self.DCA)):
            D = self.D if i < len(self.cases(self.D)) else self.DCA
            for name, _, text in nodeauto.node_bundle(D, S):
                p = d / str(i) / name
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(text)
        r = subprocess.run([YAMLLINT, "-d", "default", "-f", "parsable", str(d)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout)

    @unittest.skipIf(NODE is None, "node not installed")
    def test_browser_builder_matches_python_byte_for_byte(self):
        for D in (self.D, self.DCA):
            cases = self.cases(D)
            src = (nodeauto.JS_NODE + ";var D=" + json.dumps(D) + ";process.stdout.write(JSON.stringify("
                   + json.dumps(cases) + ".map(function(s){return psNode(D,s)})))")
            r = subprocess.run([NODE, "-e", src], capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
            for S, js in zip(cases, json.loads(r.stdout)):
                self.assertEqual([[f["name"], f["docs"], f["text"]] for f in js], [list(x) for x in nodeauto.node_bundle(D, S)])

    # ------------------------------------------------------------ store and page
    def test_crd_store_accepts_a_node_set(self):
        files = [{"name": n, "text": t} for n, _, t in nodeauto.node_bundle(self.D, self.D["defaults"])]
        crdstore.validate("node", files)
        with self.assertRaises(ValueError):
            crdstore.validate("node", [{"name": "nodegroups/../x.yaml", "text": files[1]["text"]}])
        self.assertIn("ClusterNodeGroupAutomationConfig", crdstore.SHARED)

    def test_page_section(self):
        t = pov.render_pov_html(self.cfg, self.prod)
        self.assertIn("<h2>Node automation: bin packing and Karpenter</h2>", t)
        for x in ("id=nbagent", "id=nkagent", "id=nkexp", "id=nkv1", "id=gennode", "id=nbmode", "class=nkr value=instanceFamilies"):
            self.assertIn(x, t)
        self.assertIn("class=nbck value='karp-unknown-pinned' disabled", t)
        self.assertIn("['node','Node automation - bin packing and Karpenter']", t)
        self.assertNotIn("['karpenter','Karpenter']", t)
        self.assertNotIn("/*NODE_UI*/", t)


if __name__ == "__main__":
    unittest.main()
