output "topic_name" {
  description = "Short name of the drift-audit Pub/Sub topic"
  value       = google_pubsub_topic.drift_audit.name
}

output "subscription_name" {
  description = "Short name of the drift-audit Pub/Sub subscription"
  value       = google_pubsub_subscription.drift_audit.name
}

output "subscription_id" {
  description = "Fully-qualified subscription path (projects/<project>/subscriptions/<name>). The drift detector's --subscription flag takes this or the bare subscription_name."
  value       = google_pubsub_subscription.drift_audit.id
}

output "sink_writer_identity" {
  description = "Service account the Log Router sink publishes as. Exported for debugging: an empty topic almost always means this identity lost its roles/pubsub.publisher grant."
  value       = google_logging_project_sink.drift_audit.writer_identity
}

output "sink_writer_member" {
  description = "The principal granted roles/pubsub.publisher on the topic for the host sink, as planned: the derived Logging service agent, or sink_writer_identity_override. Unlike sink_writer_identity it is known at plan time whenever the project number is, so a caller can check that a plan keeps the grant rather than replacing it."
  value       = google_pubsub_topic_iam_member.sink_writer.member
}

output "source_sink_writer_members" {
  description = "sink_writer_member for each source project's grant, by project ID."
  value       = { for project, grant in google_pubsub_topic_iam_member.source_sink_writer : project => grant.member }
}

output "sink_filter" {
  description = "The Cloud Logging filter the sink exports on. Exported so a caller can diff it against what the detector expects to receive."
  value       = google_logging_project_sink.drift_audit.filter
}

output "source_projects" {
  description = "The projects beyond project_id whose audit logs this topic also receives, one sink each: source_projects as given, less project_id."
  value       = sort(tolist(local.source_projects))
}

output "source_sink_name" {
  description = "The name every source sink carries in its project: sink_name with project_id appended, so two installs listing one project, or an install listing another install's management project, do not collide on it."
  value       = local.source_sink_name
}

output "source_sink_writer_identities" {
  description = "Service account each source project's sink publishes as, by project ID. Exported for debugging, as sink_writer_identity is: a source project whose records never arrive almost always means this identity lost its roles/pubsub.publisher grant on the topic."
  value       = { for project, sink in google_logging_project_sink.source_drift_audit : project => sink.writer_identity }
}

output "teardown_gate" {
  description = <<-EOT
    An opaque value a caller passes to whatever creates the clusters this
    ingress exports, so that Terraform destroys those clusters first. The
    value is never read; only the dependency matters.

    It names the three resources that have to outlive the clusters -- the
    drain, the publish grant and the topic -- rather than the module as a
    whole, and that is deliberate on both sides.

    Not less: ordering only the topic leaves the grant free to be revoked
    while a control plane is still emitting, which trades topic_not_found for
    topic_permission_denied and mails the same owners. The drain is the first
    of the three destroyed, so naming it carries the other two.

    Not more: the sink is left out because its filter reads source_projects,
    and in full-install that value comes from kube-agents-iam, which depends
    on the cluster. A gate that reached the sink would close a cycle. Leaving
    it out costs nothing -- a sink deleted while a cluster still emits is the
    case the drain already covers, with the topic and the grant both still in
    place behind this gate.

    `.id` on the grant, never `.etag`: the provider refreshes etag to the
    topic policy's, so any other IAM change on that topic would show this
    value updating in place and upgrade.sh's preview would call it
    PLAN_DRIFT. The dependency is the same either way.
  EOT
  value = join(",", [
    time_sleep.sink_drain.id,
    google_pubsub_topic_iam_member.sink_writer.id,
    google_pubsub_topic.drift_audit.id,
  ])
}
