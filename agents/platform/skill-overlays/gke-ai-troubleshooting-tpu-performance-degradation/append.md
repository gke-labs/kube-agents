<!-- kube-agents: local addition (auto-injected by sync-upstream-skills.py) -->

## kube-agents Credential Broker Relay (Read-Only ML Diagnostics)

In the `kube-agents` sandbox, `gcloud alpha mldiagnostics` is not installed in the container image.
Run read-only ML Diagnostics queries directly through the credential broker's GCP API relay
(`credential_proxy_client.ApiSession`) without fetching a token or setting an `Authorization` header:

| Upstream CLI read | Broker relay `GET` path (`hypercomputecluster.googleapis.com`) |
| --- | --- |
| `gcloud alpha mldiagnostics machine-learning-run list` | `v1alpha/projects/<PROJECT>/locations/<LOCATION>/machineLearningRuns` |
| `gcloud alpha mldiagnostics machine-learning-run describe` | `v1alpha/projects/<PROJECT>/locations/<LOCATION>/machineLearningRuns/<ML_RUN_ID>` |
| `gcloud alpha mldiagnostics monitored-events list` | `v1alpha/projects/<PROJECT>/locations/<LOCATION>/machineLearningRuns/<ML_RUN_ID>/monitoredEvents` |
| `gcloud alpha mldiagnostics monitored-events describe` | `v1alpha/projects/<PROJECT>/locations/<LOCATION>/machineLearningRuns/<ML_RUN_ID>/monitoredEvents/<EVENT_ID>` |
| `gcloud alpha mldiagnostics profiler-target list` | `v1alpha/projects/<PROJECT>/locations/<LOCATION>/machineLearningRuns/<ML_RUN_ID>/profilerTargets` |
| `gcloud alpha mldiagnostics profiler-session list` | `v1alpha/projects/<PROJECT>/locations/<LOCATION>/machineLearningRuns/<ML_RUN_ID>/profilerSessions` |

- Read-only relay calls require `roles/hypercomputecluster.viewer` (or `roles/hypercomputecluster.editor`) and `hypercomputecluster.googleapis.com` enabled on the target project.
- Mutating commands such as `gcloud alpha mldiagnostics profiler-session capture` (`POST .../profilerSessions`) are refused by the read-only broker; present them as user-run recommendations.
