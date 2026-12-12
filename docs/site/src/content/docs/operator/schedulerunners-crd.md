---
title: ScheduleRunners CRD
description: The operator's list of the gateways that may run a person's schedule now, one per namespace.
sidebar:
  order: 14
---

A `ScheduleRunners` object lists the A2A gateways that may run a person's AgentSchedule now in its namespace. The operator writes one in each namespace that holds a PlatformAgent, named `kube-agents-schedule-runners`, and keeps it current as agents and their gateways come and go. It names each agent's A2A gateway ServiceAccount, `<agent>-a2a-gateway`, and only while that gateway's Deployment and ServiceAccount are the agent's own. It never names the main agent pod's account, where the model runs. With no gateway rendered, the list names no one:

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

**Nothing reads it yet.** In the next release, the AgentSchedule creator admission policy takes it as its param. A schedule that names a creator runs at the creator's tier, so today only the operator and a cluster admin may ask it to run now. With the param, the gateway it lists may too, by a change to the run-now annotation alone, which is how a person's run from chat reaches the schedule.

## Who may write one

Only the operator. Its namespaced Role, in the install and profiles namespaces, is the only role that may write the kind (its ClusterRole only reads it), and no aggregated role grants it, so a namespace's admin can't list another identity. The operator watches the list, so an edit or a deletion requeues the namespace's agents, and their pass puts it back. It owns the object through an owner reference to each PlatformAgent in the namespace, so the object goes when the last of them does.

[ScheduleRunners fields](/kube-agents/operator/schedulerunners-fields/) lists the field and its limits.
