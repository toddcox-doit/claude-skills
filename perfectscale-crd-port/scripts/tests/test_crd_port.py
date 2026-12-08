"""crd_port: carry a PerfectScale automation CR file from one cluster to another."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import crd_port as P  # noqa: E402

SRC = """# Acme prod-east-a1 (11111111-1111-1111-1111-111111111111): the UI setup as CRs.
# Order: ClusterAutomationConfig, then the 5 WorkloadAutomationConfigs
---
apiVersion: perfectscale.io/v1
kind: ClusterAutomationConfig
metadata:
  name: cluster-automation-config
spec:
  automation:
    hpa:
      operational:
        automationMode: Disabled      # set Enabled with autoscaler v1.0.82 (installed)
    workloadTypes:
      Deployment:
        operational:
          automationMode: Enabled
---
apiVersion: perfectscale.io/v1
kind: WorkloadAutomationConfig
metadata:
  name: perfectscale-exclude-web-blue
  namespace: shop
spec:
  targetRef:
    kind: Deployment
    name: web-blue
  automation:
    operational:
      automationMode: Disabled
---
apiVersion: perfectscale.io/v1
kind: WorkloadAutomationConfig
metadata:
  name: perfectscale-exclude-chi-clickhouse-events-0-0
  namespace: events
spec:
  targetRef:
    kind: StatefulSet
    name: chi-clickhouse-events-0-0
  automation:
    operational:
      automationMode: Disabled
---
apiVersion: perfectscale.io/v1
kind: WorkloadAutomationConfig
metadata:
  name: perfectscale-exclude-graphdb
  namespace: graph
spec:
  targetRef:
    kind: StatefulSet
    name: graphdb
  automation:
    operational:
      automationMode: Disabled
---
apiVersion: perfectscale.io/v1
kind: WorkloadAutomationConfig
metadata:
  name: perfectscale-exclude-prom-a
  namespace: monitoring
spec:
  targetRef:
    kind: StatefulSet
    name: prom-a
  automation:
    operational:
      automationMode: Disabled
---
apiVersion: perfectscale.io/v1
kind: WorkloadAutomationConfig
metadata:
  name: perfectscale-exclude-prom-b
  namespace: monitoring
spec:
  targetRef:
    kind: StatefulSet
    name: prom-b
  automation:
    operational:
      automationMode: Disabled
"""


def snapshot(agent=False):
    pods = [{"namespace": "shop", "containers": []}, {"namespace": "events", "containers": []},
            {"namespace": "perfectscale", "containers": [{"image": "public.ecr.aws/perfectscale-io/psc-exporter:v1.1.45"}]
             + ([{"image": "public.ecr.aws/perfectscale-io/psc-autoscaler:v1.0.82"}] if agent else [])}]
    return {"cluster": {"pods": pods,
                        "deployments": [{"namespace": "shop", "name": "web-blue"}, {"namespace": "shop", "name": "web-green"}],
                        "statefulSets": [{"namespace": "events", "name": "chi-events-default-0-0"},
                                         {"namespace": "events", "name": "chi-events-default-0-1"},
                                         {"namespace": "monitoring", "name": "prom-a"},
                                         {"namespace": "monitoring", "name": "prom-b"}]}}


class Port(unittest.TestCase):
    def run_port(self, maps=None, agent=False):
        inv = P._from_snapshot(snapshot(agent), "snapshot test", None)
        return P.port(SRC, inv, "prod-west-b2", "prod-east-a1", "22222222-2222-2222-2222-222222222222",
                      "11111111-1111-1111-1111-111111111111", maps, today="2026-12-08")

    def rows(self, rows):
        return {r[1]: r for r in rows}

    def test_present_kept_absent_commented(self):
        out, rows = self.run_port()
        r = self.rows(rows)
        self.assertEqual(r["shop/Deployment/web-blue"][2], "kept")
        self.assertEqual(r["graph/StatefulSet/graphdb"][2], "commented out")
        self.assertEqual(r["events/StatefulSet/chi-clickhouse-events-0-0"][2], "commented out")
        self.assertIn("# NOT ON prod-west-b2: graph/StatefulSet/graphdb (namespace does not exist)", out)
        self.assertIn("#     name: graphdb", out)
        self.assertEqual(P.check_output(out), 4)          # cluster + web-blue + prom-a + prom-b

    def test_rename_suggested_then_adopted_for_each_name(self):
        out, rows = self.run_port()
        self.assertIn("chi-events-default-0-0, chi-events-default-0-1", " ".join(self.rows(rows)["events/StatefulSet/chi-clickhouse-events-0-0"][3]))
        out, rows = self.run_port({"events/StatefulSet/chi-clickhouse-events-0-0": "chi-events-default-0-0,chi-events-default-0-1"})
        self.assertIn("    name: chi-events-default-0-0", out)
        self.assertIn("    name: chi-events-default-0-1", out)
        self.assertIn("  name: perfectscale-exclude-chi-events-default-0-1", out)
        self.assertEqual(P.check_output(out), 6)
        self.assertIn("6 live documents (5 WorkloadAutomationConfigs), 1 source documents commented out", out)
        with self.assertRaises(SystemExit):
            self.run_port({"events/StatefulSet/chi-clickhouse-events-0-0": "not-there"})
        with self.assertRaises(SystemExit):
            self.run_port({"shop/Deployment/web-blue": "web-green"})        # not missing: nothing to map

    def test_siblings_flagged_but_not_ones_the_file_covers(self):
        _, rows = self.run_port()
        r = self.rows(rows)
        self.assertIn("web-green", " ".join(r["shop/Deployment/web-blue"][3]))
        self.assertEqual(r["monitoring/StatefulSet/prom-a"][3], [])

    def test_header_cluster_uid_and_count_follow_the_target(self):
        out, _ = self.run_port()
        head = out.split("---", 1)[0]
        self.assertIn("prod-west-b2 (22222222-2222-2222-2222-222222222222)", head)
        self.assertNotIn("prod-east-a1 (", head)
        self.assertIn("then the 3 WorkloadAutomationConfigs", head)
        self.assertIn("Ported to prod-west-b2 on 2026-12-08 from the file written for prod-east-a1", head)

    def test_cluster_config_checks(self):
        out, rows = self.run_port()
        notes = " ".join(self.rows(rows)["-"][3])
        self.assertIn("v1.0.82 (installed)", notes)
        self.assertIn("no PerfectScale automation agent", notes)
        self.assertNotIn("enables HPA automation", notes)              # hpa block says Disabled
        _, rows = self.run_port(agent=True)
        self.assertIn("agent v1.0.82 found", " ".join(self.rows(rows)["-"][3]))
        _, rows2 = P.port(SRC.replace("automationMode: Disabled      #", "automationMode: Enabled      #"),
                          P._from_snapshot(snapshot(), "s", None), "prod-west-b2")
        self.assertIn("enables HPA automation", " ".join(self.rows(rows2)["-"][3]))


class Cli(unittest.TestCase):
    def test_tenant_dir_end_to_end_and_never_overwrites_source(self):
        import zipfile
        with tempfile.TemporaryDirectory() as t:
            t = Path(t)
            (t / "config").mkdir()
            (t / "config" / "acme.tenant.json").write_text(json.dumps({"clusters": [
                {"name": "prod-east-a1", "uid": "11111111-1111-1111-1111-111111111111"},
                {"name": "prod-west-b2", "uid": "22222222-2222-2222-2222-222222222222"}]}))
            d = t / "data" / "snapshots" / "prod-west-b2"
            d.mkdir(parents=True)
            with zipfile.ZipFile(d / "2026-12-07-10-00_v2.zip", "w") as z:
                z.writestr("snapshot.json", json.dumps(snapshot()))
            src = t / "2026-12-02-east-enable-automation.yaml"
            src.write_text(SRC)
            r = subprocess.run([sys.executable, str(HERE.parent / "crd_port.py"), str(src), "--to-cluster", "prod-west-b2",
                                "--tenant-dir", str(t)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            outs = [p.name for p in t.glob("*west-enable-automation*")]
            self.assertEqual(len([o for o in outs if o.endswith(".yaml")]), 1, outs)
            self.assertTrue(any(o.endswith(".port-report.md") for o in outs))
            r = subprocess.run([sys.executable, str(HERE.parent / "crd_port.py"), str(src), "--to-cluster", "prod-west-b2",
                                "--tenant-dir", str(t), "--out", str(src)], capture_output=True, text=True)
            self.assertNotEqual(r.returncode, 0)
            self.assertEqual(src.read_text(), SRC)


if __name__ == "__main__":
    unittest.main()
