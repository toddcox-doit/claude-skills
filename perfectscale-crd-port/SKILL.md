---
name: perfectscale-crd-port
description: Port a PerfectScale automation CR file (ClusterAutomationConfig, NamespaceAutomationConfig, WorkloadAutomationConfig YAML) written for one cluster to another cluster of the same or another tenant. Checks every namespace- and workload-scoped document against the target cluster's real inventory, keeps the ones whose workload exists, comments out the ones that do not (with the reason), suggests likely renamed counterparts (blue/green colours, renamed StatefulSets, the same name in another namespace), flags siblings on the target the source never mentioned, flags comments that state facts about the source cluster, checks the PerfectScale agent, rewrites cluster names/UIDs in comments, and writes the adjusted YAML plus a Markdown report. Use for "port this CRD to cluster B", "write the same automation config for the other cluster", "adapt the exclusions for <cluster>", "which of these excluded workloads exist on <cluster>", "copy cluster A's WorkloadAutomationConfigs to cluster B".
---

# Port a PerfectScale automation CR file to another cluster

A CR file written for cluster A (by hand, from the UI, or by the optimization plan's kickoff page)
names workloads that may not exist on cluster B, or exist there under another name. Applying it
unchanged either fails on missing targets or, worse, silently leaves B's counterparts automated.
This skill checks each document against B's inventory and writes a version that is honest about
what it covers.

## Inputs

- The source YAML (any mix of the three PerfectScale automation kinds).
- The target cluster name, and an inventory for it. Best: the newest cluster snapshot zip that
  the optimization plan's `snapshots.py` pulls into `<tenant>/data/snapshots/<cluster>/` (complete
  Deployments, StatefulSets, DaemonSets, CronJobs and the PerfectScale components installed).
  Accepted too: a snapshot `.json`, or a `workloads-all.jsonl` / pscli workloads `.json`
  (no DaemonSet-level component versions, so the agent check is skipped).
- With `--tenant-dir`, the inventory and both clusters' UIDs are found in the tenant folder.

**Check the inventory's age first.** The report warns when it is over 7 days old; refresh it
(`snapshots.py` in the tenant folder) and re-run before anything is handed to a customer.

## Run

```bash
python3 ~/.claude/skills/perfectscale-crd-port/scripts/crd_port.py <source.yaml> \
  --to-cluster <target cluster> --tenant-dir <tenant folder>
```

Writes `<today>-<target short name>-....yaml` beside the source (the source is never overwritten;
`--out` to choose) and `<output>.port-report.md`. `--from-cluster` overrides the source cluster read
from the file's first comment line. `--inventory <file>` replaces `--tenant-dir`.

## What happens to each document

| Document | Target has it | Target does not |
|---|---|---|
| ClusterAutomationConfig | carried over; comments stating source facts (versions, "installed", "in the UI") get a `# CHECK on <target>` line; the agent on the target is reported, and an `hpa` block set Enabled without an agent is called out | - |
| NamespaceAutomationConfig | kept | commented out: namespace absent |
| WorkloadAutomationConfig | kept, with a line saying it was found; **siblings** in the same namespace and kind that the file does not cover (the other blue/green colour, a canary) get a `# DECIDE` line | **commented out**, whole document, with why and any likely match |

A renamed workload is adopted only on request, after a person agrees the match is the same kind
of workload:

```bash
... --map <namespace>/<Kind>/<old name>=<new name>[,<new name 2>]
```

Each new name gets its own CR (targetRef and metadata.name rewritten), so a StatefulSet that became
two shards is covered twice. A `--map` to a name the target does not have fails.

## Rules

- Never delete a source document: what is not live is commented out in place, so the file still
  shows what cluster A had and why B differs.
- Never adopt a suggested match without the user's yes; report it under "Decide before handing over".
- Header comments: cluster names and UIDs follow the target, a "the N WorkloadAutomationConfigs"
  count follows what is live, and a banner records the port, the date and the inventory used.
- The output is re-parsed (PyYAML when installed) before it is written; a malformed document stops
  the run.
- Present the report's "Decide before handing over" list to the user and wait for answers before
  re-running with `--map`, or before handing the file over.

## Tests

```bash
cd ~/.claude/skills/perfectscale-crd-port/scripts && python3 -m unittest discover -s tests -q
```
