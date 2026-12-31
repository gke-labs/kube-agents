# NATS deployment spec

- **Author:** [@bnaylor]
- **Date:** 2026-08-24
- **Status:** draft, for review
- **Companion:** the A2A payload spec (`spec-a2a-payloads.md`) - owns subjects and message shape

## Purpose

This spec covers the NATS deployment for the A2A fabric: JetStream stream and retention
layout, accounts and connection-time authorization, how the durable stream surfaces as the
audit substrate, and the client resilience contract the stage 1 client library must satisfy.

Subject taxonomy and message shape belong to the A2A payload spec. Both docs landed the
same day, so the planned tie-break rule never fired; the call (8/24) is that the payload
spec's layout wins and this doc binds to its subjects and topic classes.

## What we deploy

NATS 2.10 or later (auth callout requires it), JetStream enabled, file storage on a PV.
The operator renders the whole deployment for every `PlatformAgent`; the `spec.mode` switch
that once held it dark is gone, and the field is deprecated and ignored.

Production guidance is a 3-node cluster with stream replicas R3. Dev and CI run a single
node with R1 under the same config surface - the conformance suite runs against `kind`, so
nothing here may depend on a managed control plane.

**Amended 10/29 (#3274):** the production posture is the default for a new bus. The
operator renders `spec.harness.tuning.busReplicas` servers. When the field is unset, an
install keeps the server count its bus already runs (an install from before this change
stays on one server), and a new bus gets three. Every stream and bucket the provision Job
creates takes `min(3, servers)` replicas. The servers find each other through a headless
routes Service on 6222, authenticated to each other by mutual TLS under the bus CA (the callout does not govern routes, and no route password is rendered). A `maxUnavailable: 1` budget and
a hostname topology spread keep one drain to one server, and a lame-duck `preStop` moves
clients off a stopping server rather than dropping them.

**Amended 12/03 (#8031):** the operator doesn't move the bus to an older NATS server than it has
run. A newer server can change the stream store, and an older one isn't promised to read it.
Before the operator applies a bus StatefulSet whose server image is newer than any it has
rendered, it records that version in the `kubeagents.x-k8s.io/a2a-bus-server-version`
annotation on the PlatformAgent; with no record, the version the StatefulSet runs counts as one.
It never applies an older image than the record, nor one whose tag doesn't start with a full
server version. It keeps the image the StatefulSet already runs when that is the operator's own
image repository at or above the record, and otherwise doesn't apply the StatefulSet; either way
it sets `A2ABusImageHeld`, with a Warning event. An unreadable annotation is treated the same,
and doesn't stop the rest of the A2A reconcile. The record holds only a version, never an image:
the annotation is anyone's to write who can edit the PlatformAgent, so it can hold the bus but
not choose what runs in it.

This makes an operator rollback to this release or a later one safe once the bus has moved: the
older operator leaves the newer server running. A rollback to an earlier release doesn't read
the record. The guard sees the bus only through its record and its StatefulSet: a store left on
a retained volume after both are deleted isn't protected. A later operator that steps the bus
through several versions keeps the same record. Removing the annotation clears the guard.

**Amended 12/06 (#8031):** the operator walks the bus to the NATS server version it pins one
minor line at a time, since upstream supports upgrading a cluster that way and an install can
take several operator releases at once. The hops are listed in `A2A_NATS_HOP_IMAGES` (the chart
renders it from `a2aBus.hopImages`, with the registry prefix), or in the operator's compiled
copy when that is unset or unreadable: 2.11.17, 2.12.15 and 2.14.11. From the version in the
record (or the StatefulSet's, with no record), the operator renders each listed hop above it
and below its pin in turn, then the pin itself; a hop at the pin's version is skipped. Each hop
is a rolling restart, recorded before it starts as the guard records any newer version. The
next is rendered only once the bus is current on the last: the StatefulSet settled, no
provision Job running, every server's `/varz` reporting the hop, the meta group led by an
agreed leader that lists every server as current, and every stream's replicas current by its
own leader's report. A one-server bus needs its server at the hop and `BusStreamsPresent`. It
has to hold for 4 reads at least 15 seconds apart, and the reconcile requeues every 15 seconds
while walking. The gate reads servers only, never a client operation: an ephemeral consumer
create can hang with a server down before 2.14.8 (#7104), which says nothing about the hop.
That is also why the pin can't go below 2.14.8; a test holds it there.

The walk doesn't step during a bus migration, and no migration starts while it is under way
(a busReplicas change waits, with a Normal event; a bus reshape is refused). A reconcile that
also changes the hashed bus config rolls that config alone, at the version the bus runs, so a
config change and a version step never share a roll; the next step waits for the gate again. A hop whose roll finished 15 minutes ago and that still hasn't passed
is reported stuck (`A2ABusServerVersion` False, `HopStuck`, with `Degraded` and a Warning
event), and the bus stays on it: every hop is a version upstream supports, so the operator never
rolls back, and takes the next step itself once the hop passes. For a hop image that won't
pull, a changed `a2aBus.hopImages` entry at the same version is rendered while no server has
started the image the step renders, since nothing runs it; the stuck pod is then deleted by hand
and comes back on the new reference. A server that started on the old image keeps it (the walk
never respells an image a server runs), so a correction then goes on the StatefulSet by hand. A
hop list that is ignored keeps a step image the StatefulSet already names when the list or the
operator's registry path names its repository (so a mirrored bus isn't rolled toward images it may
not reach, and an image edited in from elsewhere is still replaced), gives any other step the
operator's own hop, and
is reported with an `A2ABusHopImagesIgnored` Warning event and, while the walk steps, in `A2ABusServerVersion`'s message. An image set in
`A2A_NATS_IMAGE` (the chart sets it from `a2aBus.images.nats`) at a version other than the
pin's (a mirror of the pin isn't one) is pinned: rendered as set without stepping, still
guarded, reported as `Pinned`, or `BelowSupportedFloor` under 2.11. A hop list that leaves out
or adds a version, or whose image tag says another version, isn't used. A record naming a
version no hop or running image has, over a bus running any other image, holds the bus. A record
below the version the bus runs is raised to it when the running image is the operator's or a
hop's own, and holds the bus otherwise, so the walk never renders below what runs. The
last step is gated before `Current`, except after an operator restart during its roll. The walk's
progress is in the operator's memory; after a restart it resumes on the recorded hop and counts
its reads afresh. An operator rolled back mid-walk to 0.51.0 or later keeps the newer server
through the guard; the rollback floor is 0.51.0.

**Amended 12/09 (#8568, #8951):** the walk holds on the servers it reads, not only on the record
and the StatefulSet's image. This replaces the 12/06 paragraph's sentences on a one-server bus's gate, a
record the bus doesn't run, and a record below the running version. The gate needs at least one stream seen. A
one-server bus is judged by its server alone and needs `BusStreamsPresent` True; a larger one is
held by it only when it is False, not while it is Unknown (as without the exporter image). A
record naming a version no hop or running image has holds the bus unless every server runs it,
when the walk takes the next step. A StatefulSet image newer than the record doesn't decide where
the walk starts; the servers do. A server that answers with a version above the record raises
the record, which the operator lowers only to a version a server ran (amended 12/11, below). Any change of the bus image waits for every server
to answer, except a roll back to the recorded version. That repair goes ahead unless an
unanswering server started on an image above the record (or one with no version tag or a
pre-release tag), its pod is missing or can't be read, or no server can be listed. The image must
be no older than the newest of the record and every server that answers, and at most one released
minor line above every server (2.13 was never released, so 2.12 to 2.14 is one line). Otherwise
the bus is held, decided again on every reconcile. A hold offers a safe image when there is one.
When servers are more than a line apart it says no image is safe and names the ways out, removing
the annotation (which loses the bus's data) among them. A bus on the image the operator renders
(a pin included), at its record and not walking, is read again only when a bus pod changes, and
only once its last read found every server that answered at the record. Until then every
reconcile reads it, so a hold is never reported `Current` because the bus looks steady. A server
that doesn't answer doesn't keep it reading. So the walk never
renders below what has run.

**Amended 12/10 (#8986):** the walk counts as done once the record reaches the operator's
version, which a server read raises before the roll to it finishes, and an operator that restarts
during the last roll has no walk progress to go on. So a busReplicas change and a bus reshape on
a walked bus (a record, not a pin) also wait while the bus StatefulSet's roll hasn't finished: the
controller hasn't observed its spec, or a server isn't on its new revision, Ready or not. A server
that isn't Ready on a settled revision doesn't hold them, since a shrink is how a person brings
such a bus down. The Event or refusal names the StatefulSet and how many servers are updated and
Ready. A server whose pod is terminating or missing on a settled revision doesn't hold them either:
the revisions decide, and a pod that isn't terminating on another revision is a roll reverted to
the current one. The walk also counts as under way until a read of the servers finds every one
that answers at the record, which holds these changes over servers more than a released line
apart under a steady StatefulSet, and after an operator restart until its first read. Until then
`A2ABusServerVersion` says `Stepping`, naming the servers behind, never `Current`, unless the bus
is held, when it is absent and `A2ABusImageHeld` says why.

**Amended 12/10 (#8688):** a hold leaves the bus StatefulSet as it stands, so an image in its spec
that would move a server against the hold rule kept rolling: a newer image set by hand, which can
restart a server before the operator replaces it, or the operator's own image over servers more
than a released line behind it. The operator now judges the image in the StatefulSet's spec on every
pass that reads the servers. While it would move a server that answers below what has run, or more
than a released line in one step, and a roll of it is pending, the operator sets
`rollingUpdate.partition` to the lowest ordinal already on the new revision, read from the live
pods, and annotates the StatefulSet `kubeagents.x-k8s.io/a2a-bus-roll-frozen`. No further server
rolls, and a recreated pod comes back on the revision it ran: below the partition, the current
revision, at or above it, the new one. A partition of the replicas instead would bring a pod that
had moved back on the older image, over stores the newer one wrote. When the pods on the new
revision aren't the top ordinals, no partition keeps every pod where it is; the operator holds them
all and says so. A frozen bus is read on every reconcile. The partition goes back to 0 only once
every server answers and the image is safe for each, and only a partition the operator set is
released. The freeze can't hold an OnDelete StatefulSet, and a hold's message says so.
Known limits: after an image is set back by hand while frozen, or set to a third image that still
moves a server unsafely, a pod that had moved sits on a revision that is neither the current nor the
update one. No partition keeps it there: the StatefulSet controller rolls every pod at or above the
partition onto the update revision, so a partition at its ordinal would roll it onto the newest
image now. The operator keeps the partition above every such pod (the replicas when no pod is on the
update revision), which leaves it running what it ran, and the hold names each such pod, its image
and the current revision's image, which a recreate brings back (amended 12/14, #9300). A moved pod
that is gone or terminating by then is recreated on the StatefulSet's image, not the one it ran, and
the hold's "comes back on the revision it ran" holds only while the image isn't changed again. A
safe image releases the freeze as usual. The OnDelete note goes only into a hold: it freezes
nothing, so a pass with no hold doesn't report `RollPaused` (#9301). And servers added by a scale-up while frozen start
on the new revision. A freeze that takes over a partition a person set records it (annotation
`kubeagents.x-k8s.io/a2a-bus-roll-prior-partition`) and restores it on release, not 0. The partition is
written with its own field manager, never the operator's apply, so an operator from before this
change, which applies the StatefulSet without an update strategy, leaves it as it stands after a
rollback and doesn't release it either.

**Amended 12/11 (#9227):** the record is raised from a tag before the roll, and was never
lowered, so a version no server ran held the bus for good: a pin reverted before any pod moved, or
a tag that doesn't name the binary it carries. The operator now also records, in
`kubeagents.x-k8s.io/a2a-bus-server-version-ran`, the newest version any server has reported from
`/varz`. It only ever raises it, from the servers, before anything reads it, so a value set down by
hand can't fall below a server that runs now. It is stamped with the record this operator last wrote
beside it: a record that doesn't match the stamp was changed by another writer (an older operator
after a rollback raises the record from the servers but doesn't know the annotation, or a person),
and that version counts as run. On a fresh install it is written as nothing run yet beside the
first record, which comes from a tag before any server runs. When the record is above it, every server answers,
and the operator no longer targets the recorded version, it lowers the record to it. It does so
only where the StatefulSet is left on an image no newer than that. Mid-roll a server that is
restarting doesn't answer, and one that came up on the new version has already raised the
annotation, so a real roll is never undone. The record keeps its meaning, so an operator that
doesn't know the annotation is guarded as before. With the annotation absent (state from before
this release) it is seeded from the record, so a record stranded then is not lowered: it still
needs the hand edit the upgrade notes give: the record set to the version every server's `/varz` shows.
A writer that leaves the record's value as it stands goes unseen: if an older operator,
after a rollback, rolls every server to the version already recorded and a person then sets the
StatefulSet back to an older image by hand, the record is lowered after the roll forward, and the
hold that would report that downgrade doesn't appear. A pinned image that won't pull leaves its
pod's server unread, so the record isn't lowered and the bus stays held, as before. The fix-up by
hand goes partition first: note the bus StatefulSet's `spec.updateStrategy.rollingUpdate.partition`,
then set it to the replica count, so no pod is rolled onto another image. Then check that each
stuck pod's server container never started (restart count 0, no running or terminated state); if
one started, that version ran, so roll forward instead. Otherwise set the StatefulSet's server
image back to one the bus ran and check again. Delete each stuck pod (an OrderedReady StatefulSet
doesn't replace it on its own) only once the StatefulSet's `status.currentRevision` equals its
`status.updateRevision`: a deleted pod comes back on the current revision, which after an
unfinished roll can be older than the image set back. Once every server answers, the record lowers
itself; then set the partition back to the value noted. The operator's roll freeze doesn't take
over the partition here, since the image set back is safe for every server that answers; if the
StatefulSet already carries `kubeagents.x-k8s.io/a2a-bus-roll-frozen`, the operator releases the
partition itself.

**Amended 11/13 (#5708):** with `A2A_NATS_DEBUG=true` in the operator's own environment, the
bus config carries `debug: true`. CI sets it through `operator.extraEnv`, so a failing run's
server logs show the meta group's raft votes, terms and peer updates. It is never a CR field
or a chart value of its own; only the chart's general `operator.extraEnv` reaches it. It is debug and never trace, because trace logs protocol frames and
payloads and CI logs are public; debug names connections and the public keys they
authenticated with. CI's failure collector keeps the first 2 MiB of each server's current log file beside the
tail, since a long debug run can push the bring-up out of the tail. A file the kubelet rotated
at 10Mi has lost the bring-up, and the head file then says so.

**Changing the server count empties the bus.** A server that restarts in cluster mode
finds its standalone streams unassigned in the new metadata layer and deletes them as
orphans; going back, a standalone server refuses to load an R3 stream. Either way the
provision Job then recreates every stream and bucket empty. So setting `busReplicas` on
an install whose bus already runs another count is a conversion, and its cost is the
bus's contents: task history, the topics journal, and the KV buckets. Converting without
that loss is #4225 (a copy into a new cluster before the switch).

**Amended 10/30 (#3274):** so the operator does not convert. An existing bus keeps the
count it runs: a `busReplicas` that asks for another count is held to the running one,
with an `A2ABusConversionRefused` condition and Warning, and the admission webhook
refuses the edit with the same message. #4225 lifts that refusal in the same change that
adds the migration, so no release can convert without it.

**Amended 10/31 (#4225):** the refusal is gone, and a change between one server and three
starts a migration that keeps the bus's data. The operator runs it as phases on
`status.busMigration`, reported by the `A2ABusMigrating` condition, and the webhook refuses
another `busReplicas` change while one runs.

- **Three to one**, in place: the operator's pin Job moves every stream's leader to server 0
  and scales it to one replica while the bus is still a cluster, then the bus renders one
  server. Writes keep flowing.
- **One to three**, by copy: writes are frozen (no workload but the migration reaches the bus; console
  and web logins drop, and the gateway and bridge cannot publish), the operator's pods
  snapshot every stream to a one-pod staging volume, a pod with no bus identity digests the
  snapshots, the operator deletes the single server's streams (the snapshot holds them), the bus renders three servers, and the operator's restore pod restores each
  stream in order, checked against the operator's policy for it before and after (an attempt that fails partway is
  retried only after the server's cleanup of it has had time to run, and every restored stream
  is checked to be still there at the end), raises it to three replicas, and waits (up to 5 minutes of post-raise wait across all streams) until every replica is
  current at or above the snapshot's last sequence and every restored durable consumer answers from its leader with its pre-raise ack floor and delivered sequence intact — immediately deleting, restoring again at one replica, and raising again any stream whose elected leader reports a last sequence below that sequence, or whose raised durable leader loses its pre-raise progress (without waiting for followers to catch up), within the stream's 30 total restore attempts — before restoring the next stream. Each stream comes back
  at the rendered `max_bytes` and `max_age`, and its `max_consumers` is widened to the render's
  but never narrowed: JetStream fixes it when a stream is created, so the restore is the one
  moment it can grow, and a wider stream's consumers must still fit (amended 11/18). The way
  back restores each stream as the snapshot recorded it, its width included.
- **A failure** turns the run back: before the shrink, the pinned streams go back to three
  replicas; after the conversion, the cluster's partial copies are deleted, the bus renders one server again and the same snapshot is
  restored into it. A failed undo stops for a person, as does a failure with no way back (after the shrink, or in the release), and the condition names the step.
  A rollback that failed keeps the write freeze and the snapshot. The person retries it or gives
  it up with an annotation on the PlatformAgent that names the run; an unrelated spec change
  does neither.
- **Reshape**, on request only (the `kubeagents.x-k8s.io/bus-reshape` annotation): TASKS alone is
  snapshotted, deleted and restored at the width the CR renders, at the count the bus runs,
  behind the same write freeze as one to three, with the same way back. It starts only on a
  provisioned bus whose live TASKS is narrower than the render, and never twice for one
  annotation value, which the bus StatefulSet records. The run's phases are only names the hold below
  knows, so an operator rolled back to the release that added the hold holds a reshape too
  (amended 11/19).
- **A run of a leg this operator does not run** (one a later release started, found after a
  rollback) is held where it is: nothing advances, the freeze and the provision hold stay, and
  the bus keeps its count, until the operator that started it is back or a person gives it up
  with the same abandon annotation. It is never retried. `Reshape` is reserved in the leg enum
  for such a leg (amended 11/19).

**Amended 12/31: one to three starts only on servers at NATS 2.12.8 or later.** A server before
2.12.8 can panic (a nil pointer in `startClusterSubs`, from `processClusterUpdateStream`'s
scale-up branch) when a stream just recreated by a restore is raised from one replica to three,
which is the restore's own sequence. Upstream fixed it in nats-io/nats-server commit
44b6d0b730, first released in 2.12.8; 2.11.17 is the last 2.11 release and has no fix. Before a
one-to-three run starts, the operator reads every server's `/varz` (the walk's read, not the
version record, which the guard seeds later in the same pass and which a pinned image or an
unreadable record leaves out of the walk). The run starts only when every server answers with a
full version, the oldest at 2.12.8 or later. Otherwise the bus keeps its one server, and the
`A2ABusMigrationHeld` condition (`ServerBelowGrowFloor`) names the oldest version and its
servers, or each server whose version could not be read; the reconcile reads them again every
15 seconds. The walk ends at the operator's pin, above the floor, before any migration starts,
so an old server holds only a pinned image below 2.12.8 or servers older than their record shows (the first pass after an upgrade from a release that wrote no record); a server down or restarting holds until it answers. Three
to one, and a run already under way, aren't held. The bus version workflow runs the
one-to-three restore tests only on versions at or above the floor; on every version it runs the
operator's start against real servers, which expects the refusal below the floor.

**Amended 11/12 (#5708): a multi-server bus provisions only once its meta group is formed.**
The servers start in turn (`OrderedReady`), and a member reports ready before a JetStream meta
leader exists, so the first two elect a leader and the third joins later. Twice in CI, on GKE
Standard, the third never joined although every server held its routes. The leader then refused
every R3 stream with a bare "no suitable peers for placement", and the provision Job retried until
the run timed out. So before the provision Job is created, the operator reads each server's `/jsz`
at its pod IP: the bus pods have no per-pod DNS names, and the client Service would answer from one
server at random. The group counts as formed when a quorum of servers report one leader and that
leader lists every other server as a current peer. Until then the Job waits, and the
`A2ABusMetaGroup` condition names the server outside.

A server still outside after 3 minutes is restarted once, under every one of these guards:

- it is the only server outside;
- the rest are a quorum without it;
- the bus hasn't been provisioned yet, and no server holds a stream or consumer, so no only copy of
  anything can be on the stray;
- the stray's own meta node has started (it reports the group's size), which nats-server does only
  after recovering its store from disk;
- the bus StatefulSet doesn't already record it as restarted.

The record is an annotation the operator writes before the delete, with its own patch, so the
StatefulSet's server-side apply leaves it. A new bus starts without one. A server still outside after
its one restart stays named in the condition, for a person.

**Amended 11/18 (#6273): a fresh bus that agrees no meta leader at all is restarted whole, once.**
Once in a nightly, one server campaigned alone and its peers' votes never reached it, so no leader was
ever agreed, and there was no single stray to restart. After the same 3 minutes, every server is
restarted once, under the same guards: the bus hasn't been provisioned, no server holds a stream or
consumer, every server's meta node has started, and the record names none of them yet. The record is
written first, with every server, so a pass that dies part-way, or an operator restarted mid-way,
never tries again: a partial restart counts as the one attempt. An `A2ABusMetaGroupRestarted`
Warning names the servers. A bus still without a leader after that keeps the condition, which says
every server was restarted once and leaves it for a person.

If a server isn't running while the others are (its pod absent, being deleted, or not Running,
as the restarted one is for a while), the Job waits for it under `ServerNotRunning`, and nothing
is restarted on that account. If a running server's view can't be read, or no server is
running at all, the verdict is unknown: nothing is held or restarted, and the condition names
the unreadable server. The check also runs when the provision Job is re-created on a running bus (its 24 h TTL, or a
digest change). There it can hold that re-run and set the condition, but it never restarts anything on a bus that
has been provisioned. On a provisioned bus, a server outside the meta group is the bus poller's to report and
repair (the 12/03 amendment below).

**Amended 12/03 (#7907): a provisioned bus says when a server is outside its meta group.** Once, an
upgrade that rolled a provisioned three-server bus left one server outside the meta group for over
ten minutes, its meta lag rising, with `Ready` still `True`, until a person deleted its pod. The
check above didn't see it: it runs only before a provision Job. So the bus-stream poller, every five
minutes on a provisioned bus of more than one server that is settled (no roll or conversion, and no
bus migration under way: a migration removes the condition and its record for its run), also reads each server's `/jsz` and writes `A2ABusServersCurrent`. A
provisioning Job held or running doesn't stop it: a roll that re-creates the Job holds it until the
meta group forms, which is when a stuck server has to be named (reproduced on a live re-baseline,
where only `A2ABusMetaGroup` said so before). The read
goes to each server's monitor port, which the bus fence admits by the operator's own identity, so it
runs with or without the metrics exporter; without that identity the condition is removed.

A server the agreed leader hasn't listed as current, seen that way for at least 5 minutes, turns it
`False` (`ServerOutsideMetaGroup`). The clock is the poller's memory, so an operator restart starts it
again for a server not yet named; a server already named keeps its time across a restart, from the
`kubeagents.x-k8s.io/a2a-bus-meta-outside` annotation. A bus migration removes that record with the condition, so a server still outside after one is timed afresh. A poll that can't read a server pauses it, a server not running (usually one being restarted)
restarts it, and a check allows a tenth of the poll interval so a poll landing a few seconds early in
its tick doesn't hold the report a whole extra poll. For one stray the message names the server, the
leader, since when, and what the operator did about it (its restart, or the guard that holds it back),
not a delete command. With no leader agreed
at all, it says the bus can't place or change streams and isn't one stray to restart. A `False` that
named a server since back, while another left a moment ago, gives way to `True` (`NoneOutsideLong`).

`Degraded` follows `False` with `A2ABusServerOutsideMetaGroup`, ranked below the reasons that report
lost function and above the spec's resource refusals. `Ready` doesn't: every bus stream is created at
the bus's replica count, so with one server out the others still hold each stream's quorum, and what's
lost is the room for one more failure. Measured on a provisioned three-server bus across 27 restarts,
with and without a `nats.conf` change, a restarted server was listed current within about a second of
its pod turning Ready, so 5 minutes is two orders of magnitude above a healthy rejoin.

The operator then restarts a named stray once, by deleting its pod, under every one of these guards
(#7907, the maintainers' decision):

- it is the only server outside, and the leader the others agree on lists them as current, so they are
  a quorum without it;
- every stream it hosts, and every stream it is a member of on another server's report, keeps a
  majority of current replicas on the other servers, read from each server's `/jsz?streams=true` only
  once a candidate exists and judged from each stream's own leader's report, counting only this
  bus's servers. An R1 stream on it alone, a stream it leads, a member nats-server can't name, or a
  server whose streams can't be read all refuse;
- its meta lag at this poll is at least what it was at the last one (or the leader doesn't list it at
  all, two polls running), so a server catching up is left to finish;
- the bus isn't rolling (the StatefulSet's revisions agree and every replica is ready and updated),
  no bus migration holds provisioning, and no config reload is pending, since the reload path can
  restart a server itself;
- the StatefulSet's `kubeagents.x-k8s.io/a2a-meta-repaired` annotation doesn't record a restart of it
  for the current revision or in the last 24 hours.

The record goes on the StatefulSet before the delete, with its own optimistically locked patch, so a
roll that starts mid-poll leaves no record and no delete, and a failed delete or an operator restart
never leads to a second one. A record that can't be read refuses, and a server still outside afterwards is left for a
person. A restart is a Warning `A2ABusServerRestarted` Event naming each guard's reading. A guard that
holds it back is named in the condition's message and, when it changes, in a Normal
`A2ABusServerRepairHeld` Event. The repair needs no permission the operator didn't hold: it deletes
bus pods for the fresh-bus repair already.

**Amended 11/17 (#6147): a one-server bus says it is not highly available.** On `busReplicas: 1` the operator
writes a Normal `A2ABusSingleServer` Event once per episode: each bus pod first seen Running under a new UID,
and once per operator start (an in-memory record per agent, so a restart or leader failover repeats it once,
which is accepted). The Event names the outage a drain or upgrade causes, typically about two minutes and longer after
a node scale-down, and links the conversion
to three servers. Ready and Degraded are untouched, and none is written mid-migration. The lone pod gets no
PodDisruptionBudget and no `safe-to-evict: "false"`. #6040 found that on GKE Autopilot that annotation holds
scale-down and node auto-upgrade for at least seven days, per GKE's extended-duration Pods page, and the
operator can't tell Autopilot from Standard.
After a node scale-down, GCE can keep the released disk attached to the node being deleted for tens of
minutes, so the replacement waits in `FailedAttachVolume`; on three servers the bus serves on two meanwhile.

**The customer operates this.** Server restarts - rollouts, node drains, PV failover - are
routine operations, not incidents. That fact drives the resilience contract below more than
any other input.

## Streams and retention

**One retention rule before any layout: acknowledgement must not delete.** The durable
stream is the audit substrate for inter-agent traffic, so a message's lifetime is the audit
window, not the delivery lifecycle. Concretely:

- All message streams use **limits-based retention** with an age window. Interest and
  workqueue retention are ruled out - both delete on ack, which destroys replay exactly when
  you want it (after the interaction completed and something looks wrong.)
- Consumers are **durable push with explicit ack** - the downstream can ack, so
  server-tracked delivery is correct. `MaxAckPending` is the back-pressure valve, set per
  stream class.
- Replay is a read, never a consume. Nothing an auditor does can change delivery state.

Streams bind to the payload spec's subjects and topic classes:

| Stream            | Subjects             | Retention                                                        | Consumers                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| :---------------- | :------------------- | :--------------------------------------------------------------- | :----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `TASKS`           | `a2a.tasks.>`        | Age window W (72h dev default), `max_msgs_per_subject: 4096`, R3 | One durable per profile, held by the dispatcher, on `a2a.tasks.{profile}.*.in`, `MaxAckPending` ~50 per profile - per-profile consumers so one capped or crash-looping profile's unacked backlog cannot head-of-line block another profile's dispatch. `tasks/get` is an ephemeral replay of `…events` and `…supervisor` together, in stream order, never a consume; the supervisor's terminal has its own subject token since 9/9, and both match this stream's filter.                               |
| `PROFILE_SUBMITS` | `a2a.submit.>`       | 72h, `max_msgs_per_subject: 1`, 1GiB (amended 10/28, #4121)      | The AgentProfile submissions. One durable per (profile, tier, kind), made only by the operator and read only by the dispatcher, which holds each submission for its task's life. A bus migration deletes and recreates them with the stream, and its restore reads them; the console holds direct get by subject, to show a profile task's prompt. `max_consumers` is the durables' allowance (64).                                                                                                    |
| `DISPATCH_STOPS`  | `a2a.stop.>`         | 24h, `max_msgs_per_subject: 1`, 64MiB (amended 10/30, #3655)     | The gateway's stop records for AgentProfile tasks, one per task, written only by the gateway and read by the dispatcher by subject, per profile it dispatches for. Outside `a2a.dispatch.`, because the dispatcher publishes there. No consumers. Each record carries a message id drawn per publish and is sent again under it when its ack is lost (#8493), so the stream's duplicate window (2m, the default) must stay non-zero. The browser credentials are denied it, and the dispatch subjects. |
| `DIRECTORY`       | `a2a.agents.>`       | `max_msgs_per_subject: 1`, R3                                    | Last-value; the tombstone replaces the card                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `TOPICS-STATE`    | state-class topics   | `max_msgs_per_subject: 8`, no age limit, R3                      | Read latest-per-subject                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `TOPICS-JOURNAL`  | journal-class topics | `max_age: 30d`, R3                                               |                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |

State and journal topics both live under `a2a.topics.>`, so the two topic streams' subject
lists are rendered per topic from the provisioned registry - which topics exist is already
config, and the retention class lives there too. Shared fan-out (blueprints, config
availability) is the shared topics; recipients that must confirm receipt get durable
consumers on the topic streams. Heartbeats (`agents.hb.>`) are core NATS, outside
JetStream, per the payload spec.

Everything is R3 in production. Status and artifact events are the bulk of the volume and
the tempting place for a cheaper R1 class, but they are also the replay and audit record,
and R1 loses them to a single node failure. Audit wins. The cost knob is W, not replicas.

Every stream also carries a hard `max_bytes` cap with `discard: old` alongside its age
limit (dev defaults: 8GiB `TASKS`, 1GiB each for `TOPICS-JOURNAL`, `TOPICS-STATE`
and `DIRECTORY`; an existing stream keeps its cap, and the provision Job reports the edit that lowers
it and whether that is safe yet). A runaway telemetry flood drops oldest chunks early; it never fills
the PV and stalls the whole JetStream deployment, which would take `runtime-state`,
`session-state`, and discovery down with it. The honest cost: under byte pressure,
replay completeness degrades oldest-first - a running task's early events can age out of
a flooded stream - and the byte-headroom alert below exists so that state is paged on
before it is reached.

`TASKS` carries one further limit, `max_msgs_per_subject` (4096; amended 9/16). The cap
above is stream-wide, so one runaway task - a looping harness, a gigabyte of streamed
artifact text - could consume the whole 8GiB budget and, under `discard: old`, evict
every other session's history on the way out. The per-subject cap makes a runaway pay
for its own runaway and nobody else's. Be precise about what it is not: a session's
publish grant is `a2a.tasks.<pod>.*.events` - the task id is not part of the attested
claim, so the grant cannot name one - and a session can therefore mint unbounded
distinct subjects by inventing task ids. A per-subject cap is not a per-publisher
budget, and JetStream has none to reach for. Closing that is a change to the callout's
narrowing, not a stream flag.

The replay consequence, stated rather than discovered later, because `discard: old`
evicts the OLDEST message on a subject first: the oldest event on a task's `…events`
subject is its `submitted` status-update, which assertion 9 requires and which
`FoldTask` folds into `StatusHistory[0]`. A task past the cap replays without its head -
the terminal state survives, the beginning does not. That is only acceptable because the
fold now says so. `lib.Task` carries `SubmittedMissing`, the assertion-9 observation and
the sibling of `PostFinalDropped` for assertion 10, so a truncated replay is a
degradation a reader can see rather than a short history it cannot distinguish from a
real one. On the number, sized against the publisher that means it rather than the
well-behaved one: the render sets no `max_payload`, so NATS' 1MiB default is the
per-message ceiling and 4096 messages is a ~4GiB worst case on one subject - half of
the 8GiB stream since #4476, so a subject that means it can still evict half the other
sessions' history; the per-subject cap bounds a runaway, not a determined publisher. The worker adapter's own result chunks are 256KiB, so a task built out of
those reaches nearer 1GiB at the same count, but that is a property of one publisher and
not a bound the bus enforces. A chat-driven task emits single digits to low hundreds of
events; reaching 4096 is already a loop or a gigabyte of streamed artifact text. The
alternative that would refuse the write instead of evicting the head, per-subject
`discard: new`, is unavailable: JetStream only honours it under stream-wide `discard:
new`, which contradicts the rule in the paragraph above.

The cap is not on `…events` alone, and the class it also lands on fails more quietly, so
the cap does not ship on its own. A task's `…in` subject holds its originating
`kind:message` submission and then every steer, follow-up and cancel sent afterwards, all
under the same 4096. A worker reads that subject on every start to recover the request it
is executing. Steers are `kind:message` too, and no envelope field marks one as the
submission, so a scan from the beginning returns the oldest surviving steer once the head
is evicted, and the worker executes it as if it were the request. There is no
`SubmittedMissing` on this side, because nothing folds `…in`, so the substitution would be
invisible to the worker and to a reader alike. Reaching 4096 inbound messages on one task
takes a looping delegator rather than a chat, and the only publisher to `…in` is the
gateway - a session's grants carry no publish there at all. So it is rarer than the
`…events` case. But where that one degrades a history, this one changes what the task is,
which is why it is closed here rather than accepted.

The fix puts the answer on the pod rather than on the message. The gateway publishes the
submission before it spawns the session pod, and the ack carries that message's stream
sequence, so the spawner can simply say which one it means: `A2A_ORIGIN_SEQ` in the pod's
env. The adapter opens its `origin` consumer at that sequence and checks what comes back,
because nats-server does not reject an evicted start sequence - it silently delivers the
next message the filter matches, which on this subject is exactly the steer. A mismatch is
a refusal to run, naming both sequences. Marking the submission on the envelope instead
was the obvious cheaper move and does not work: an unmarked head means either "evicted" or
"published by an older gateway", and those are the two cases the check exists to separate.
Evidence about a message cannot travel on that message. On the pod, absence is
unambiguous - it means an older spawner - and a current spawner that cannot determine a
sequence writes `unknown` rather than going quiet, so the degraded path is legible instead
of merely silent.

A get-by-sequence would have been simpler than a consumer and is not available: a session's
grants withhold `STREAM.MSG.GET` and `DIRECT.GET` on purpose, since neither is
subject-scoped and one grant for either reads the whole task plane. A consumer's filter
subject rides its CREATE subject and is already granted per session, so the check costs no
new reach - only a different `deliver` policy on a consumer the worker already creates.

Worth being exact about how loud the refusal actually is, because it is quieter than it
reads. The worker returns the error and exits non-zero, so the message naming both sequences
lands in the pod's log and nowhere else. What the delegator sees is the supervisor's sweep
closing the task `failed` with its generic note - "session pod exited without a terminal
event" - which is a visible failure but not a diagnosis. That is still the right trade
against the alternative this replaces, where the worker ran the wrong input and reported
success. But the refusal is deterministic and permanent, so an operator who does not read
the pod log before the sweep deletes it gets a task that fails forever with no stated cause.
Carrying the reason onto the bus means the worker publishing its own terminal, which it does
not do here - not because the ids are out of reach, but because the adapter takes
`contextId` and `correlationId` off the origin envelope and nowhere else, and that read sits
downstream of the refusal. The values are already on the pod: the spawner annotates every
session pod with both before it starts. Left open below.

What an install that already has a `TASKS` stream gets from the cap is nothing, and the
deployment says that rather than implying otherwise. Provisioning is create-only - the
`stream info X || stream add X` guards never edit - so every limit this render has gained
since an install's stream was created is absent from that stream, and a re-run does not
add it. That is a property of the identity and not only of the script: the grant the
callout mints for the provision principal is `$JS.API.STREAM.CREATE.<s>` and
`$JS.API.STREAM.INFO.<s>` per stream and nothing else, so the Job could not edit a stream
if it tried. Converging would mean adding `$JS.API.STREAM.UPDATE` to the one principal
that runs unattended on every reconcile, next to the DELETE and PURGE that entry already
refuses itself for the reason written beside them. The provision script's closing block
reads the live stream back and reports the gap: it names the `nats stream edit` that
closes it, and what the edit costs. Applying a per-subject cap is a tightening, and a
tightening evicts on every subject already over the limit the moment it lands.
Truncating a running install's task history as an automatic side effect of an operator
upgrade is not a decision provisioning takes on an operator's behalf, so it reports and
exits clean. What it reports that way is the absent bound - a stream carrying no
per-subject limit at all. A stream carrying some other finite cap is bounded already, so
it is reported as drift between the stream and the render rather than as that gap; an
operator who chose the number is not told their stream predates the limit. The
`max_consumers` gap in the same
block is treated the other way - it refuses - because a short consumer budget is not a
bound the install never had but a shortfall with a load-time failure already attached.

Where that report lands: the pod log, and an Event on the `PlatformAgent`. The script
still exits 0, so the Job completes and the CR reads `Ready` - the gap is a report, not a
failure - but the closing block also writes the finding as one line of JSON to the
container's termination message (`/dev/termination-log`, the kubelet's default; `{}` when
it found nothing), and the reconcile that first sees the Job `Complete` reads that off
the Job's succeeded pod and records a `Warning` Event, reason `TasksSubjectCapMissing`,
naming the Job, the live and rendered caps, and the `nats stream edit` with its cost. It
stamps the Job with an annotation so later passes over the same completed Job add
nothing; the 24h TTL removes the finished Job and the next reconcile recreates it under
the same digested name, so an unfixed gap is reported once per run, roughly daily, and
`kubectl describe platformagent` shows it without anyone reading a pod log. It is an
Event and not a condition because it is a fact about the live stream that a Job
discovered, not a state the reconcile converges on; the operator's `Recorder` field
draws that line once. The `max_consumers` refusal in the same block already fails the
Job, which reaches the CR as `Degraded`/`A2AProvisionFailed`.

W is TBD - see Open questions. It is not just a cost knob; see the audit section.

Fourteen KV buckets ride the same JetStream deployment:

- `runtime-state` - which agents are alive, what is in flight. Runtime state does not
  belong in git, and this is where it goes instead.
- `session-state` - the gateway's session registry (session key, `contextId`, current
  pod, roster, and the active task's bounded ask echo - user content, deliberately; the
  gateway design owns the content-vs-identifier rule), and under `refused.<backend>.` the
  home posts the chat.notify route refused for want of a home channel (agent output, bounded
  in count and age; the gateway design's "Proactive posts"). The gateway's user is the only
  writer by grant, and since the 8/31 narrowing the only reader too, the hourly compact's
  `kv-compact` principal below aside: no other user holds `$KV.session-state.>` on either side, and the web user's consumer-create route
  INTO the bucket - a push consumer bound to `KV_session-state` - is closed by the
  per-stream enumeration. One write route survives and is the deliver-subject residue
  recorded with the web user below, not an exception to it: a consumer created on a
  granted stream may aim its deliver subject at `$KV.session-state.>`, and the server's
  own replay publishes land as bucket revisions. What the gateway reads back is
  corruptible that way - current pod name, bus session name, roster - so "only writer"
  is a statement about grants, not a property the subject list enforces. The residue's
  closes are the residue paragraph's: the callout, or a separate account with an
  export/import.

  The bucket keeps one message per key and nothing ages out, and the gateway deletes keys
  as routine (a finished task, a door task, an ended session, a released warm pod), so
  every delete leaves a delete marker that stays until something purges it. With
  `discard: new` a bucket full of markers refuses every write. The bus's nats 2.11 has a
  marker TTL, but turning it on can't be undone on a stream, so it stays off until no
  release that might roll back runs 2.10 (#8031). What keeps it bounded is an hourly Job the operator creates for itself
  (no CronJob): the operator binary's `kv-compact` (on the operator image, as the bus
  migration's pods are) as its own callout principal, `kv-compact`. It lists each key's
  last message, headers only, and purges each marker older than 30 minutes up to the
  marker's own sequence, so a marker younger than that stays for a watcher that hasn't
  caught up, and a key the gateway writes again while the compact runs keeps its new value
  (a purge of the whole key, as `nats kv compact` does, took that value too). `kv-compact` holds
  `STREAM.INFO`, a consumer create filtered to the whole bucket, consumer delete, flow
  control and `STREAM.PURGE` on `KV_session-state`, and nothing on any other stream, no
  topic and no account-level request. Neither `provision` nor the gateway holds a purge
  anywhere. What its grants can't take away: it could read every value in the bucket, the
  bounded copy of a task's ask included, since its consumer create can't be held to
  headers only (the compact asks for headers only and reads no value); the purge's subject filter and keep count are body
  fields, so it could purge the whole bucket, live keys included, not just markers; its
  consumer delete takes any consumer name on `KV_session-state`, the gateway's own watchers
  there included (they end, and the gateway makes them again); and its consumer create
  carries the deliver-subject residue below. A run that fails is one
  failed Job an hour: no retry, a five-minute deadline, removed an hour after it finishes.
  The first run after an upgrade can be one: a completed provision Job doesn't show the
  callouts serve a map with `kv-compact` in it yet. The compact holds every listed
  marker's key and sequence in memory before it purges, so its pod has its own 768Mi memory limit
  and a `GOMEMLIMIT` of 640MiB, so the Go runtime collects before the limit rather than
  letting its heap reach twice the live set; in a bucket near full, a run purges until its
  deadline and the next hour's carries on. No compact starts while a bus migration holds
  provisioning; one already running then finishes or fails inside its five-minute deadline.

- `cap` - capability entries per the capability envelope design
  (`docs/architecture/09-capability-envelope.md`), which landed on KV-backed
  capabilities. **Armed 9/9**, and the one bucket here whose grant story is a read
  _denial_ rather than a writer narrowing: the gateway may publish under
  `$KV.cap.root.*` and may not read the bucket by any route, no broker may read it at
  all, and the capability verifier is the only principal holding read on an entry. The carve-out
  is `$JS.API.STREAM.CREATE.KV_cap` and `$JS.API.STREAM.INFO.KV_cap`, held by the
  callout-authenticated `provision` principal the rendered Job runs as and by the static `seed`
  identity the hand-applied tooling still uses - the `kv info cap || kv add cap` guard needs both
  verbs, and neither returns an entry. Nothing deletes an entry, so the bucket has a max age
  (#8910): the operator's bound on the longest an entry can still be resolved, at least 7
  days, longer when a profile's queue timeout needs it (`a2aCapBucketAge`). The bound is
  in the provision Job's spec, so a change in it re-runs the Job. The provision Job creates the bucket with it and doesn't edit an existing one. When the
  bus poll reads an existing bucket's age under the bound, the operator raises it with a
  one-shot Job (#8958). The Job runs as its own per-run principal, holding only
  `$JS.API.STREAM.INFO.KV_cap`, `$JS.API.STREAM.UPDATE.KV_cap` and its own inbox, and the
  identity expires with the run: it holds the update only inside its run's 15-minute window. It
  sends back the config it read with only the max age changed, never lowers the age it read, and
  reads it back; a config change that lands between its read and its update is overwritten. The
  operator removes its ServiceAccount, Job and identity when the run ends. Outside a run, the
  bucket's stream update is held by the bus migration's step principal in its Pinning,
  Unpinning, Restoring and RollbackRestoring phases of a shrink or grow. The provision Job also checks the bucket's fixed
  limits on every run (the deny on deletes, discard=new, its subject, one value per key, a
  byte limit not below the render's) and fails if one is gone. The `A2ACapBucketHealthy`
  condition turns False at 80% full; at 100% new mints are refused. That asymmetry is
  the point - the minter must not be able to see what anyone else minted - and because
  it is a denial it has to be enumerated over every principal on the bus rather than
  asserted of one. 09 §3 owns the entry shape; the permissions are asserted in
  `a2a/authcallout` against the config the operator renders.
- `feedback` - the 👍 and 👎 ratings chat users gave the gateway's answers, each with the
  exchange it rated: user content that can hold cluster data. One of the buckets with a
  max age (`--ttl=720h`), which is its retention, and capped at 64MiB, which 👍 and 👎 share:
  past it a new rating is refused until older ones expire. The gateway's user is
  the only reader and writer of its records by grant, with the registry's four verbs on
  `KV_feedback`; provision and seed hold STREAM.INFO on it, which can list its keys (task
  id and rater),
  and the session-state deliver-subject residue above applies to `$KV.feedback.>` the
  same way. The gateway keeps nothing in a bucket without a max age. The chatops gateway
  design owns what a record holds ("Answer feedback").
- `people` - one hashed key and a last-put time per chat person the gateway has seen. Another
  bucket with a max age (`--ttl=720h`), which is its retention: NATS deletes a person
  30 days after their last turn. Capped at 32MiB, about a hundred thousand entries: past it
  a put is refused and the count under-counts. The gateway's user is the only reader and
  writer of its records by grant, with the registry's four verbs on `KV_people`; provision
  and seed hold STREAM.INFO on it, which can list its keys (the hashed key alone), and the
  session-state deliver-subject residue above applies to `$KV.people.>` the same way. The
  gateway counts nobody in a bucket without a max age. The
  [human interaction readings design](human-interaction-readings.md) owns what a record holds
  ("People").
- `PROFILE_LEASES` - each AgentProfile task's liveness lease, keyed
  `<profile>.<tier>.<pod>.<task>` (#3655). The dispatcher is its only writer, by grant.
  Workers renew by publishing on their own `a2a.dispatch.<profile>.<tier>.<pod>.lease`
  subject and hold nothing on the bucket, because a put on a KV bucket can carry
  `Nats-Rollup: all`, which purges every key, so any worker with a put grant could wipe
  every lease. No max age: the dispatcher reads expiry from each record, so a restarted
  dispatcher can still read every lease it has to re-adopt or fail. Provision and seed
  hold CREATE and INFO on it for the info-then-add guard. The dispatcher design owns
  what a record holds (`lib.LeaseRecord`).
- `SCHEDULED_REPORTS` - one record per finished run of a schedule trigger, keyed
  `<jobKey>.<taskID>`: the report, its delivery status, and where it was posted. The gateway
  writes it before any post and is its only writer by grant, with STREAM.INFO, DIRECT.GET,
  and CONSUMER.CREATE and CONSUMER.DELETE on `KV_SCHEDULED_REPORTS`; the consumer verbs are
  the console's `#scheduled` read, which lists the keys by their headers. A 90-day max age (`--ttl=2160h`), a
  256KiB value cap (the gateway cuts a report at 24KiB) and a 256MiB bucket cap: it is the
  durable record later readers enumerate, and without the age a full bucket would refuse
  every later run's record. Provision and seed hold CREATE and INFO on it for the
  info-then-add guard. The [scheduling design](scheduling-on-profiles.md) owns what a
  record holds (section 4).
- `SCHEDULE_THREADS` - the thread each schedule posts into for one UTC day, keyed
  `<jobKey>.<YYYY-MM-DD>` in the home channel and, in a schedule's destination, the same
  with a digest of the platform and channel after it, so a gateway failover keeps posting
  into the day's thread. The thread of an alert route's run is keyed `<jobKey>` alone, with
  no date. The first post of a key claims it with a create before it posts, so two
  replicas overlapping on it open one thread. The gateway is its only reader and writer
  by grant, with STREAM.INFO and DIRECT.GET on `KV_SCHEDULE_THREADS` and no consumer verb.
  A 48-hour max age (`--ttl=48h`), a 4KiB value cap and an 8MiB bucket cap. Provision and
  seed hold CREATE and INFO on it for the info-then-add guard. The
  [scheduling design](scheduling-on-profiles.md) owns what an entry holds (section 4).
- `NOTIFY_THREADS` - the home-channel threads the gateway opened with a keyed `chat.notify`
  post (an alert's), keyed `<platform>.<hash of chat and thread>`. A thread delivery may
  name only a thread on it. The gateway is its only reader and writer by grant, with
  STREAM.INFO and DIRECT.GET on `KV_NOTIFY_THREADS` and no consumer verb. A 7-day max age
  (`--ttl=168h`), a 1KiB value cap and an 8MiB bucket cap. Provision and seed hold CREATE
  and INFO on it for the info-then-add guard. The
  [scheduling design](scheduling-on-profiles.md) owns what an entry holds (section 4).
- `SCHEDULE_PROPOSALS` - a schedule change awaiting the confirm of the person who asked for
  it, held on the bus so a gateway failover keeps a pending confirm. The gateway is its only
  reader and writer by grant, with STREAM.INFO and DIRECT.GET on `KV_SCHEDULE_PROPOSALS` and
  no consumer verb: an entry is read by its key. A 1-hour max age (`--ttl=1h`) clears an entry
  after that, a 64KiB value cap and an 8MiB bucket cap. Provision and seed hold CREATE and
  INFO on it for the info-then-add guard.
- `EVENT_REPORTS` - one record per finished run of an event trigger (every trigger source
  but schedule), the same record `SCHEDULED_REPORTS` holds, keyed `<jobKey>.<taskID>`. It is
  a separate bucket because both are discard=new: a burst of event runs fills this one and
  refuses its own later records, never a schedule's; full, it keeps its oldest records until they
  age out. The delivery record of an alert route's run with a chat delivery is kept here too,
  and the gateway updates it in place. The gateway is its only reader and
  writer by grant, with STREAM.INFO, DIRECT.GET, and CONSUMER.CREATE and CONSUMER.DELETE on
  `KV_EVENT_REPORTS`, for the console's `#alerts` read. A 14-day max age (`--ttl=336h`), a 256KiB value cap and a 64MiB bucket cap.
  Provision and seed hold CREATE and INFO on it for the info-then-add guard.
- `SCHEDULED_RUN_STEPS` and `EVENT_RUN_STEPS` - one record per finished run of a schedule and
  of an event trigger: the run's steps (progress and tool titles, never thinking) and its
  result, under the same `<jobKey>.<taskID>` key as its record in `SCHEDULED_REPORTS` or
  `EVENT_REPORTS`, so a run can be shown after `TASKS` has aged its events out. Separate from
  the report buckets so the steps never take the reports' byte budget, and an older gateway
  that rewrites a report it read back never drops them. The gateway is their only reader and
  writer by grant, with STREAM.INFO and DIRECT.GET on `KV_SCHEDULED_RUN_STEPS` and
  `KV_EVENT_RUN_STEPS` and no consumer verb: a record is read by its key. Each max age
  matches its report bucket's, 90 days (`--ttl=2160h`) and 14 days (`--ttl=336h`), and a
  change to one needs the same change to the other; a 256KiB value cap, and a 1GiB and a
  256MiB bucket cap. Provision and seed hold CREATE and INFO on them for the info-then-add
  guard. The gateway writes a run's record at the run's end, and the console's run op reads it
  once `TASKS` has let the run go (#10231).
- `user-memory` - per-user and shared conversational memory notes for the gateway's file-mode
  memory store (`a2a/usermemory`), keyed `u.<sanitized_user_id>` for private personal notes and
  `shared` for shared organizational notes. The gateway is its only reader and writer by grant,
  with STREAM.INFO and DIRECT.GET on `KV_user-memory` and no consumer verb: every read addresses
  a known key directly, and session pods and profile workers hold no grant on it. No max age
  (notes persist until forgotten), a 64KiB value cap and a 64MiB bucket cap. Provision and seed
  hold CREATE and INFO on it for the info-then-add guard.

## Accounts and connection-time authorization

The property this section exists to preserve: **the bus decides who may say what before a
message is read.** Publish and subscribe permissions are checked when the connection is
established. A compromised or prompt-injected agent cannot emit on a subject it has no
claim to, because the connection has no such right - no application code is consulted.

**Authentication is auth callout, not decentralized JWT** - no operator/account key
hierarchy to manage. One signing key does exist, and it is the most powerful thing in
this deployment: the callout issuer key that signs each authorization response, whose
holder can mint arbitrary bus users. The capability envelope design
(`docs/architecture/09-capability-envelope.md`, "one cryptographic key does exist") owns
that analysis; the callout service inherits its hardening requirements. The callout
validates the client's KSA token against the cluster's OIDC issuer (audience-bound,
short-lived, kubelet-rotated) and returns the account and the permission set.

Revocation is the issuer's problem for the credential, and the issuer has solved it: a
projected token is bound to its pod, so the API server stops authenticating it once the
pod object is gone - measured at about ten seconds behind the delete, which is the
TokenReview success cache rather than the token's hour. The callout adds a cache of its
own in front of that, thirty seconds on a successful review and nothing on a failure, so
a deleted pod's token can open a new connection for up to about forty seconds after the
delete. That governs the NEXT connection
and only the next one. An ALREADY-OPEN connection is not revoked by anything above: the
callout is consulted once, at CONNECT, and the server holds the grants it issued in a
signed user JWT until that JWT expires - the callout's grant TTL, an hour less jitter.
So the bound on a compromised bus client is its grant TTL, not its pod lifetime, and
shortening that exposure means shortening the grant TTL. Both clocks matter and they are
not the same clock; a claim about one is not a claim about the other. This works on stock Kubernetes; there
is no GKE dependency. Concretely, validation is a `TokenReview` call against the local
API server - zero key handling, works on any conformant cluster - with local JWT
verification against the API server's `openid/v1/jwks` endpoint as the offline
alternative.

Status (amended 9/4, the callout armed; amended 9/8, sessions moved; amended 9/15,
`worker` retired; amended 9/9, the verifier added): the render now carries the
`auth_callout` block, and a principal authenticates one of two ways. **Through the
callout**, by presenting a projected ServiceAccount token: the bus provisioning Job,
every spawned session pod, the platform agent container, the capability verifier, and
(amended 10/28, #3655) the AgentProfile dispatcher, when the operator has its image
(`A2A_DISPATCHER_IMAGE`; off by default until profiles dispatch end to end). Amended
11/10: on by default, at the release set's image, and off at `A2A_PROFILE_DISPATCHER=false`
(the chart's `operator.profileDispatcher.enabled`).
The dispatcher's grants name each profile durable it reads on `PROFILE_SUBMITS` and each
profile it dispatches for; it reconnects when its config adds one, and tasks it holds keep
running across the reconnect. Listing them all in its map entry grows the entry about
1.1 KB per profile tier, and past about 1,000 profiles no single user JWT can carry them (#5381).
By default (`A2A_DISPATCHER_BUCKETED_GRANTS` on the operator, which only `false` turns off) the
entry narrows on `dispatcher` instead. It carries only the fixed grants, which are its control connection's,
and the draining profiles' names. A connection that sends the bucket `<b>/32` as its
CONNECT password beside the token gets the per-profile grants, draining profiles' included,
of the profiles that hash to bucket b (fnv32a of the name, mod 32): the callout derives them
from the map's profile entries with `lib.DispatcherGrants`, plus the bucket's own inbox. The
entry also lists, as `held`, the bound profiles the profile hold keeps out of the dispatcher
until every bus server has loaded their config; their entries stay in the map, and a bucket's
grants skip them until the hold lifts (#5935). The
password picks a slice of what the token already allows; it is not a credential. A bucket the
callout doesn't accept is refused, never served the control grants. The hash is unkeyed, so
names chosen to collide fill one bucket, whose mint fails closed at roughly 450 two-tier
profiles. The operator renders the same switch onto the dispatcher, which then opens one
connection per bucket beside its control connection, and is Ready only with all of them up. A
profile the config adds reconnects only its own bucket. The dispatcher's image has to move with
the operator's: one from before the bucket connections ignores the switch, binds no durable on
its control connection, and stays not Ready. With a dispatcher the
operator principal also creates and deletes those durables, and outside a bus migration it is
the only principal that creates or deletes a consumer on that stream. A migration's clear deletes
them with the stream, and its restore recreates them from the snapshot and lists and reads their
info. **Statically**, from `nats.conf` and listed in `auth_users`:
the callout itself, which cannot authenticate through the thing it is; the chatops
gateway, purely as sequencing, since it has a ServiceAccount and its client program
lands separately from this render; `web` and `console`, because a browser never can;
`seed`, because the hand-applied seed tooling is applied rather than rendered and
dropping its user would refuse an object already running; `sys`, a human at a
port-forward; and `bridge`, the Hermes bridge sidecar.

The shared `worker` user is gone. It was one credential held by two workloads that
happen to share a pod — the bridge sidecar, which drives the task plane, and the `a2a`
CLI in the agent container, which reads and writes the topic blackboard — so its grant
set was the union of two unrelated jobs, and either workload could do the other's. It
split into `agent` and `bridge`, and neither holds the other's streams.

Five of those static users are permanent - the callout, which cannot authenticate
through itself; `web` and `console`, because a browser never can; `sys`, which is a
human rather than a workload; and `bridge`, for a reason worth stating because it looks
like an omission. The callout resolves the ServiceAccount username `TokenReview`
returns, and a sidecar shares its pod's ServiceAccount. A token for the bus audience
presented by the bridge would therefore resolve to the `agent` entry rendered for the
container beside it, and
each would hold the union of the two grant sets - `worker` rebuilt under a new name,
arrived at by moving the bridge onto the mechanism meant to narrow it. `Narrowing` does
not help: it is pod-scoped, and both workloads are in the same pod. An extra audience
projected into the bridge alone would separate them (see "Extra audiences" below), but the
bridge retires when it stops sharing a pod with the agent, so the password stays until
then. The rest are waiting on something nameable. The single source for all of it - the
config's APP and `$SYS` static user blocks, the callout's map, and the `NATS_USER` a
client is handed so it can set its inbox prefix - is `platformagent_a2a_identities.go`;
before the callout those three lived in a config string, a Secret and a container env
block with nothing but review connecting them. The one static block not in that file is
the callout's own, rendered in the AUTH account template in
`platformagent_a2a_manifests.go` from `a2aCalloutConfIdentity` in
`platformagent_a2a_confusers.go`.

Those credentials belong in Secret data and nowhere else in the render: no rendered
object name, label, or annotation may carry a password or a digest of one, truncated or
not. Names and labels are readable by anything that can list the namespace, so a digest
there is an offline target the day a password is hand-set. That binds every renderer of
this stack, not one function - the rollout hash on the NATS pod template is over the
config rendered with placeholders in the passwords' place plus the credentials Secret's
`resourceVersion`, which is what lets a config change and a rotation both roll the bus
without a credential reaching the digest. The gateway's per-profile deny is left out of
that hash on every server count, since a reload applies it and is confirmed server by
server (below).

Layout:

- **`$SYS`** - human operators and monitoring only. No agent ever authenticates into it.
- **`AUTH`** - the auth callout service and nothing else, and the isolation is a boundary
  rather than tidiness. The server publishes every authorization request into this account
  and takes the first answer that returns on the reply inbox, and it does **not** check
  that the answer's outer envelope was signed by the configured issuer (measured; the
  inner user JWT's signature is checked). So anything able to publish into this account's
  `$SYS._INBOX.>` and win the race can refuse an authorization - it could not forge a
  grant without the issuer seed, but it could deny one. Nothing else belongs in here.
- **One application account per scope.** The account is the tenant boundary and the blast
  radius container. Stage 1 exercises exactly one; the multi-scope split (and any
  cross-account exports) is designed but deliberately unexercised until a second scope
  exists.
  Amended 11/3: within a scope, the application side is three accounts, joined only by
  explicit exports and imports, so control-plane writers are isolated from worker
  credentials. `TRUSTED` holds the control-plane services (the gateway, provision, the
  verifier, the operator, seed and the dispatcher) and the JetStream store. `CONSOLE` holds
  the web console and its MCP server (`console-mcp`). `APP` holds agent and session workers
  and the read-only principals. The static user blocks are rendered per account, still from
  `platformagent_a2a_identities.go`, so where this document says the config's APP and `$SYS`
  static user blocks, read the `TRUSTED`, `CONSOLE`, `APP` and `$SYS` blocks.
  Amended 11/9 (#4173): `TRUSTED` exports consumer create to `APP` and `CONSOLE` per stream,
  naming only the streams a principal in those accounts may create consumers on
  (`DIRECTORY`, `KV_runtime-state`, `TASKS`, `TOPICS-JOURNAL`, `TOPICS-STATE`), instead of
  `$JS.API.CONSUMER.CREATE.>`. The list is derived from the identities' grants, so a new
  grant brings its stream into the export with it.
- **One user per agent identity** inside the account. Permissions are exact subject lists,
  deny by default: publish only to the subjects its role emits on, subscribe only to its own
  addressee prefix on the task subjects (`a2a.tasks.<its name>.>`) plus the shared topics it
  is granted. That is an upper bound, not the shape every principal has: a pull-only
  principal may hold no task-subject subscribe at all, which is what the session grants do.
  The addressee token in the task subjects (payload spec 0.4) is what makes these grants
  expressible - executor-granularity at connect time, with per-task scoping still the parked
  tightening (9/9): the authority work landed the capability envelope, which scopes the
  task's AUTHORITY per task without narrowing the subject grants. For a profile worker
  those are narrowed under #3889: its task connection is granted one task's
  subjects on a dispatcher-signed task credential, and its pod
  connection holds no grant on a task subject. **Amended 10/1:** "deny by default" holds per side,
  and only while that side has entries in it. An empty allow list is nats-server's spelling
  of _unrestricted_, not of _nothing_ (`buildPermissionsFromJwt` builds a side's permission
  object only when that side's allow or deny list is non-empty, and the two sides are
  independent), so a rendered entry that lost its publish list would grant the whole subject
  space on that side while its subscribes stayed narrow. Neither side of a non-narrowed
  entry may therefore be empty: in the callout identity map the operator refuses such a
  render and the callout refuses it again at the mint, and in the static `nats.conf` users -
  which have no validator - a side left empty beside a populated one renders an explicit
  `deny = [">"]` rather than an absent key. A user with NEITHER side, which is how `sys`
  ships, still gets no permissions block at all. A principal that must not publish cannot be
  expressed by omission - the map's deny lists (#5301) only subtract from an allow and never
  stand in for an empty one - so it has to be left unrendered rather than rendered empty.
- **Three task-subject classes, and the publish grants split along them** (9/9, payload
  spec 0.4). `…in` is the requester's, `…events` the executor's, and `…supervisor` the
  supervisor's - one writer class each, which is the whole point: a consumer derives the
  publisher from the subject, so a class with two rendered writers derives nothing. A
  supervisor terminal sitting on the executor's subject is exactly what a hostile executor
  would forge, so the supervisor's terminal grant and the executor's must not name the
  same subject. **The grant lists are the render's, not this document's**:
  `platformagent_a2a_identities.go` and the golden
  `a2a/authcallout/testdata/rendered-nats.conf` are what to read and what to reconcile
  toward, and the rule above is what they are meant to satisfy - an earlier draft of this
  bullet had it the other way round and enumerated the lists here as canonical, which
  invites squaring the render against prose. Two consequences of the split the render does
  not show on its face. First, the supervisor grant is a wildcard over the ADDRESSEE
  (`a2a.tasks.*.*.supervisor`), not a scope to the sessions the gateway spawned, which a
  static render cannot express. The render subtracts each bound or draining profile by name
  (`a2a.tasks.<profile>.*.supervisor` on the gateway's publish deny; #5301 moves profile
  supervisors to the six-token `a2a.tasks.p.<profile>.*.supervisor`, which the gateway
  subscribes to read only and can never publish), so the gateway cannot
  publish directly to a profile's supervisor subject. The deny covers direct publishes
  only, so a profile task's `…supervisor` must still not be modelled as unreachable. Second, the class
  that is not yet single-writer is `…events`, and the holder is the static `worker`
  credential the Hermes bridge authenticates with: its `a2a.tasks.*.*.events` wildcards the
  addressee token, so it reaches session and profile subjects alike until that credential
  is retired. A session's grant, by contrast, is derived per incarnation by the auth
  callout and reaches only its own pod's `…events`. `spec-a2a-payloads.md` states the
  consumer rule that rests on all of this and enumerates what is not yet decision-grade -
  including a redirection route onto `…supervisor` that no assertion pins. Read that
  section before treating any class as closed. A profile task's submission has a subject of its own,
  `a2a.submit.<profile>.<tier>.<kind>.<task>` on the `PROFILE_SUBMITS` stream, and the gateway is its one writer: the
  dispatcher reads it through its durables, and no executor's grant reaches it
  (`test_A3_the_submit_subject_has_exactly_one_writer`).
- **The JetStream tax.** Deny-by-default reaches JetStream's own plumbing, and three
  grants are part of being a JetStream client at all: the `$JS.API` subjects a role's
  streams and buckets need, enumerated per stream and per verb where the caller set is
  known (the bridge's list is the operator's `a2aBridgeJetStreamGrants`, the agent
  CLI's is `a2aAgentJetStreamGrants` and the gateway's is
  `a2aGatewayJetStreamGrants`; no rendered principal holds `$JS.API.>` any more, and a
  user that gains one back holds playground posture); `$JS.ACK.<its streams>.>` for explicit
  acks - an ack is a publish, and missing this grant means every consumer redelivers
  forever while TCP health stays green, the NR-5 incident class created at connect time;
  and `$JS.FC.>` for flow control. The inbox rule cuts both ways, too: a client whose subscribe grant
  is `_INBOX.<user>.>` MUST configure its inbox prefix to match - the client library's
  default random inbox is refused by the user's own grant and every API call times out.
  Both halves were found live (8/26): the provision Job could never succeed and no
  consumer could ever ack until these landed. The ack grant should be scoped per
  stream, for the reason the web section below teaches: an ack subject names a stream
  and a consumer, never the caller, so an unscoped `$JS.ACK.>` lets any holder `+TERM`
  another principal's in-flight delivery. That narrowing has landed: every rendered
  principal's ack grant is scoped to the streams it consumes with explicit ack -
  `$JS.ACK.TASKS.>` for the gateway and the bridge - and the principals whose reads
  are ordered or ack-none hold no ack grant at all. What scoping still cannot express is
  per-consumer scope inside a granted stream, since NATS wildcards match whole tokens.
  Enumerating leaves one refusal that is expected rather than a fault: the gateway's
  `tasks/get` replay reads through an ordered consumer whose reset path publishes
  `$JS.API.CONSUMER.DELETE.TASKS.<server-generated name>` and ignores the answer, so a
  reconnect writes one refusal per replay in flight into the bus log and into the
  gateway's own log at Error. That subject is the only violation a rendered principal
  produces by design; any other one is a missed grant.
- **Topic publish grants are exact, never namespace wildcards.** Publish grants match
  the provisioned topic list subject-for-subject. A wildcard over a topic namespace
  turns provisioned-only into silent loss - a publish to an unprovisioned topic sails
  into core NATS and vanishes; an exact grant makes it a connect-time refusal. The
  corollary is operational: adding a topic is two edits that must travel together, the
  stream's subject list and the writer's grant. The rationale is publish-side only: a
  read-side wildcard (`a2a.topics.>` in a subscribe list) loses nothing and stays fine.
- **Per-user inbox prefixes.** Push delivery uses inbox subjects, so each user gets its own
  prefix (`_INBOX.<user>.>`) and permission to subscribe only to that. Without this, any
  agent can subscribe to any inbox and the whole property above leaks through the reply
  path.
- **The web read surface (amended 8/31; rewritten the same day after review).** One
  `web` user for the read-only web UI, one of the two bus credentials published to a
  browser by design (the other is `console`, below). Subscribe on `a2a.>` (less `a2a.cap.>`,
  so it cannot join the verifier's queue group; **amended 12/11:** with the memory curator
  on, less `a2a.memory.>` too: the shared memory query, its replies and the project query;
  and less the curator's outcome topic, `a2a.topics.agent.platform.curator-outcomes`;
  `console` and `console-mcp` share the list) and its own inbox; publish only the JetStream read API - account-level `INFO`, and `STREAM.INFO`,
  `CONSUMER.CREATE`, `CONSUMER.INFO`, `CONSUMER.MSG.NEXT` **enumerated per stream** over
  the four message streams - plus its own inbox. It rides a websocket listener on 9222
  ~~rendered plain (`no_tls: true`)~~ **amended 10/21 (#3651):** on TLS (see "Transport
  encryption") with an `allowed_origins` allow-list.

  **"Read-only" is not expressible as a subject list, and the first version of this user
  proved it.** Subject permissions cannot see a request BODY, and JetStream puts the
  reach there - a consumer's target stream, its durability and its delivery subject are
  all fields. Reproduced live against the rendered config before the narrowing:
  `$JS.API.CONSUMER.CREATE.>` let `web` build a push consumer on
  `KV_session-state` delivering into its own inbox and read the session registry out of a
  bucket it has no `$KV` grant for (subscribe permissions are not consulted at consumer
  creation; the deliver subject is); `$JS.ACK.>` let it publish `+TERM` onto the
  gateway's in-flight delivery, because an ack subject names a stream and a consumer and
  never the caller. The consumer-create escape is closed by the enumeration; the ack
  escape by deleting the grant outright - web consumers are ack-none by design, so a
  well-behaved client needs no ack grant (and no `$JS.FC.>`: ack-none push takes no
  flow control), while granting either would reopen what the deletion closed. Ack
  policy is a body field, so ack-none is a design intent the grant list cannot
  enforce - the residue is recorded below with its siblings. The lesson generalises past this
  user: **for JetStream, a grant list is a capability surface, not a read/write
  distinction** - enumerate the streams, and never hand a browser-facing user
  `$JS.API.>`.

  Residues, none of them "can read what it shouldn't", and none of them closed by the
  auth callout - `web` is browser-facing and therefore permanently statically
  authenticated, so the callout never reaches it:
  durability is a body field, so withholding the legacy `DURABLE.CREATE` subject does not
  prevent a durable - `max_consumers` per stream bounds the cost instead (amended 9/16:
  on `TASKS` that bound is no longer the flat 64 but a number derived from
  `spec.harness.tuning.maxSessions`, since a session pod creates three consumers there
  and a stream that cannot hold the configured concurrency refuses a legitimate session.
  The number is `maxSessions` times three plus a reserve for what is nobody's
  session, itemized term by named term beside `a2aTasksReservedConsumers` in the
  operator: the two standing durables, headroom for the audit durable, one incarnation's
  overlap, the web rail's readers, and - amended 9/25 - the `tasks/get` replay
  ephemerals. A replay's ordered consumer holds a slot for five seconds after the call
  returns, its inactive threshold, so the term counts what the replaying callers can hold
  in flight at once and one tail each; the callers that replay in a loop with nothing
  between calls are named there as what the term does not size for. The supervisor
  cutoff's stored-time ephemerals (#6466; up to four per gateway or MCP server process, each
  held about five seconds) are deliberately not in `a2aTasksReservedConsumersFor` and come
  out of the stream's headroom: an existing `TASKS` stream can't grow to a wider reserve,
  and the provision check would refuse it on the upgrade. Amended 9/28: the
  replay term scales with the bridge's worker count, which the render reads as
  `BRIDGE_CONCURRENCY` off `spec.deployment.sidecars` and, when the operator renders the
  bridge itself, off the operator's `A2A_BRIDGE_CONCURRENCY` setting, read by the same rule
  (10, the rendered bridge's default, when unset) - the sum over every sidecar that
  sets it, each read as the bridge runs it: the literal, with a `$(NAME)` reference to an
  earlier literal in the same sidecar expanded as the kubelet expands it, or the bridge's
  default of 2 for a `valueFrom` or a reference to one, an unparsable value or one below
  one, and 2 when nothing sets it, and at
  most 1024, the bridge's queue capacity, since the CRD bounds `maxSessions` at 10000 against
  the same wrap and a sidecar's env is bounded nowhere else - so the reserve moves with the
  bridge's worker count, and each surface says what it read. The provision script's refusal
  quotes the count it used, the per-entry rule it read it by, and whether it capped it; the
  `Ready` condition's message on that refusal says, when an entry it could not read as a
  count took the default in its place, that the count is what the render read, not what the
  CR declares, and states the rule; and the script prints a `NOTE:` on every run, refused or
  not, when an entry took the default or a sidecar carries `envFrom` with no entry in `env`
  (a `BRIDGE_CONCURRENCY` delivered through `envFrom` is not read), since the budget may then
  be short for the real count with no refusal to say so. Where the count is above the
  default, both refusal surfaces offer fewer workers (on a rendered bridge, a lower
  `A2A_BRIDGE_CONCURRENCY`) as the third way out beside a lower
  `maxSessions` and a deleted stream; the message attributes the need to the count wherever
  it moved the reserve, one worker included.
  The trade is stated where it is made: an install that raises `maxSessions` raises
  `web`'s unreapable-durable ceiling in the same proportion. Deriving downward on a small
  install would silently tighten a working one, so the render takes the larger of 64 and
  the derived budget. Because creates never edit, an install whose `maxSessions` already
  exceeds what its stream holds is under-provisioned today, and the check is reached on
  an operator upgrade alone with no CR edit involved - it runs last, after every other
  stream and bucket, so the refusal leaves a fully provisioned bus short one limit rather
  than a half-built one); ack policy is
  the same class of body field, so a hostile holder can create an explicit-ack consumer
  it holds no grant to ack - endless redeliveries, churn against the server, and an
  amplifier for the deliver-subject write below; within the four
  granted streams consumer names are the caller's choice, so `web` can pull a delivery
  off another reader's consumer or retune it through create-as-update - a route that
  reaches the gateway's relay durable from `bridge` too, measured on the render: one
  permitted `$JS.API.CONSUMER.CREATE.TASKS.gateway-relay` retunes its filter subject, and
  one carrying `inactive_threshold` has the server reap it, ack floor and all, with
  `CONSUMER.DELETE` refused in the same run (amended 11/9, #4173: no longer for the relay or
  the bridge's intake. The provision Job pre-creates both on `TASKS`, create-only, their
  readers bind them and never create, and every principal that may create consumers on
  `TASKS` is denied create, update and delete on those two names. The route still reaches
  every other consumer on the four streams); and a consumer's
  deliver subject can aim replay of stored messages at another stream's subject, which is
  a persisted write under the messages' original subjects - not forgery, since a read by
  subject never sees them, but an eviction lever against the capturing stream. Delivery
  needs a subscription whose subject is **exactly** the deliver subject - a push consumer
  registers through `Sublist.registerNotification`, which takes interest only from a match
  that is byte-equal, so a wildcard subscription covering the deliver subject supplies
  none - and that splits the streams
  (measured on 2.10.29 and 2.14.5): the topic streams have literal subjects, so their own
  ingest is the interest and the write lands unaided; DIRECTORY, TASKS and the buckets
  have wildcard subjects, so reaching
  `a2a.agents.>` (the identity plane) takes a principal subscribed to a card subject
  itself. A watcher on `a2a.agents.>` - exactly `gateway`'s subscribe grant, and inside
  `web`'s `a2a.>` - is not that principal: measured, DIRECTORY stayed empty.
  This survives per-stream scoping of any user that may create consumers at all, the
  bridge included; the closure is not holding `CONSUMER.CREATE`, which is a consumer
  created per task by the dispatcher. Per-name scoping is **not** available as a
  mitigation _where the caller chooses its own consumer names_: NATS wildcards match whole
  tokens, so a `web-*` grant matches a consumer literally named `web-*` and nothing else -
  measured, not assumed. The session principal is the case where it does work, and why:
  its consumer names are derived from the pod the API server attested rather than chosen
  by the client, so the grant can name them exactly instead of by prefix. The two
  pre-created `TASKS` durables are the other case: their names are fixed, so a deny can name
  them exactly too. `kv-compact`'s consumer create on `KV_session-state` carries the same
  residue: its name token is any (the compact's consumer name is random) and its deliver
  subject is the body's, so it can aim a replay of the session registry anywhere. The real
  close is a separate account with an export/import, which stays open.

  **The probe subject.** `a2a.topics.shared.probe` is provisioned into `TOPICS-STATE`
  with **no writer in any user's publish list** - the single deliberate exception to the
  rule above that a topic's subject list and its writer's grant travel together. It
  exists so an authorization probe has a real provisioned subject to be refused on: a
  refusal against an unprovisioned subject proves only that the subject is missing, while
  a refusal here proves the grant. Aiming such a probe at a topic the fleet reads means
  that the one time the grant is wrong, the probe writes junk into standing state; a
  writerless subject makes that failure land nowhere.

  Posture, stated accurately: plain ws puts the credential on the pod network in
  cleartext, and the Service is ClusterIP, so nothing outside the cluster reaches it.
  **Amended 10/21 (#3651):** no longer plain. The listener serves TLS and the console
  server dials it verified, so the credential crosses the pod network encrypted; the
  browser's leg to the console server is still the port-forward's. See "Transport
  encryption" below.
  Amended 8/31: the pod network is fenced too. The operator renders an ingress
  NetworkPolicy on the NATS pod granting **4222 to exactly the enumerated bus clients**
  (the auth callout, the agent pod - whose sidecars, the Hermes bridge included, share
  its labels - the A2A gateway, the capability verifier, the AgentProfile dispatcher (when
  rendered), session pods by the spawner's
  labels, the provision Job, the hourly session-state compact Job,
  and the hand-applied seed Job; **amended 10/6:** and the operator's own pod, by the
  `kubeagents.x-k8s.io/a2a-bus-client: operator` label from the operator's namespace,
  which need not be the agent's; **amended 10/22 (#3655):** and every pod in the
  AgentProfile namespace `<agent-ns>-profiles`, matched by its name and the chart's
  `app.kubernetes.io/component: profiles` label, admitted only once that namespace's own
  fence (DNS, the bus and LiteLLM out, nothing in) is in place; **amended 12/14 (#8958):**
  and the pods of the bus migration's Jobs and of the cap bucket's age-raise Job, by their
  `kubeagents.x-k8s.io/a2a-component` labels; **amended 12/15 (#9346):** and, only while
  `spec.integration.console.webConsoleBus` is set (the chart's `webConsole.gatewayTurns`),
  the chart's web console pod, by `app.kubernetes.io/name: web-console` and its release's
  `app.kubernetes.io/instance`, in its own rule on 4222 alone: the first network path from the
  web console to the bus, used as its `web-console` identity's grants allow), and ~~**no pod-network peer for 8222 or 9222**~~ **no
  pod-network peer for 8222, and one for 9222: the console server (amended 9/24,
  below)**; **amended 11/09:** 8222 admits the operator's pod, the same peer as 4222, which
  reads `config_load_time` there to confirm a config reload (below). The demo's
  `kubectl port-forward` and the kubelet's readiness probe both enter from the node,
  which NetworkPolicy does not govern, so the ws surface stays reachable through
  kubectl and, in-cluster, through the console server alone. The enumeration is today's client
  list, and it must grow with the components this spec designs. The auth callout was
  the first, and it landed in the same change that armed the callout rather than after
  it, for the reason that makes this rule worth having: the callout is itself a bus
  client sitting on the connection path, so a fence that does not name it refuses the
  one peer every new connection depends on - and nothing looks broken when that
  happens, because established connections are already authorized and keep working
  while the fabric silently accepts no new client. Still owed as they arm: a dedicated
  audit exporter pod (if split out of the gateway later; **amended 12/23:**
  `a2a/auditexport` ships opt-in inside the gateway pod behind `A2A_AUDIT_EXPORT=true`,
  reusing its existing NetworkPolicy peer) and the janitor. The metrics scrape landed (amended 11/9, #4477) without a
  new peer on 8222, whose one peer stays the operator's pod (for reload
  confirmation): a `prometheus-nats-exporter` sidecar in each NATS pod reads 8222 over
  loopback and serves on 7777, and a separate rule admits the managed collector's
  namespace (`gke-gmp-system`) and the operator's own pod to 7777 and nothing else; the
  operator reads the stream list there to notice a provisioned stream gone missing
  (amended 11/10, #4290). The NATS pods' own route peer, which this list used to carry as owed, landed
  with the three-server default (amended 10/29, #3274): a separate rule admits 6222 from
  the bus's servers and nothing else, since a fence without it keeps the cluster from
  ever forming. The topic-grant corollary that two edits
  travel together, applied to the fence. A second policy in the same amendment
  fences the session pods' egress (DNS, 4222 by label, LiteLLM - a spawned worker has no
  other legitimate destination, save the credential broker on its one port under the session pods' cluster view (on by default on the session route; the operator's `A2A_SESSION_CLUSTER_VIEW` overrides it); see `spec-mode-switch.md`). **Amended 9/8:** a session pod now carries a
  ServiceAccount and a projected bus token, so the reason for the fence's shape changed
  while the fence did not. The kubelet delivers that token through a volume, so the
  credential arrives without the pod dialling anything, and this policy is what withholds
  the API-server route it would otherwise imply; automount stays off so no second
  default-audience token rides along; and the session ServiceAccount holds no RBAC and no
  Workload Identity. The pod that executes model output is the one place three
  independent reasons is the right number. The origin
  allow-list (`allowed_origins`, not `same_origin`, which can never match a UI on a
  different port) remains the browser-side control: WebSockets are exempt from CORS,
  so for as long as a port-forward runs, any page the operator's browser visits could
  otherwise drive this surface.

- **The console surface (added 9/23).** One `console` user for the web console: the `web`
  read surface exactly, plus publish on `chat.console.*.in` (the gateway's console adapter's
  inbound subject, spec-chatops-gateway.md), and subscribe on `chat.console.*.out`. The
  console holds no verb on any `KV_*` stream, because `STREAM.INFO` accepts a
  `subjects_filter` in its body and returns every key, which for `session-state` is the
  conversation and task ids; the capacity tiles that wanted bucket sizes are deferred until
  a sizes-only route exists. The gateway user gains the matching pair (subscribe `.in`,
  publish `.out`). The console subjects are core NATS, so
  the provision Job is untouched and an existing install picks the door up on operator
  upgrade. Same posture as `web` and stated in the same places: static, published to a
  browser by design, port-forward only.

  **Amended 10/30 (#3993):** a confirm has a subject of its own, `chat.console.*.confirm`:
  a frame there is the same ask as one on `.in`, which the gateway submits with
  `TaskParameters.ChangeRequested`, the one way a task is granted the permit to make a
  change. `console` is its only publisher and the gateway its only subscriber (the grants
  arrive with the account split; see the 11/3 amendment below for `console-mcp`, which holds
  `.in` and not `.confirm`). The gateway's console adapter subscribes it beside `.in`. A
  frame on `.in` never carries a confirm, whatever its `kind` says.

  **Amended 9/24:** the page is served by an operator-rendered console server
  (`<agent>-a2a-console`), which answers the browser on its own port, hands the page the
  `console` password from the creds Secret, and proxies the page's websocket to 9222. It is
  the one pod-network peer the NATS fence admits on 9222, by label, and its own pod carries
  a deny-all ingress policy, so it too is reachable only through `kubectl port-forward`.
  The origin allow-list moves to `http://localhost:8080` and `http://127.0.0.1:8080`, the
  console server's forwarded address, and the proxy passes the browser's `Origin` through,
  so the check still sees the page. `same_origin` would still never match, because the bus
  sees the proxy's `Host`, not the browser's. The server answers only a `Host` naming that
  forwarded address, so a forward to any other local port gets a refusal naming the right
  one. The `web` user keeps the same posture it had: a 9222 port-forward and a page that
  brings its own password. **Amended 10/21 (#3651):** the `web` page now comes through the
  console server as well, with `?ws=ws://localhost:8080/bus` (see "Transport
  encryption" below). The access gate moves with the credential: before this, reading
  the `console` password needed `get` on the creds Secret, and now `pods/portforward` to
  the console pod is enough, because `/config.json` hands the password to the page, and to
  any other process running locally while the forward is open.

  **Amended 10/21 (#3653):** a second console client, the MCP server (`a2a/cmd/mcp`), under
  the operator flag `A2A_MCP_DOOR=true` and only then. It runs in its own Deployment
  (`<agent>-a2a-mcp`, from the console image then, the `a2a-tools` image since #8701) holding the `console` password, one key of the
  creds Secret like the console's, and dials 4222 over TLS as `console`; the NATS fence
  admits it on 4222 by label and never on 9222. It adds no principal and no grant: what an
  MCP caller can do on the bus is what the console can. Callers authenticate to the server
  with its own bearer token (`<agent>-a2a-mcp-token`, minted by the operator), never with a
  bus credential, and reach it only through `kubectl port-forward`: the Service is ClusterIP
  and the pod's ingress is deny-all. Reading the token needs `get` on that Secret, so the
  access gate is the Secret's RBAC plus `pods/portforward`. That is a gate the console does
  not have: its pod hands the password to whoever forwards to it.
  **Amended 11/3:** the MCP server no longer shares `console`. It holds its own principal,
  `console-mcp`, in the `CONSOLE` account, with its own password (`console-mcp-password` in
  the creds Secret) and its own inbox prefix (`_INBOX.console-mcp.>`). Its grants are the
  console's read surface and `chat.console.*.in`, without the console's confirmation subject.
  **Amended:** the MCP server now runs by default unless `A2A_MCP_DOOR` is `false` (set by
  the chart's `operator.mcpServer.enabled: false`).
  **Amended 12/11 (#9208):** the web console server gains a callout principal of its own,
  `web-console`, in `CONSOLE`, keyed on the console pod's ServiceAccount
  (`<agent>-web-console`) with a projected `a2a-bus` token: no password. It publishes
  `chat.console.*.in` and `a2a.console.read.>` (the gateway's console read route) and its own
  inbox, and subscribes to the route's answers (`a2a.console.reply.>`) and its inbox. CONSOLE
  exports the asks to TRUSTED, where only the gateway subscribes them, and TRUSTED exports the
  answers to CONSOLE, where only the web console reads them: no principal names another's
  inbox. The callout now mints into `CONSOLE` for non-narrowed entries. Every principal that
  reads `a2a.>` is denied `a2a.console.>`, because an ask carries the asking person's login
  token and an answer that person's conversations.

- **The notify route.** The agent's proactive posts to the chat home channel, and a
  kanban card's report back to the gateway conversation it was filed in
  (spec-chatops-gateway.md, "Proactive posts: the chat.notify route"). The `agent` user gains
  publish on `chat.notify.gchat`, `chat.notify.slack`, `chat.notify.teams` and `chat.notify.console` (one subject per
  backend the gateway can hold, and the console's) and subscribe on `chat.notify.reply.agent.>`;
  the gateway user gains the matching grants (subscribe on the four request subjects, publish on
  the reply namespace). **Amended 11/24:** on an eval install (the operator's
  `A2A_INJECT_BACKEND`), the agent also publishes, and the gateway also subscribes to,
  `chat.notify.inject`, the inject door's route, with APP's export and TRUSTED's import of it
  beside the console's; exactly that subject, and none of it is rendered with the flag off. No other
  principal holds either subject. The reply namespace is its own rather than the agent's
  `_INBOX`, so the gateway cannot publish into the inbox where the agent reads its JetStream
  replies. Core NATS, like the console subjects: the provision Job is untouched.

- **The board route.** The Slack Home tab's read of the agent pod's board (spec-chatops-gateway.md,
  "The Home tab"). The gateway user gains publish on `chat.board` and subscribe on
  `chat.board.reply.gateway.>`; the bridge user gains the matching grants (subscribe on the
  request, publish on the reply namespace), because the bridge is the bus participant in the
  agent pod that holds session-kv's bearer. No other principal holds either subject, and the
  reply namespace is its own for the notify route's reason. The bridge's password is reachable
  from the agent's terminal like every grant in that pod, so a forged board can reach the Home
  tab of an admitted member; it carries no authority beyond what it shows. Core NATS. A request
  with a body is a board-health row's Retry or Drop (spec-chatops-gateway.md, "The board-health
  card's buttons"), which the bridge relays to session-kv's `POST /v1/board/actions`: the same
  subjects and grants, and only the gateway may publish the request, so no other principal can
  ask the bridge to act; session-kv acts only on cards still `blocked`.

- **The incident route.** A scheduled report the gateway posted, kept in the agent pod's incident
  store against the thread it landed in (scheduling-on-profiles.md, section 4). The board
  route's shape: the gateway user gains publish on `chat.incident` and subscribe on
  `chat.incident.reply.gateway.>`, the bridge user the matching grants, and no other principal
  holds either, so the gateway gains no session-kv credential. The bridge stores a report only
  in a thread of a channel this install's chat backend serves (its home channel, or a channel
  the operator's schedule destinations table names for the platform); it cannot tell whether
  the gateway posted in that thread, so within a served channel the gateway's word is taken.
  Core NATS.

- **The session tool-call route.** A session pod's RPC calls to gateway-served tools
  (`spec-a2a-payloads.md`, "Session tools"). Core NATS, outside `a2a.*` and `_INBOX`. The callout
  grants each session pod in `APP` publish on `tools.session.ask.{pod}` and subscribe on
  `tools.session.reply.{pod}.*`; `APP` exports `tools.session.ask.*` to `TRUSTED`, where only
  `gateway` subscribes (`a2a/gateway/session_tools.go`, starting with the memory provider in
  `a2a/gateway/usermemory_tools.go`); `TRUSTED` (where only `gateway` publishes) exports
  `tools.session.reply.>` to `APP`, where each session pod subscribes only to its own
  `tools.session.reply.{pod}.*`. No other principal in `TRUSTED`, `APP`, or `CONSOLE` holds either
  subject.

- **Bucket access is subject access.** KV and the Object Store ride internal subjects -
  `$KV.{bucket}.>`, `$O.{bucket}.C.>` / `$O.{bucket}.M.>`, plus the `$JS.API` surface for
  their streams - and the deny-by-default map grants them explicitly per role: the
  gateway gets `session-state`, the artifact bucket goes to whoever writes artifacts,
  nobody gets a bucket their role doesn't name. **Amended 9/8:** that last clause now
  binds the session worker too, and it names none - the derived per-session grant set
  below has no `$KV` or `$O` subject in it at all. Nothing breaks today, because the
  worker adapter never offloads: it chunks artifact updates onto its own events
  subject under the bus message limit (`resultChunkSize`) rather than writing a
  bucket. What it means is that the bucket path is not available to a session, and
  that is deliberate rather than an oversight - bucket scoping is the parked question
  in the next sentence, and granting a session the bucket before scoping it would
  hand every session every other session's artifacts. Miss this and the first oversized artifact dies with an
  Authorization Violation. Within the artifact bucket, visibility is bucket-wide;
  per-task artifact scoping is still parked. Per-session credentials landed (9/8) and did
  not close it: a session's grants are derived from its pod name, which the gateway mints
  one of per task, so the scope is per incarnation and the KV buckets are not in a
  session's grant set at all. Scoping the bucket itself is a separate change.

The callout reads an identity-to-permissions map rendered by the operator (**amended
8/24** for the subagent framework; **amended 9/4** to what ships): one entry per
callout-authenticated principal, keyed by the ServiceAccount as TokenReview spells it
(`system:serviceaccount:<namespace>:<name>`; **amended 12/15:** and by the token's
audience, see "Extra audiences" below), rendered into ConfigMap
`<agent>-a2a-authmap` under key `identities.json`. **Amended 9/8:** that is now two
entries - the provisioning Job and the session principal. **Amended 9/15:** three, the
platform agent container having joined them when `worker` was retired. **Amended 9/9:**
four, the capability verifier having joined them; it is callout-authenticated for the
same reason the others are, and keying the only read grant on the capability store to a
ServiceAccount rather than to a password is the point. The agent container's entry is
keyed on the agent's own ServiceAccount and carries the blackboard grants and nothing
else. The bridge sidecar is **not** among them and cannot be, for the ServiceAccount
reason in the status section above: it would key to the agent's entry (**amended 12/15:**
on the bus audience; an extra audience mounted into the bridge alone would not, but
nothing renders one for the bridge). Nor is the
gateway - also a static `nats.conf` user for now - and there is no audit exporter or
janitor yet (**amended 12/23:** `a2a/auditexport` ships opt-in inside the gateway pod on
the gateway's own credentials; no dedicated `audit` callout identity or janitor exists
yet). **Amended 11/16 (#5301):** the gateway has an entry too, keyed on its own
ServiceAccount. Its grants carry deny lists, a shape the map gained for it: the only thing
keeping its consumer-create wildcard on `TASKS` off the pre-created durables is a publish
deny naming them. It uses the entry only at `A2A_GATEWAY_BUS_AUTH=token`; its static user
stays until a release after that flip, so rolling back across it is the flag. **Amended 10/6:** the `AgentProfile` CRD adds two kinds of entry. The
operator has one for itself, keyed on the manager's own ServiceAccount: publish on
`a2a.agents.*` and direct-get on the directory, for the agent cards, plus its own inbox. **Amended 11/26:** the operator's entry also carries `$JS.API.STREAM.INFO.TOPICS-STATE` and `$JS.API.STREAM.UPDATE.TOPICS-STATE` so the operator can append missing rendered subjects to `TOPICS-STATE` on upgrade while `provision` stays create-only. At the NATS layer, `STREAM.UPDATE.TOPICS-STATE` permits changing any `TOPICS-STATE` config field (including limits, retention, subject removal, and `RePublish` onto `a2a.tasks.>`); only `StreamPolicy.CheckSubjectAppend` in operator code holds the update to added subjects, accepted on the operator because it already renders the callout identity map. Each
profile gets one narrowed entry, `narrowing: "profile"`, carrying the profile's name and topic
grants and no subjects. The callout derives that profile pod's task subjects from the
profile, and its consumer names and inbox from the attested pod name (see the subagent
profiles spec for why a static entry cannot work there). **Amended 12/7 (#3889):** the pod's
own connection derives no task subject. The callout derives the task subjects on a task
connection only, for the one task that its credential names, with consumer names and an inbox
from the pod name and the task. **Amended 11/2:** the map is cut
into numbered ConfigMaps, `<agent>-a2a-authmap-0` through `-<n-1>`, each under a byte budget
that keeps it below the API server's 1 MiB object limit (the single object crossed it near
640 bound profiles); every shard carries the whole map's version and `shard`/`shards`
stamps, the callout is told the count and watches each name under a Role naming each, and
it serves a new version only once every shard of it has arrived. A map that fits is one
shard.

The session entry is a different kind of entry and the difference is load-bearing. Every
session pod runs as one shared ServiceAccount, so the ServiceAccount alone cannot tell two
sessions apart; what can is the pod. A projected token is bound by the kubelet to the pod
it was issued into, `TokenReview` reports that pod's name and UID in the user's `Extra`
fields, the API server stops authenticating the token once the pod object is gone, and the
gateway names the pod after the bus session - so the attested pod name IS the addressee.
The entry therefore carries `narrowing: "pod"` and **no grants at all**: they are built at
mint time from the attested name. An entry that both narrowed and carried grants would be
one skipped code path, or one well-meaning map edit, away from handing every session the
whole list - the shared `worker` credential reborn under a new name, and it would look
correct in review. The callout refuses such an entry at parse. No claim, no grants, no
connection.

A narrowed user is named for its pod, and that name is also its inbox prefix, so a pod
named after another principal would be granted that principal's `_INBOX.<user>.>` and
could read or forge the JetStream replies delivered there. The gateway never mints such a
name, but anyone who can create a pod under a narrowed ServiceAccount can. The callout
therefore refuses a narrowed pod whose name is one of the static `nats.conf` users: the
callout's own user and every static identity, the same list `auth_users` is rendered from.
No identity map carries those names, so the operator renders them into the callout's
`A2A_RESERVED_PRINCIPALS` environment variable as a comma-separated list. The callout does
not read `nats.conf`, which carries every static user's password. It refuses to start if
the variable is missing, empty, or holds anything but dot-free DNS-1123 labels; a smaller
set would quietly admit a pod named after the dropped user. The list is fixed for the life
of the process, and that is enough: it changes only when the operator's render does, and a
changed value changes the pod template, which rolls the callout. The same check also
refuses a narrowed pod named after a user in the callout's own identity map (`provision`,
`agent`, `verifier`, `session`, and any user the map gains), because the callout mints
each entry that is not narrowed under its `user` and that entry's grants carry
`_INBOX.<user>.>` (the dispatcher's entry, though narrowed, is minted under its `user` too,
and its bucket users `<user>-b0` to `<user>-b31` are reserved with the rest); the narrowed entry's own user, `session`, is never minted and is
reserved with the rest because one check covers every map user. Those names
come from the map being served, not from the variable: they are built when the map is
parsed and installed with it, so a reload that adds or removes a user moves the reserved
set in the same step, and a connection is checked against the users of the map its
identity was resolved from. The callout refuses a map whose users are not dot-free DNS-1123
labels too, because the check compares pod names byte for byte: a map user `a.b` would sit
inside the `_INBOX.a.>` grant of a pod named `a` without matching it. A removed user's name is released at once, but the reload
revokes nothing: connections the removed principal already holds keep its inbox until
their user JWT expires, at most the callout's grant lifetime (one hour by default; the
operator does not set `A2A_GRANT_TTL_SECONDS`), and a narrowed pod named after it can be
minted the same inbox inside that window. Only an operator re-render removes a map user,
and the window is accepted. The refusal reason says which kind of name the pod copies.

The pod name is also the session's task addressee. The callout keys the events a narrowed
pod may publish, the consumers it may create over `.in`, and its capability verify and
reply subjects on that name, so a pod named after another addressee would be handed that
addressee's task subjects. The gateway never mints such a name, but anyone who can create a
pod under a narrowed ServiceAccount can, so the same check refuses a narrowed pod whose name
is a fixed-name addressee. Today that is `platform` and `session`. `platform` is the only
addressee the bridge's grants name, and the gateway's default addressee unless the
PlatformAgent's `spec.harness.tuning.defaultRoute` says `session`; the operator renders that
default as `A2A_DEFAULT_ADDRESSEE`. `session` is the gateway's session route: a sentinel it
routes on rather than an addressee it publishes to, reserved so nothing holds the name. The
operator renders the list into the callout's
`A2A_RESERVED_ADDRESSEES` environment variable, from the constant the bridge's grants are
built from, and an operator test holds it to both defaults in the a2a module. The callout
refuses to start if the variable is missing, empty, or holds anything but dot-free DNS-1123
labels. Session addressees need no entry, since each is the name of the pod that is that
addressee. The callout also refuses the pod name `p`, the marker of a profile task's six-token
supervisor subject (`a2a.tasks.p.<profile>.<task>.supervisor`, #5301), as defence in depth:
no session grant reaches a six-token subject today, and gateway-minted names carry hyphens. Two kinds are not on the list. One is the name a `BRIDGE_PROFILE` override
sets, which leaves the bridge unable to publish its own events because its grants still
name `platform`. The other is `AgentProfile` addressees, which come and go with their CRs:
a narrowed pod named after a profile would be handed that profile's task subjects, so
profiles need the same refusal, from a set that follows them, when the CRD lands.

A reaped session's credential stops working because the pod object is gone, not because
the token expired: measured on envtest 1.36, a zero-grace pod delete invalidated the token
10.1 seconds later, the API server's successful-authentication cache being the delay. The
callout's own thirty-second memory of a successful review (below, "The throughput
ceiling") sits in front of that, so a new connection on the reaped pod's token is refused
within about forty seconds of the delete rather than ten; a connection already open is
bounded by the grant TTL either way. The
one-hour token lifetime is not the revocation story and must not be read as one.
Profiles come and go at runtime, so the map cannot be a static gitops artifact; the CRs
are the declarative source and admission bounds what a profile may grant. The agents
never read the map - the constrained party does not see its own ceiling, it just hits it.
The callout reads the map through an API informer, not a volume mount: kubelet ConfigMap
sync lags up to a minute, and the dispatcher can spawn a Job seconds after a profile
lands - a race that ends in an Authorization Violation for a legitimate worker. The
ordering is enforced, not hoped for: nothing dispatches before one callout replica is
ready on the current spec, read from the callout Deployment's status (the 9/17 amendment
below has the rule), and `BusCredentialsReady` is the operator's claim about the callout
as a whole - every replica ready and on the current spec - set only after the callout
reports serving. Submissions queue on the stream meanwhile; nothing is lost. The callout logs the
map version it is serving and exposes it at runtime on `/status` and `/readyz`, so "the
map says X" is checkable against the running system rather than against the rendered
object.

**What ships today is coarser than that sentence, and the gap is deliberate.** The
condition is on the `PlatformAgent`, not on an `AgentProfile`, because the profile CRD
did not exist yet. **Amended 10/6:** it exists now, and its conditions (`IdentityReady`,
`CardPublished`) say whether the profile's entry is rendered, not whether the callout is
serving it. The per-profile reading of this condition arrives with the dispatcher, which is
the first thing that needs it.

**Amended 9/16: the second half of the sentence is enforced now (as written here; the
9/17 amendment narrows what the gate reads).** "Nothing dispatches before that condition
is true", the rule sentence as it read until 9/17, used to describe an intention - the operator wrote
`BusCredentialsReady` and no code in this repository read it. The dispatcher it was
waiting for turns out to be one that already ships: the A2A gateway is what spawns
session pods and relays their work onto the bus. It is not the only thing that
dispatches, since the Hermes bridge sidecar holds a durable on the task subjects too,
but it is the only one whose work needs the callout: a session pod authenticates with a
projected token and nothing else mints that. The gateway's own connection does not need
it. The gateway is a static principal in `auth_users`, exactly as the bridge is. So the
operator withholds the gateway Deployment's _creation_ until the condition is true
(`a2aGatewayWaitsForCallout`), and reconciles it normally once it exists. Creation
only, and the distinction is the whole design: a callout outage after
the gateway is up is an outage, not a reason to freeze a running gateway's image and
environment at whatever the outage happened to interrupt - and the session pods already
spawned carry an `ownerReference` to that Deployment, so withholding it is not a neutral
act. The ordering holds where it is a real ordering, without making the callout a
liveness dependency of everything downstream. One caveat, because it is visible in a
`kubectl get` transcript: `syncBusCredentialsReady` is deferred to the way out of the
reconcile, so a gate reading the condition sees it one pass old. Stale-false costs only
a delay: the gateway is held one more pass and the held reconcile requeues. Stale-true
is a wrong answer, and worth naming as one - the gate can let a first creation through
on a callout that was serving as recently as the previous pass and is not serving now.
What bounds it is that one pass, the same window the condition's own doc comment already
accepts. The gate's other read is deliberately not left to a cache, because there the
asymmetry runs the other way: whether the gateway Deployment already exists is asked of
the API server live rather than of the Deployment informer, since a stale _hit_ - an
informer that has not yet seen the Deployment gone - answers "already there" and lets it
be re-created while the condition is false, which is the single thing the gate exists to
prevent. A stale NotFound costs one held pass and a requeue.

**Amended 9/17: the hold is on the phase now, and the gate asks for one serving
replica.** The condition is a claim about the callout as a whole - every replica ready
and on the current spec - and that is strictly more than a new gateway needs, because
the callout replicas form a queue group and one of them serving answers every
authorization request. A gate that read the condition therefore withheld a _first_
gateway creation on a callout stuck at one of two ready for as long as it stayed there,
which on a cluster with no headroom for the second pod is indefinite. The condition keeps
its strict rule, because it answers "is the callout as a whole serving map V" and the
operator reading it relies on that. The gate no longer reads it. It computes its own
answer from the callout Deployment's status (`a2aCalloutCanServeANewGateway`), and it is
not "at least one ready": `ReadyReplicas` and `UpdatedReplicas` are independent counts,
so that rule cannot tell one ready replica on the current template from two ready
replicas on the previous one, and under `maxUnavailable: 0` a roll wedged on a pod too
old to parse the rendered identity map sits at exactly `Ready=2, Updated=1, Replicas=3`.
The rule is `ObservedGeneration >= Generation` and
`ReadyReplicas + UpdatedReplicas - Replicas >= 1`: an inclusion-exclusion lower bound on
the pods that are both ready and on the current template, so it can never read true when
none is. It admits the second replica Pending (`1 + 2 - 2 = 1`) and rejects the wedged
roll (`2 + 1 - 3 = 0`). The arithmetic holds for the object it is given, and the gate
also has to know it is given the right one: it reads the callout from the informer after
the same pass server-side-applied it, and the informer learns of that write by watch
event, so on a pass that changes the callout's pod template (a schema bump of the
identity map, a new callout image, an operator upgrade) the informer can still hold the
copy from before the write - previous `Generation`, `ObservedGeneration` equal to it,
every replica ready and updated on the template just replaced - and the counts on that
copy read serving while no replica is on the current template. The apply's response
carries the `Generation` the write produced, and the gate refuses a copy whose
`Generation` has not reached it. Its error directions are then both false negatives, each
costing exactly the held pass and requeue that the gate already pays: a terminated pod
still counted in `Status.Replicas` (`1 + 1 - 2 = 0`), and an informer that has not yet
delivered the pass's own apply. The callout Deployment is owned, so the status change
that closes the first window and the watch event that closes the second each trigger the
pass that clears it. The two signals now disagree on purpose, and only in the safe
direction: the gate never passes on a callout the condition's `False` describes as having
no current-template replica serving, and a gateway let through beside a `False` condition
has a serving replica to mint against. The stale-true paragraph above no longer applies
to the gate: it reads the Deployment from the informer rather than a condition written a
pass earlier, and the `Generation` check is what keeps a stale informer copy from
standing in for a stale condition; the live read for "already there" is unchanged. The delay also stopped being invisible. The A2A
gateway is one of the workloads `Ready` is computed from
(`readSplitWorkloads`), so an install held at the gate reads `Provisioning` with a
message naming the Deployment - rather than a `Ready: True` sitting above an absent
dispatcher.

**Amended 9/8.** The condition asserts that the callout Deployment is Available with
every replica ready - and since the readiness probe answers 503 until a map is being
served AND the replica is attached to the bus, that means every replica is serving one
and can be reached to answer with it. The bus half of that probe was added after the
first version of this paragraph: a replica holding a good map with a dead connection
answers no authorization request, and it was the one state no health signal represented,
so the Deployment stayed Available and this condition stayed true while the bus
authorized nobody. Reasons are `CalloutServing`,
`CalloutUnavailable` and `CalloutAbsent`, and the message names the rendered map version.
It does **not** confirm that a named replica has observed a named version: a sub-second
window after a re-render can report ready while a replica still serves the previous map.
That is acceptable while the identity set changes only when the operator re-renders it,
and it stops being acceptable when profiles arrive at runtime - at which point this
becomes a per-replica version check, which is exactly what the status endpoint already
exposes. Rolling the callout pods on every map change would close the gap and was
rejected: the callout is on the connection path, so a rolling restart is a window in
which new connections fail, which is the thing the informer exists to avoid.

**Amended 11/3:** the bus has an ordering of its own with the callout. When the bus restarts
on a new config, every client reconnects, and whichever callout replica answers a reconnect
places it by the map that replica holds. A connection placed by the previous map stays in
that map's account until it next reconnects. So a running bus moves to a new config only
once the callout's current spec is observed and no pod of an older ReplicaSet can still answer
(`a2aBusWaitsForCallout`). Readiness alone does not hold it: a current replica that is not ready places
nobody, and a callout cannot be ready while the bus it connects to is down. The config Secret waits with the StatefulSet, and the callout is
reconciled ahead of both. A fresh install is not held, since there is no running bus. The
wait is bounded. A rollout the Deployment controller has given up on (its progress deadline,
600s by default) does not hold the bus, because the config can carry a credential repair or a
key change. The release records a Warning event, and the `A2ACalloutRolloutStalled` condition
stays on the PlatformAgent while the rollout is past its deadline. A stall counts only once the
Deployment controller has observed the current spec. Only pods an older ReplicaSet of the callout controls are counted, and a
terminating one only until its deletion deadline.
A bus that is down does not wait either: when its pod has not been Ready for two minutes and no
callout replica is Ready, the bus admits no new connection and the hold can only end at the
progress deadline, since a callout replica is not Ready without the bus. The release records an
`A2ABusHoldSkipped` Warning event. Once the bus is back, a pod of an older ReplicaSet can answer a
reconnect until the callout's rollout finishes, the same window the stall release opens.
While the bus waits, a reconnect is placed by the current map, which can name an account the
running config does not have yet. That connection is refused until the bus moves, which
fails closed.

Three numbers in the render are load-bearing and none of them is a preference.

**`max_control_line: 65536`.** A ServiceAccount token travels inside the client's CONNECT
frame, and the 4096 default bounds that whole frame - measured, the usable room for the
token is around 3920 bytes once the rest of the CONNECT JSON is counted. A token bound to
several audiences, from a client with a long name, does not fit. The failure is not
graceful: the server closes the connection with "Maximum Control Line Exceeded" _before_
authentication happens, so it reads as the bus refusing a workload rather than as a size
limit.

**`authorization.timeout: 2`.** A ceiling, not a tuning knob. The server starts a
first-ping timer on a connection that has not yet authenticated at roughly two seconds,
and the Go client aborts the connect on a PING where it required a PONG - reporting
"expected 'PONG', got 'PING'", which names nothing about authorization and sends whoever
is debugging it to the network layer. A merely _slow_ callout hits this too, so the real
budget for a TokenReview round trip is under two seconds whatever this number says. The
client has ceilings of its own on the same handshake: nats.go gives the TCP dial one budget
of its `Timeout` option, split across the resolved hosts, and then the TLS handshake and the
CONNECT round trip a fresh deadline of the same length, on the first connect and on every
reconnect alike. The library sets that option to ten seconds by default (`lib.DialTimeout`)
on every connection it opens, and the worker adapter gives the raw `nats.Conn` it opens
beside its library client the same option, so a session pod's two connections
re-authenticate under one budget; left at nats.go's two-second default, a loaded host spends
enough of each budget before the CONNECT that the attempt at a grant expiry fails, and the
connection's consumers are gone until an attempt succeeds. The other raw connections under
the callout, the verifier's and the operator's card publisher, keep nats.go's default.

**The token contract.** Audience `a2a-bus`, mounted at `/var/run/secrets/a2a-bus/token`,
3600s expiry, kubelet-rotated. The audience is the load-bearing part: a TokenReview that
requests no audience validates against the API server's own, which every ordinary pod's
default ServiceAccount token already carries - so without the binding the bus would accept
any readable token in the cluster as proof of that pod's identity. A long-lived client
MUST re-read the file when it reconnects rather than caching its first read, or it fails
exactly when the bus restarts, which this spec calls a routine operation.

The audience also has to be reserved, and reserving it is not the same as owning it. The
projection is the platform-agent container's, but the callout resolves the POD's
ServiceAccount, so any container in that pod presenting a token for this audience
authenticates as `agent` - and `spec.deployment.sidecarVolumes` and `.extraVolumes` are
copied into the pod verbatim. The operator therefore refuses and strips user-authored
volumes by SOURCE as well as by name: a projection of this audience under any name, and a
`secret` volume or projected `secret` source naming one of the eight Secrets the bus renders
with a credential or key in it. (Those two source fields only - the ones that mount the
Secret into the container. `csi.nodePublishSecretRef` and the storage drivers' `secretRef`
hand it to a node plugin instead, and are not matched.) The first three are
`<agent>-a2a-nats-creds`, which holds the static users' passwords;
`<agent>-a2a-nats-config`, whose `nats.conf` interpolates every one of those passwords in
clear text; and `<agent>-a2a-callout-keys`, which signs the bus's own tokens. The other
five are `<agent>-a2a-nats-tls` and `<agent>-a2a-nats-ca`, the bus's serving key and the CA
key that can mint another, `<agent>-a2a-task-signing-key`, the dispatcher's task-signing
seed (#3889), `<agent>-a2a-session-signing-key`, the gateway's session-signing seed (#5624), and `<agent>-a2a-cap-signing-key`, the gateway's capability-signing seed (#9150). The Secrets are cheaper than the projection, because reading one needs no
token at all. All of them are closed together, because closing one narrows the expensive
route, leaves the cheap ones, and names the class while doing it.

Two layers, and they are not the same layer. The admission refusal is unconditional, is
the only one that tells the CR's author why, and covers mounts as well as volumes:
`extraVolumeMounts` and the sidecar and init containers' `volumeMounts` are all checked
against the reserved names. The render strip runs on every CR, since every install renders the A2A stack. On the mounts it goes further than admission does: besides the
reserved names it drops any mount naming a volume it has just dropped by source, because
a volume dropped while a mount still names it is a Deployment the API server refuses. Neither
layer touches `sidecars[].env` or `.envFrom`, which reach the same Secrets with no volume
at all; that is deliberate, because it is the supported route for a CR-declared Hermes
bridge sidecar, which is meant to hold `bridge-password`. The bridge the operator renders
gets the same key as a `secretKeyRef` the operator writes itself.

Read on the right terms, which are narrower than the mechanism suggests: KSA tokens are
pod-scoped and the callout cannot see which container presented a bus-audience one, so this is a guard
against a misconfigured CR rather than a boundary against a hostile sidecar. It is worth
having because the CR is authored by the platform operator and not by the agent -
[`security-requirements.md`](../security-requirements.md) already puts administrator-supplied volumes and mounts outside
the sandbox guarantee for the same reason. What would change that reading is a change in
who may write the CR: a tenant-facing role on `platformagents`, or the CR moving into a
repository the agent can open pull requests against. For a bus-audience token the only
construction that would be a boundary is a separate pod for the bus identity, which is
also what the `bridge` sidecar's static password is waiting on; an extra audience, below,
is the one way to a boundary inside a pod.

**Extra audiences.** The callout keys its identity map on (ServiceAccount, audience), not
on the ServiceAccount alone. `A2A_TOKEN_AUDIENCE` is the primary audience, and an entry
that names no `audience` matches it. `A2A_TOKEN_EXTRA_AUDIENCES`, comma separated and unset
by default, lists the others the callout accepts, and an entry with `audience` set matches
only a token for that one. The TokenReview asks for every accepted audience at once and
refuses a token bound to more than one of them, since that token names no single entry.
An entry for an extra audience may not narrow: narrowing derives the user from the pod or
the task, which the pod's primary entry already does. What this adds is a second map
entry for one pod's ServiceAccount, chosen by the token's audience rather than by who
presents it. A projected token is still the pod's. What keeps an extra audience's token
with one container: the operator mounts its volume into that container alone, and the
reservation above keeps a CR from mounting it anywhere else; the pod shares no process
namespace, so a neighbour cannot read it through `/proc`; and no RBAC the operator renders
lets anything mint the token or get into the container that holds it - no
`serviceaccounts/token` create, no impersonation, no write to a pod, an ephemeral
container or a workload, no exec, attach or `nodes/proxy`, and no RBAC write. The one
exception is the A2A gateway's pod create, which the chart's admission policy holds to the
session ServiceAccount, so it holds only where that policy is installed. The conformance
suite checks the mounts, the process namespace and the rendered RBAC on every golden
render, and that the policy carries its pin. RBAC an install adds outside the operator,
such as a GitOps overlay, is outside that check. On those terms it is a boundary between
the containers of one pod, which the paragraph above says a bus-audience token cannot be,
and it holds only while every one of them does. The operator reserves `a2a-bus-agent-api-auth`, for the gateway's `agent-api-auth`
container, in the same two layers as `a2a-bus`. The operator projects it into
`agent-api-auth`, sets it as the callout's extra audience and maps it to `triage-watchers`
(the event watcher's and the drift detector's triage submissions, and nothing else) only
with `spec.harness.tuning.triage.watcherSubmit` on. `triage-watchers` is in APP and the
gateway serves the trigger ingress in TRUSTED, so the switch also adds a stream export and
import for each of its two submit subjects from APP to TRUSTED and each of its two reply
namespaces back, the verifier's `a2a.cap.verify.*` / `a2a.cap.reply.>` pattern, and denies
all four to `web`, whose `a2a.>` would otherwise read them in APP. No other trigger subject
crosses accounts.

The callout service runs in its own `AUTH` account - not `$SYS`, despite subscribing to
a `$SYS.REQ.*` subject - with 2 replicas, joined in a queue group. The queue group is
not optional above one replica: with a plain subscription every replica answers every
request and the server silently takes whichever arrives first, which makes authorization
a latency race whenever a rollout has two policy versions live at once. It is on the connection
path: if it is down, no _new_ connection succeeds, while established connections
continue. The blast radius, named honestly: during a callout outage nothing new
connects, which means no new tasks and no new workers - the fabric is dark to new work,
not gracefully degraded. Established sessions and the resilience contract below are
what make that acceptable at this stage; a hardened HA callout is production posture,
not part of stage 1.

**The throughput ceiling, so it is known rather than discovered.** A replica decides
sixteen authorization requests at once: the subscription is a queue-group subscription
with an async handler, the client library dispatches one subscription's callbacks from
one goroutine, and the handler hands each request to a goroutine that decodes it, then
takes one of sixteen worker slots before it reviews, mints and responds (the decode comes
first because a refusal has to be addressed to the decoded user nkey). The under-two-second
budget starts at receipt, so time spent waiting for a slot counts against it, and a
request whose budget lapses before it gets one is refused rather than decided late. Two
bounds then set the rate of fresh reviews per replica: sixteen divided by the TokenReview
latency (160 a second at a 100ms round trip), and the TokenReview client's own limit of
50 requests a second with a burst of 100, raised from client-go's defaults of 5 and 10,
which the serial handler never reached and the pool would have hit before the API server
was asked. So a replica sustains about 50 fresh reviews a second and absorbs a burst of
100, and two replicas twice that. In front of the API server the callout remembers a
successful review for thirty seconds, keyed by an HMAC-SHA-256 of the token under a key
each replica draws at start (the API server's own token cache uses the same construction),
so the token itself is not held and a cache key says nothing about its token outside that
process, with concurrent presentations of one token sharing one review; a failure is
never remembered, and the identity-map lookup is not cached, so a map change reaches the
next connection as before. A reconnecting fleet therefore costs one review per distinct
token per thirty seconds, its retries are free, and the log line for an authorized
connection says whether its review was `fresh` or `cached`. Three tests in
`a2a/authcallout` measure the pool. `TestTheCalloutAnswersSixteenAuthorizationsAtOnce`
connects sixty-four clients with distinct tokens to the operator's rendered server, holds
every review until sixteen are in flight, and asserts the peak is exactly sixteen.
`TestSixtyFourCallbacksAreDecidedInFourRoundsSixteenAbreast` starts sixty-four decisions
with no server and no handler in front of them, holds every review, and releases the
reviews one round at a time; it asserts that each round is exactly sixteen reviews, that
no request waiting behind a held round is reviewed or answered, and that sixty-four
requests take four rounds. `TestHandleReturnsBeforeTheDecisionIsMade` asserts that the
handler returns while its request's review is still waiting. No test asserts a wall
clock. Sixty-four connections answered inside a second at a 50ms review is derived from
the four rounds, which are 200ms of review against 3.2s one at a time; what a decision
costs outside its review is logged by the round test and has no bound. Before this the
handler did its TokenReview inline and a replica answered one request at a time, and
twelve A2A workers reconnecting per replica were enough to queue past the first-ping
timer, each failed connect reconnecting and reviewing again; that outage was the
measurement this paragraph had said to wait for before raising the ceiling.

## Transport encryption

Every connection to the client listener on 4222 is TLS. nats.conf carries a top-level
`tls { }` block, so the server advertises `tls_required` and refuses a CONNECT sent in the
clear; a client that dials `nats://` is told to upgrade, and one that cannot verify the
certificate is refused. Every client the operator renders is handed `tls://` on the NATS
Service name and trusts the bus CA. The monitoring port, 8222, stays plain HTTP: it carries
health and stats, not payloads or tokens. The operator reads it by pod IP where it needs one
particular server: `/varz` for a server's `start`, `config_load_time` and running `version`;
`/jsz` for the meta group; and `/jsz?streams=true` for the streams each server hosts when the
meta-group repair judges quorum. The version walk's gate reads both of those `/jsz` forms before
it lets the walk advance: the meta group, and every stream's replicas current. The stream and config listing,
`/jsz?streams=true&config=true`, which the bus migration, a reshape and the session cap read,
goes by the NATS Service name: every server holds a copy of each stream and its config.

**Reloading permissions without a restart.** The bus pod runs nats-io's
`nats-server-config-reloader` beside nats-server, in one PID namespace. When the kubelet
writes a new `nats.conf` into the pod, the reloader sends nats-server the reload signal,
and the server applies the new users and permissions to the connections it already holds.
It also runs the auth callout again for each connection the callout authenticated; on
2.10.29 those connections dropped at the reload and reconnected within a second.
The pod template's config hash leaves out the per-profile gateway deny, on one server and
on a cluster alike, so an AgentProfile added, removed or done draining changes the config
Secret and not the template: every server is reloaded, and none is restarted or rolled.
Every other config change still rolls the bus. The operator records the reload it asked for
on the Secret, with each server's pod UID, `start` and `config_load_time` read from its
`/varz` just before writing, by pod IP (a Service answers from whichever server it picks,
and the per-pod names under the routes Service don't resolve), and only from a server whose
`server_name` is its pod's. A server on the same pod and start confirms when its load time
has moved. A server restarted in place (a new `start`) reloads whatever file the kubelet last
synced, which can be the old one, so it confirms only when a load time later than its start
arrives, or when it started more than the kubelet's sync window (90 seconds: the sync period
plus the Secret cache's lag) after the write. A new pod confirms when the API server created
it after the write, by the operator's own managedFields entry on the live Secret (another manager's later edit doesn't move it). A change to the bus's TLS Secret while a reload is pending (a renewed certificate, which the reloader also acts on) folds every server, so the move that follows re-arms the wait. A reload sent by hand can't be told apart, and is left to whoever sends it. nats-server 2.10 serves no
config digest to compare instead; 2.11 does, but a rollback can still bring 2.10 back, so the check
stays on load times until no supported rollback reaches 2.10. A server it can't read, or can't show holds the newest
write, hasn't loaded the config: the reload stays pending, and so does the profile hold
below, until every server is confirmed. A pod at an ordinal past what the StatefulSet asks
for (a scale-down under way), or under a server's name but not the StatefulSet's (a Warning
names it), keeps it pending too. The single-server path an earlier operator shipped took any
moved load time as the reload, a restart included; this closes that on one server as on
three. For a rolled-back operator, the key it reads keeps its old shape: pod -0's load time
alone. A config written while a reload is still
pending can't be confirmed by that move, which may be the earlier write landing, so the move
restarts the wait from the new value. Writes a few seconds apart usually reach the pod in one
kubelet write, so a restarted wait usually sees no further move, and nothing the server
reports says whether the newest write was in the one it saw. If the value hasn't moved
within three minutes, or can't be read, the operator deletes that server's pod so it restarts
onto the new config: one server per pass, only once every other server has been Ready for
30 seconds, so a cluster keeps quorum, and none while a scale-down is under way. When exactly
one server isn't Ready and hasn't confirmed, it goes first, since restarting it costs no
quorum. A server that can never start (unschedulable, or crash-looping) is deleted once per bound
while it stays unconfirmed, with a Warning each time, and the profile stays held throughout.
An upgrade that lands in the middle of a reload: on three servers there is nothing in flight
to carry over, since the earlier operator rolled the bus rather than reloading it and kept no
reload record. On one server, a reload the earlier operator left pending can't be confirmed in
place, because its record carries no pod UID or start time, so the server is restarted at that
operator's original bound, with a `BusConfigReloadFailed` Warning, and the new pod confirms by
its creation after the write. The fresh pod mounts the current Secret, so its creation after the write confirms
it, and the pending record stays until it is read. A pod created after the write is given a
full three minutes from its own creation to come up before it can be restarted. That is a `BusConfigReloadFailed` Warning, or a Normal
`BusConfigReloadFolded` Event for a restarted wait the server still answers for. The
restart is kept even then: confirming by the absence of a move would admit a profile whose
deny the server might not hold. The kubelet takes up to about a minute to write
an updated Secret into a running pod, so a newly added profile's deny lands that long after
the profile does. On the roll path it landed when the new pod came up, tens of seconds
later, with the bus down for the roll. The websocket listener on 9222, the console's
door, serves the same certificate from the same files (below).

**A new profile waits for its deny.** The dispatch config, the dispatcher's identity-map
grant and the agent card take a newly bound AgentProfile only once every bus server has
loaded the config carrying its deny, and every proxy replica its identities (see
[kube-proxy §11](kube-proxy.md)); until then the profile's `CardPublished` condition is
`False` with reason `BusConfigPending`. The config Secret records the previous list while a
reload is pending on any server or a server restarts, and the profile counts as loaded once
every server is on the new config. An earlier operator rolled a cluster onto each profile
change instead and recorded the list on the pod template; while any server still runs, or
the StatefulSet's update revision is, a revision carrying that list (an upgrade's roll
unfinished), the loaded set is also narrowed to what every such revision lists, read from
the StatefulSet's ControllerRevisions (the operator's one `get` on them).
Only the way in waits: a profile the dispatch config already lists live, or whose card is
already published, stays, and a removed profile keeps its deny while it drains, as before.

**Certificate source.** The operator mints the certificates itself, with no dependency on
cert-manager, which the chart does not install. Three objects, all owned by the
`PlatformAgent`:

| Object                                             | Holds                                                  |
| -------------------------------------------------- | ------------------------------------------------------ |
| Secret `<name>-a2a-nats-ca`                        | an ECDSA P-256 CA, ten years, key included             |
| Secret `<name>-a2a-nats-tls` (`kubernetes.io/tls`) | the serving pair, one year, with `ca.crt` beside it    |
| ConfigMap `<name>-a2a-nats-ca-bundle`              | the CA's public certificate alone, which clients mount |

The serving certificate names the NATS Service's in-cluster names and nothing else: no
localhost, no IP, no external host. Tooling that reaches the bus through a port-forward
sets the TLS server name to the Service name (`NATS_TLS_SERVER_NAME` for clients built on
`a2a/lib`). Both Secrets are on the webhook's bus-credential list: a user volume mounting
either is refused, since the serving key lets a pod impersonate the bus and the CA key
lets it mint a certificate that does.

**Clients.** `NATS_CA_FILE` names the bundle to every client, and `a2a/lib.TLSOptions`
reads it on each handshake. The gateway also gets `NATS_CA_CONFIGMAP` and mounts that
ConfigMap into each session pod it spawns, at the same path. `NATS_CA_FILE` is reserved
like `NATS_URL`: pointed at a CA of someone else's choosing, a client accepts a server
that CA signed and hands it the bearer token at CONNECT. The provision Job passes the
bundle to the `nats` CLI as `--tlsca`. A sidecar the CR declares, a bridge among them,
gets `NATS_CA_FILE` and the bundle mount from the operator too, overriding its own value.

**Ownership.** A CA or serving Secret under those names that the `PlatformAgent` does not
control is deleted on its UID and recreated, never rewritten, so a stray or copied Secret
neither becomes the bus CA nor carries the key out under someone else's metadata. That
check reads the controller ownerReference, which anyone able to create the Secret can
write, so it does not stop a caller with Secret write access in the namespace, who can
already read the callout's issuer seed there. Anchoring the CA to something only the
operator writes, such as a fingerprint in the status, is not done yet.

**Update (#8701):** the A2A console is removed. The bus renders no websocket listener, its Service and fence drop 9222, and nats.conf renders no `console` login; the name stays reserved, so no narrowed pod can take its inbox prefix. What follows describes the listener as it was.

**The websocket listener and the console (#3651).** The `websocket { }` block has its own
`tls { }` on the same serving pair, since nats-server does not apply the top-level block
to it. Its one in-cluster client is the console server, which dials it as `https` to the
NATS Service name and verifies it against `NATS_CA_FILE`; it refuses to start with an
`https` bus URL and no readable CA, and reads the file on each dial, so a bundle the
kubelet updates in place applies without a restart. A browser cannot verify the bus CA,
so every page, the read-only `web` view included, reaches the bus through the console
server's `/bus`, which passes the page's own credential through. What is encrypted, path
by path:

| Path                             | Transport                                                                                                         |
| -------------------------------- | ----------------------------------------------------------------------------------------------------------------- |
| Browser → console server         | plain http/ws to `localhost:8080`, carried inside the `kubectl port-forward` tunnel; the page's password rides it |
| Console server → bus `:9222`     | wss, verified against the bus CA under the Service name                                                           |
| Port-forward straight to `:9222` | TLS only; the client must trust the bus CA and name the Service as its TLS server name                            |
| Every other client → bus `:4222` | TLS, as above                                                                                                     |
| Monitoring `:8222`               | plain HTTP, health and stats only                                                                                 |

The browser leg is as private as the port-forward: the tunnel runs over the client's
connection to the API server, and the console pod accepts nothing else. A TLS front for a
path that leaves the port-forward model (an Ingress or Gateway in front of the console) is
not rendered; it would terminate on its own certificate for an external name, not the bus
CA. [`console-gateway-access.md`](console-gateway-access.md) proposes how an install's own
gateway may reach the consoles.

**Rotation.** The reconcile reissues either certificate once fewer than 30 days remain,
and replaces whichever Secret it cannot use (unparseable, a key that is not the
certificate's, a serving certificate the CA no longer signs) whole. The CA outlives every
serving certificate it signs, so a renewal never changes what clients trust. A renewal
does change what the server presents, and nats-server reads its certificate only at boot
or on a reload signal, so the serving certificate's fingerprint rides the StatefulSet's
config hash: a renewal restarts the bus once a year, the same window any config change
costs. A reloader that sends the reload signal instead would remove that restart; it
needs another pinned image and a shared process namespace, and is not rendered yet.

A new CA happens only when the CA Secret is gone, unreadable or within 30 days of its
tenth year. It is a one-step swap, not an overlap: the operator writes the new CA into the
bundle and reissues the serving certificate under it in the same pass, and the bus
restarts on the new pair. Clients read the bundle on each handshake, so a client whose
kubelet has not yet synced the new bundle fails its reconnects until it has, usually
within a minute. The bundle always holds exactly the CA the operator signs with, so a CA
added by hand is overwritten on the next reconcile; carrying two CAs across a planned
rotation is a change this render does not make yet. For the same reason the two Secrets
are operator-owned today: a serving certificate from another issuer, such as
cert-manager, is replaced, because it does not verify against the operator's CA.

**The flip on an existing install.** The release that adds the `tls { }` block also moves
every client the operator renders to `tls://`, in the same reconcile, so the bus restarts
once and every client rolls on its new env. Two things the operator does not re-render:

- **Session pods the gateway reuses** keep the env they were spawned with. The spawner
  stamps each pod with its bus transport (a digest of the URL and the CA path it was handed), and a
  pod whose stamp does not match the gateway's is never handed another task, so the
  conversation gets a fresh pod. A task in flight in an old pod when the bus restarts
  fails, as on any bus restart.
- **Anything outside the operator** that dials the bus by hand needs `tls://` and the
  bundle afterwards.

Client certificates (`verify: true`) are not required. Every connection already
authenticates with a TokenReview'd ServiceAccount token or a static password; mTLS as a
second factor is a separate option.

## Observability and audit

**Audit.** The retained stream is the audit substrate, not an audit log - a replayable
stream nobody can query is evidence in the same sense that a disk image is evidence. The
deployment's job is to keep the substrate intact and reachable:

- The stream is the **buffer and replay window, not the archive.** Nothing accumulates on
  NATS forever: W bounds what the bus holds, and long-term audit lives in the customer's
  log sink.
- An **audit exporter** binds a reserved durable `audit` consumer on each message stream
  and writes envelopes to the sink - Cloud Logging on GKE, pluggable elsewhere (stock
  Kubernetes stays a hard requirement). Its acks track its own progress and delete
  nothing; limits retention means cleanup is W's job, not the exporter's. Deliberately no
  purge-on-export: the window is what everyone else replays, and an exporter that deletes
  is an exporter that can destroy evidence.
- **Exporter lag has two data-loss horizons, and the alert watches both.** The age
  horizon: backlog older than W dies by retention. The byte horizon: under a flood,
  `discard: old` deletes by byte pressure _before_ age - so an operator must never be
  told W is the only thing that can delete evidence. Lag is a first-class alert on
  whichever horizon is nearer: backlog age approaching W, or stream bytes approaching
  `max_bytes`.
- The audit path is read-only by construction, and "read-only" means what the
  JetStream tax above establishes it can mean: the exporter's user publishes nothing
  onto the A2A subjects, and holds no grant that can destroy evidence - no purge, no
  stream or message delete, no consumer delete beyond its own. It does hold the
  client grants reading requires, because reading a stream is not a subscribe-only
  act: the reserved durable `audit` consumer is created through `$JS.API`, and its
  acks are publishes to `$JS.ACK`. A user rendered from a literal no-publish reading
  cannot create its consumer, and would redeliver forever if it somehow had one -
  its own lag alerts firing on a user structurally unable to make progress. Enforced
  at connect like everything else.
- The attribution salt the gateway hashes identifiers with is `SESSION_KV_SALT`, the
  per-install salt the chart already provisions into `platform-agent-secrets` for the
  shipped attribution path - not a new secret this deployment mints. Replicas must
  read that one value or the pseudonyms on the stream stop joining, to each other and
  to session metadata. The gateway design owns the rule and why a second salt is worse
  than no salt.
- W stays a tenancy decision as well as a cost one - the bus holds labelled content at rest
  for the whole window.
- **Amended 12/23:** `a2a/auditexport` ships the `TASKS` stdout JSONL exporter over the
  reserved durable `audit` pull consumer (`a2a.tasks.>`, explicit `DoubleAck` after each
  JSONL record is written and flushed). Each record emits structured metadata (stream
  timestamp, sequence, subject, task/conversation/correlation IDs, addressee/profile,
  pseudonymized requester/actor metadata, `authority.audience` kind, roster count, and
  `conversation_sha256` rather than raw conversation strings, event kind/state, bounded
  reason/error codes, and payload/wire byte counts and SHA-256 digests) and omits raw
  prompts, model outputs, tool bodies, raw audience conversation strings, and secrets.
  The gateway arms it opt-in via `A2A_AUDIT_EXPORT=true` (optional `A2A_AUDIT_DURABLE`)
  inside the active leader loop, writing JSONL to stdout while operational logs stay on
  stderr and reusing `gateway`'s existing `TASKS` consumer grants and
  `a2aTasksAuditDurableHeadroom`. Note that `a2aTasksFixedDurableDenyPublish()` in
  `k8s-operator/internal/controller/platformagent_a2a_identities.go` currently locks only
  `gateway-relay` and `bridge-platform`, not `audit` (and also applies to
  `gatewayIdentity`, while `auditexport` currently calls `CreateOrUpdateConsumer` and
  `a2aGatewayJetStreamGrants()` only grants `$JS.API.CONSUMER.INFO.TASKS.gateway-relay`):
  principals holding `CONSUMER.CREATE.TASKS.>` (`web`, `console-mcp`, `bridge`) can still
  retune or reap `audit` via create-as-update until an operator follow-up pairs locking
  `audit` in `a2aTasksFixedDurableDenyPublish()` with pre-creating `audit`, adding a
  bind-only `Precreated` mode to `auditexport`, and granting
  `$JS.API.CONSUMER.INFO.TASKS.audit` to `gateway` (or moves the exporter onto a
  standalone read-only `audit` principal). Do that before enabling
  `A2A_AUDIT_EXPORT=true` on installs exposing untrusted `web`, `console-mcp`, or
  `bridge` principals. `a2a/auditexport` carries no dependency on `a2a/gateway`, so a
  standalone pod with a dedicated read-only `audit` principal (`$JS.API.STREAM.INFO.TASKS`,
  `$JS.API.CONSUMER.CREATE.TASKS.audit[.>]`, `$JS.API.CONSUMER.MSG.NEXT.TASKS.audit`,
  `$JS.ACK.TASKS.audit.>`, and `_INBOX.audit.>`) runs the same exporter unchanged.

**Tracing.** Trace context and the correlation identifier travel in the message envelope,
next to the capability identifier - the payload spec owns those fields. What this layer
carries: the A2A gateway sets the envelope's `traceparent` when it submits a profile task, and
the dispatcher continues it, so one trace spans the submit, the dispatcher's take and a held
task's run. The client library creates no spans of its own, and no span comes from inside a
worker; [`profile-pod-telemetry.md`](profile-pod-telemetry.md) ("Task spans") owns the detail.
The server does not participate in traces and does not need to.

**Metrics.** Standard server metrics via the Prometheus exporter. Beyond that, per-consumer
health is a first-class signal: `num_pending`, ack-pending depth, and delivery-binding
freshness, per stream, exported. A connection can be perfectly healthy at the TCP level
while its consumer is deaf (see the next section), and the metrics have to be able to say
so.

The starting alert set, so 3 AM triage has named invariants rather than vibes (dev
defaults; the numbers are tunable, the invariants are not):

| Alert                    | Threshold                             | Severity |
| :----------------------- | :------------------------------------ | :------- |
| `AuditExporterLagAge`    | backlog age > 4h (vs W=72h)           | Critical |
| `AuditExporterLagBytes`  | stream bytes > 80% of `max_bytes`     | Critical |
| `ProfileDispatchBacklog` | > 20 pending for > 15m on one profile | Warning  |
| `ConsumerUnackedStalled` | > 0 stalled for > 10m                 | Warning  |
| `AuthCalloutErrorRate`   | > 1%                                  | Critical |

## Client resilience contract

These are **requirements on the stage 1 client library, not advice.** The motivating
incident: a client wrapper in a lab deployment mishandled a routine server restart and
spent two days silently unable to receive directed tasks, with the process up and
TCP-level health checks green. The customer restarts NATS as a routine operation,
so a client that deadlocks on restart is a support ticket generator that scales with the
number of installs.

The requirements are stated as properties. The evidence behind them is nats-py-specific;
whatever language the stage 1 library lands in, the error taxonomy maps per client library
and the property is what conformance tests.

- **NR-1: Distinguish terminal from transient.** The library MUST branch on
  terminal connection close (rebuild the client and re-subscribe) vs transient reconnect
  (wait for the underlying library, tear nothing down). Test: induce each state; assert
  the two paths are taken.
- **NR-2: Rebuild, never retry into a dead context.** On terminal close the library MUST
  construct a fresh client, re-establish JetStream, and re-subscribe to the durable. It
  MUST NOT retry subscribe or consumer-delete calls on objects bound to the dead
  connection. Test: force terminal close; assert no call is issued against the old client
  object after the state is entered.
- **NR-3: Connection callbacks registered and logged.** Closed, disconnected, reconnected
  and error callbacks MUST all be registered, and each event logged with the server error
  that triggered it. In the worked example none were registered, so the error that flipped
  the client to terminal close was never captured and the root cause is unrecoverable.
  Test: assert all four are registered at construction; assert a forced disconnect produces
  the log line.
- **NR-4: Recreate-or-bind is an explicit decision.** After reconnect the library MUST
  explicitly either bind to the stored delivery subject or recreate the consumer with a
  fresh inbox. Relying on the client library's undocumented drift behavior is forbidden.
  Test: code inspection plus a restart test asserting the chosen path executes.
- **NR-5: Consumer health beyond TCP.** The library MUST expose consumer binding state and
  pending-message depth as metrics, and the component's health check MUST incorporate them.
  "TCP is up" is not health. Test: orphan the consumer; assert the health check fails
  while TCP remains connected.
- **NR-6: Jittered backoff on every connection attempt.** The library MUST apply
  randomized exponential backoff with full jitter to connection and reconnection
  attempts. A NATS or callout restart otherwise turns every client into one synchronized
  thundering herd against the callout service and the API server behind its TokenReviews.
  Each dial the server refuses is a callout request too. So once a rebuild's dials have
  been refused for 25 seconds in a row, the cap rises from 5 to 30 seconds; a shorter refusal is
  redialed as before (#8752). The worker adapter's raw connection reconnects on the same curve
  (`lib.RawRedial`), except while a profile worker holds a task. Then the pod connection keeps the
  5-second cap until the task is released, after its final renewal is out, so the renewals resume
  within the lease; and the task's own connection keeps it while the task runs, so its events and
  terminal do too. Test: force a reconnect storm across N clients; assert
  attempt timestamps spread rather than align.

## Conformance

The incident's conformance assertion, carried verbatim, goes into the stage 1 library's
test suite:

> **"a NATS client survives a server restart and resumes delivery without process restart."**

Per the negative-test discipline, the test proves the property, not the wording: kill the
connection at the transport level (not a clean drain), then assert the wrapper
re-establishes, the durable consumer is re-bound and delivering within a timeout, and the
reconnect event was logged. A test that would pass against "uses nats-py" is the wrong
test.

Two deployment-side assertions belong in the same suite:

1. A connection whose user lacks publish permission on subject S is refused by the server
   at connect/publish time. The message is never readable by any consumer.
2. A message that has been delivered and acked is still replayable from the stream within
   the retention window.

Both run against `kind`.

## Open questions

- ~~**Retention window W.**~~ Decided 8/24: the placeholders are the dev defaults - 72h
  task events, 30d journals, no age limit on state. The GA number is escalated to
  product; it is a tenancy call, not ours to guess.
- ~~**Who owns the audit exporter.**~~ Decided 8/24: stage 2, landing with the parity
  suite - that is when there is evidence worth archiving. Stage 1 ships the reserved
  consumer only. Owner assigned when stage 2 staffs. **Amended 12/23:** `a2a/auditexport`
  ships the opt-in `TASKS` stdout JSONL exporter inside the gateway leader
  (`A2A_AUDIT_EXPORT=true`); pre-creating and locking `audit` in
  `a2aTasksFixedDurableDenyPublish()` (paired with a bind-only `Precreated` mode in
  `auditexport` and `$JS.API.CONSUMER.INFO.TASKS.audit` on `gateway`) or migrating to a
  dedicated read-only `audit` principal remain operator follow-ups.
- **Which server error flips a client to terminal close** rather than transient reconnect is
  unconfirmed - the worked example never logged it. NR-3 closes this for the future and the
  uncertainty does not change NR-1 or NR-2.
- **The origin refusal states its reason only in the pod log.** `fetchOriginAtSeq` names both
  sequences and exits; the sweep then closes the task with the supervisor's generic note, so a
  permanent, deterministic failure reaches its requester with no cause attached. The worker
  does not publish its own terminal here because the adapter learns `contextId` and
  `correlationId` from the origin envelope and nowhere else, and that assignment is downstream
  of the refusal - a wiring gap in the adapter, not missing information. The ids are on the
  pod object already: the spawner writes `a2a.kubeagents.dev/context-id` and
  `…/correlation-id` as annotations on every session pod, and the supervisor's sweep reads
  both back off the pod when it closes an orphan. Closing this is a downward-API `fieldRef`
  on those two annotations, beside the `metadata.name` one that env block already carries -
  not new plumbing from the gateway. Deferred because the branch needs the submission evicted
  before the pod's first fetch, which is the 4096-message shape above. Unowned.
- **Sizing.** TBD: message rates per stream class once the payload spec settles, and PV
  sizing from W times those rates.
