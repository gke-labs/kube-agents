---
title: ScheduleRunners CRD
description: The operator's list of the one gateway that may write a person's schedules for them, one per namespace.
sidebar:
  order: 14
---

A `ScheduleRunners` object names the A2A gateway that may write a person's AgentSchedules for them in its namespace. The operator writes one in each namespace that holds a PlatformAgent, named `kube-agents-schedule-runners`, and keeps it current as agents and their gateways come and go. It names the A2A gateway ServiceAccount, `<agent>-a2a-gateway`, of the cluster's active PlatformAgent alone, and only in that agent's namespace: the oldest, the one the operator runs when the cluster holds more than one.

A namespace whose agent is parked names no one. It names it only while that gateway's Deployment and ServiceAccount are the agent's own, and none while the agent is being deleted. It never names the main agent pod's account, where the model runs. With no gateway to name, the list names no one:

```yaml
apiVersion: kubeagents.x-k8s.io/v1alpha1
kind: ScheduleRunners
metadata:
  name: kube-agents-schedule-runners
  namespace: kubeagents-system
spec:
  usernames:
    - system:serviceaccount:kubeagents-system:platform-agent-a2a-gateway
```

**The AgentSchedule creator admission policy takes it as its param.** A schedule that names a creator runs at the creator's tier, so only the operator may set or change its creator, and only the operator or a cluster admin may ask it to run now. The gateway the list names may also do three things, which is how the schedule tool acts for a person whose credential it verified:

- run a creator's schedule now, by a change to the run-now annotation alone;
- create a schedule stamped with a creator;
- change a creator's schedule's spec, with its creator annotations kept as they were.

The policy's binding refuses every AgentSchedule write in a namespace that has no list, which is why the operator keeps one, empty if need be, while any PlatformAgent object is there. On a chart install whose API server doesn't serve the kind, the chart renders the policy without the param, and the gateway may do none of the three.

## Who may write one

Only the operator. Its namespaced Role, in the install and profiles namespaces, is the only role that may write the kind (its ClusterRole only reads it), and no aggregated role grants it, so a namespace's admin can't list another identity. The operator watches the list, so an edit or a deletion requeues the namespace's agents, and their pass puts it back. It owns the object through an owner reference to each PlatformAgent object in the namespace, a terminating one included, so the object goes when the last of them does.

[ScheduleRunners fields](/operator/schedulerunners-fields/) lists the field and its limits.
