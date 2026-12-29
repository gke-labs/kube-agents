/*
Copyright 2026.

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/

package main

import (
	"context"
	"crypto/tls"
	"flag"
	"net"
	"net/url"
	"os"
	"os/signal"
	"strings"
	"syscall"
	"time"

	// Import all Kubernetes client auth plugins (e.g. Azure, GCP, OIDC, etc.)
	// to ensure that exec-entrypoint and run can make use of them.
	_ "k8s.io/client-go/plugin/pkg/client/auth"

	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
	utilruntime "k8s.io/apimachinery/pkg/util/runtime"
	"k8s.io/apimachinery/pkg/util/validation"
	"k8s.io/client-go/kubernetes"
	clientgoscheme "k8s.io/client-go/kubernetes/scheme"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/healthz"
	"sigs.k8s.io/controller-runtime/pkg/log/zap"
	"sigs.k8s.io/controller-runtime/pkg/metrics/filters"
	metricsserver "sigs.k8s.io/controller-runtime/pkg/metrics/server"
	"sigs.k8s.io/controller-runtime/pkg/webhook"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
	"github.com/gke-labs/kube-agents/k8s-operator/internal/busmigrate"
	"github.com/gke-labs/kube-agents/k8s-operator/internal/controller"
	"github.com/gke-labs/kube-agents/k8s-operator/internal/cronmigrate"
	"github.com/gke-labs/kube-agents/k8s-operator/internal/kvcompact"
	"github.com/gke-labs/kube-agents/k8s-operator/internal/memlimit"
	agentwebhook "github.com/gke-labs/kube-agents/k8s-operator/internal/webhook"
	"k8s.io/apimachinery/pkg/api/meta"
	// +kubebuilder:scaffold:imports
)

// ownPodNameEnv names this pod (the kubelet sets HOSTNAME to it),
// serviceAccountNamespaceFile is where the pod's namespace is mounted,
// managerContainerName is the operator's container in it, and the two image
// variables are the operator's own image and the agent image it derives from.
const (
	operatorImageEnv            = "OPERATOR_IMAGE"
	platformAgentImageEnv       = "PLATFORM_AGENT_IMAGE"
	ownPodNameEnv               = "HOSTNAME"
	serviceAccountNamespaceFile = "/var/run/secrets/kubernetes.io/serviceaccount/namespace" // #nosec G101 -- a path, not a credential
	managerContainerName        = "manager"
)

const (
	// operatorMemoryLimitEnv carries the manager container's memory limit in
	// bytes. Both install paths set it through the Downward API from the
	// container's own limits.memory (charts/kube-agents/templates/
	// operator-deployment.yaml and config/manager/manager.yaml;
	// tests/test_operator_memory_limit_env.py holds the three together), so
	// the soft limit follows whatever limit the cluster admitted, an Autopilot
	// clamp included, with no second number to keep in step with
	// operator.resources.
	operatorMemoryLimitEnv = "OPERATOR_MEMORY_LIMIT_BYTES"
	// operatorMemoryLimitFraction is the share of the container limit the
	// manager takes as its soft limit. The manager is alone in its container,
	// so the tenth left over is headroom for what the cgroup counts and the
	// heap does not: goroutine stacks, the runtime's own structures, and the
	// kernel's accounting. The event watcher takes half, because it shares
	// its container; a soft limit makes the collector work harder as the heap
	// approaches it, it does not cap live heap.
	operatorMemoryLimitFraction = 0.9
)

var (
	scheme   = runtime.NewScheme()
	setupLog = ctrl.Log.WithName("setup")
)

func init() {
	utilruntime.Must(clientgoscheme.AddToScheme(scheme))

	utilruntime.Must(agentv1alpha1.AddToScheme(scheme))
	// +kubebuilder:scaffold:scheme
}

// nolint:gocyclo
func main() {
	// The operator image also runs the bus migration's own pods (#4225):
	// the same binary, so their version contract is the operator's.
	if len(os.Args) > 1 {
		switch os.Args[1] {
		case "bus-migrate":
			ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
			code := busmigrate.Main(ctx, os.Args[2:], os.Stderr)
			stop()
			os.Exit(code)
		case "bus-hash":
			os.Exit(busmigrate.HashMain(os.Args[2:], os.Stderr))
		case "cap-raise":
			// The cap bucket's age raise (#8958), a one-shot Job.
			ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
			code := busmigrate.CapRaiseMain(ctx, os.Args[2:], os.Stderr)
			stop()
			os.Exit(code)
		case cronmigrate.Subcommand:
			// The one-time import of hand-made Hermes cron jobs (#5624).
			ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
			code := cronmigrate.Main(ctx, os.Args[2:], os.Stdout)
			stop()
			os.Exit(code)
		case "kv-compact":
			// The session-state compact's Job (#7600), on the same binary.
			ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
			code := kvcompact.Main(ctx, os.Args[2:], os.Stdout, os.Stderr)
			stop()
			os.Exit(code)
		}
	}
	var metricsAddr string
	var metricsCertPath, metricsCertName, metricsCertKey string
	var webhookCertPath, webhookCertName, webhookCertKey string
	var webhookPort int
	var enableLeaderElection bool
	var probeAddr string
	var secureMetrics bool
	var enableHTTP2 bool
	var apiServerCIDR string
	var tlsOpts []func(*tls.Config)
	flag.StringVar(&metricsAddr, "metrics-bind-address", "0", "The address the metrics endpoint binds to. "+
		"Use :8443 for HTTPS or :8080 for HTTP, or leave as 0 to disable the metrics service.")
	flag.StringVar(&probeAddr, "health-probe-bind-address", ":8081", "The address the probe endpoint binds to.")
	flag.BoolVar(&enableLeaderElection, "leader-elect", false,
		"Enable leader election for controller manager. "+
			"Enabling this will ensure there is only one active controller manager.")
	flag.BoolVar(&secureMetrics, "metrics-secure", true,
		"If set, the metrics endpoint is served securely via HTTPS. Use --metrics-secure=false to use HTTP instead.")
	flag.StringVar(&apiServerCIDR, "kubernetes-api-server-cidr", os.Getenv("KUBERNETES_API_SERVER_CIDR"),
		"Comma-separated CIDRs or IPs for Kubernetes API server egress allowlisting in generated NetworkPolicies.")
	var dnsClusterIP string
	flag.StringVar(&dnsClusterIP, "kubernetes-dns-cluster-ip", os.Getenv("KUBERNETES_DNS_CLUSTER_IP"),
		"Cluster DNS Service ClusterIP for NetworkPolicy DNS egress. Overrides kube-dns discovery.")
	var metadataDaemonIP string
	flag.StringVar(&metadataDaemonIP, "kubernetes-metadata-daemon-ip", os.Getenv("KUBERNETES_METADATA_DAEMON_IP"),
		"Node-local Workload Identity metadata daemon IP for NetworkPolicy egress (rule 3).")
	flag.StringVar(&webhookCertPath, "webhook-cert-path", "", "The directory that contains the webhook certificate.")
	flag.StringVar(&webhookCertName, "webhook-cert-name", "tls.crt", "The name of the webhook certificate file.")
	flag.StringVar(&webhookCertKey, "webhook-cert-key", "tls.key", "The name of the webhook key file.")
	flag.IntVar(&webhookPort, "webhook-port", agentwebhook.DefaultPort,
		"The port the webhook server binds to. Defaults to 10250 because GKE's automatic "+
			"control-plane-to-node firewall rule only permits tcp:443 and tcp:10250; on a private "+
			"cluster the API server cannot reach a webhook on any other port without a manual VPC "+
			"firewall rule, and failurePolicy=Fail then blocks all PlatformAgent writes. The "+
			"kubelet's 10250 is bound on the node IP in a different network namespace, so there is "+
			"no conflict. Changing this alone is not enough: the manager containerPort and the "+
			"webhook Service targetPort have to move with it, or the API server dials a port "+
			"nothing is listening on.")
	flag.StringVar(&metricsCertPath, "metrics-cert-path", "",
		"The directory that contains the metrics server certificate.")
	flag.StringVar(&metricsCertName, "metrics-cert-name", "tls.crt", "The name of the metrics server certificate file.")
	flag.StringVar(&metricsCertKey, "metrics-cert-key", "tls.key", "The name of the metrics server key file.")
	flag.BoolVar(&enableHTTP2, "enable-http2", false,
		"If set, HTTP/2 will be enabled for the metrics and webhook servers")
	opts := zap.Options{
		Development: true,
	}
	opts.BindFlags(flag.CommandLine)
	flag.Parse()

	ctrl.SetLogger(zap.New(zap.UseFlagOptions(&opts)))

	// Before the manager and its cache exist: the soft limit paces the
	// collector against the container's limit from the first informer sync,
	// which is where a cache sized for a larger cluster than the limit was
	// previously OOM-killed with the default pacing (GOGC=100 lets the heap
	// double between collections, whatever the cgroup says).
	if limitBytes, applied, reason := memlimit.Apply(operatorMemoryLimitEnv, operatorMemoryLimitFraction); applied {
		setupLog.Info("Go soft memory limit set from the container's memory limit",
			"bytes", limitBytes, "source", operatorMemoryLimitEnv, "fraction", operatorMemoryLimitFraction)
	} else {
		setupLog.Info("Go soft memory limit not derived; the runtime default applies", "reason", reason)
	}

	// Reject an out-of-range --webhook-port rather than letting controller-runtime
	// silently substitute its own default: webhook.Options.Port <= 0 falls back to 9443
	// (pkg/webhook/server.go), the one port this operator sets DefaultPort to avoid. That
	// spelling is easy to reach by analogy with --metrics-bind-address=0, which does mean
	// "off", and the only symptom would be an info-level log line followed by fail-closed
	// admission blocking every PlatformAgent write.
	if webhookPort < 1 || webhookPort > 65535 {
		setupLog.Error(nil, "invalid --webhook-port: must be between 1 and 65535", "port", webhookPort)
		os.Exit(1)
	}
	// A delegation rounds setting the gateway can't take yet is refused by
	// name and rendered as 1, not a reason to stop reconciling every install.
	if err := controller.ValidateA2ADelegationRoundsMax(); err != nil {
		setupLog.Error(err, "delegation rounds setting refused")
	}

	// if the enable-http2 flag is false (the default), http/2 should be disabled
	// due to its vulnerabilities. More specifically, disabling http/2 will
	// prevent from being vulnerable to the HTTP/2 Stream Cancellation and
	// Rapid Reset CVEs. For more information see:
	// - https://github.com/advisories/GHSA-qppj-fm5r-hxr3
	// - https://github.com/advisories/GHSA-4374-p667-p6c8
	disableHTTP2 := func(c *tls.Config) {
		setupLog.Info("Disabling HTTP/2")
		c.NextProtos = []string{"http/1.1"}
	}

	if !enableHTTP2 {
		tlsOpts = append(tlsOpts, disableHTTP2)
	}

	var webhookServer webhook.Server
	if os.Getenv("ENABLE_WEBHOOKS") != "false" {
		// Initial webhook TLS options
		webhookTLSOpts := tlsOpts
		webhookServerOptions := webhook.Options{
			TLSOpts: webhookTLSOpts,
			Port:    webhookPort,
		}

		if len(webhookCertPath) > 0 {
			setupLog.Info("Initializing webhook certificate watcher using provided certificates",
				"webhook-cert-path", webhookCertPath, "webhook-cert-name", webhookCertName, "webhook-cert-key", webhookCertKey)

			webhookServerOptions.CertDir = webhookCertPath
			webhookServerOptions.CertName = webhookCertName
			webhookServerOptions.KeyName = webhookCertKey
		}

		webhookServer = webhook.NewServer(webhookServerOptions)
	}

	// Metrics endpoint is enabled in 'config/default/kustomization.yaml'. The Metrics options configure the server.
	// More info:
	// - https://pkg.go.dev/sigs.k8s.io/controller-runtime@v0.23.3/pkg/metrics/server
	// - https://book.kubebuilder.io/reference/metrics.html
	metricsServerOptions := metricsserver.Options{
		BindAddress:   metricsAddr,
		SecureServing: secureMetrics,
		TLSOpts:       tlsOpts,
	}

	if secureMetrics {
		// FilterProvider is used to protect the metrics endpoint with authn/authz.
		// These configurations ensure that only authorized users and service accounts
		// can access the metrics endpoint. The RBAC are configured in 'config/rbac/kustomization.yaml'. More info:
		// https://pkg.go.dev/sigs.k8s.io/controller-runtime@v0.23.3/pkg/metrics/filters#WithAuthenticationAndAuthorization
		metricsServerOptions.FilterProvider = filters.WithAuthenticationAndAuthorization
	}

	// If the certificate is not specified, controller-runtime will automatically
	// generate self-signed certificates for the metrics server. While convenient for development and testing,
	// this setup is not recommended for production.
	//
	// TODO(user): If you enable certManager, uncomment the following lines:
	// - [METRICS-WITH-CERTS] at config/default/kustomization.yaml to generate and use certificates
	// managed by cert-manager for the metrics server.
	// - [PROMETHEUS-WITH-CERTS] at config/prometheus/kustomization.yaml for TLS certification.
	if len(metricsCertPath) > 0 {
		setupLog.Info("Initializing metrics certificate watcher using provided certificates",
			"metrics-cert-path", metricsCertPath, "metrics-cert-name", metricsCertName, "metrics-cert-key", metricsCertKey)

		metricsServerOptions.CertDir = metricsCertPath
		metricsServerOptions.CertName = metricsCertName
		metricsServerOptions.KeyName = metricsCertKey
	}

	mgr, err := ctrl.NewManager(ctrl.GetConfigOrDie(), ctrl.Options{
		Scheme:                 scheme,
		Metrics:                metricsServerOptions,
		WebhookServer:          webhookServer,
		HealthProbeBindAddress: probeAddr,
		LeaderElection:         enableLeaderElection,
		LeaderElectionID:       "c5a0294c.kubeagents.x-k8s.io",
		// Step down on shutdown rather than holding the lease until it
		// expires, so the next pod takes over in seconds, not after the
		// lease duration (#6217 measured ~45 s from a helm upgrade to the
		// new pod's first reconcile). controller-runtime releases the lease
		// after the leader-elected runnables have stopped, or once its
		// graceful-shutdown timeout (default 30 s) runs out. The pod's
		// terminationGracePeriodSeconds is 10, so a stop slower than that
		// is killed first and the lease simply expires, as without this
		// option: a release never races a reconcile that is still running.
		// It is safe only because main returns as soon as mgr.Start does:
		// the Start call is main's last statement, its error branch only
		// logs and exits, and main has no defer or go statement that could
		// act after it (manager_wiring_test.go).
		LeaderElectionReleaseOnCancel: true,
		// What this process holds in memory; controller.ManagerCacheOptions
		// says what is in the cache, what is kept out of it, and why.
		Cache:  controller.ManagerCacheOptions(),
		Client: controller.ManagerClientOptions(),
	})
	if err != nil {
		setupLog.Error(err, "Failed to start manager")
		os.Exit(1)
	}

	// The operator's own container image, read from its pod spec. It fills
	// OPERATOR_IMAGE when neither image env var is set, and the run claims'
	// version guard compares it with OPERATOR_IMAGE when that is set
	// (controller.SetRunningOperatorImage): an env var left behind by an
	// image bump would otherwise derive the gateway and broker of an older
	// release. Unread (off the cluster, or the GET refused as Forbidden or
	// NotFound), the guard refuses; a GET that keeps failing any other way
	// through the startup wait exits the operator below.
	runningImage, runningImageID, err := discoverOwnImage(mgr.GetAPIReader())
	if err != nil {
		// Read once, at start, for the operator's whole life: carrying on
		// would render the shell staging scripts (and refuse run claims)
		// until someone restarted it. Exiting hands the retry to the
		// kubelet's restart backoff instead (#9370 review).
		setupLog.Error(err, "Could not read the operator's own pod for the whole startup wait; exiting so the kubelet restarts the operator", "waited", ownDigestWait.String())
		os.Exit(1)
	}
	// The stager's image: this one, by the digest the pod runs, so the copier
	// staged pods run is this operator's (controller.SetStagerImage). Without
	// a digest the render keeps the shell staging scripts.
	controller.SetStagerImage(controller.StagerImageRef(runningImage, runningImageID))
	if runningImage != "" {
		controller.SetRunningOperatorImage(runningImage)
		if os.Getenv(operatorImageEnv) == "" && os.Getenv(platformAgentImageEnv) == "" {
			setupLog.Info("Auto-discovered operator container image from pod spec", "image", runningImage)
			_ = os.Setenv(operatorImageEnv, runningImage)
		}
	}

	// RBAC self-check: say at boot, in one line, whether the ClusterRole bound
	// to this pod is behind the image it runs — the skew a floating tag plus a
	// pod reschedule produces, which otherwise surfaces only as an unbounded
	// `Reconciler error` loop (#1009). The checker then re-probes on its own
	// ticker, off the reconcile worker, and the reconciler puts the last
	// answer on every PlatformAgent's status; see
	// internal/controller/rbac_selfcheck.go.
	//
	// The namespace this pod runs in is read first: the check probes the
	// namespaced half of the role (the Secret verbs) there. It also feeds the
	// NetworkPolicy rule that admits the operator to the gateway's and broker's
	// metrics ports, and the webhook's rule that admits a PlatformAgent in
	// this namespace only. Both install paths set it from the Downward API; off the
	// cluster, under `make run`, it is unset, the namespaced permissions are
	// probed cluster-wide, the rule is not rendered, the poller is not
	// started, and the webhook admits a PlatformAgent in any namespace: no
	// pod IP is reachable from there, and a poller that ran anyway
	// would record a Warning on every CR blaming a NetworkPolicy for the gap.
	operatorNamespace := os.Getenv(controller.OperatorNamespaceEnv)
	if operatorNamespace == "" {
		setupLog.Info("the operator's namespace is unknown; the agent policies will not admit this operator on the metrics ports, status.usage's counters will not advance, credential-proxy falls back to Recreate without standby, and the webhook admits a PlatformAgent in any namespace",
			"variable", controller.OperatorNamespaceEnv)
	} else if errs := validation.IsDNS1123Label(operatorNamespace); len(errs) > 0 {
		// The value becomes kubernetes.io/metadata.name in the metrics rule's
		// selector, which the API server only ever sets to a namespace's own
		// (DNS-1123) name, so a value that is not a DNS-1123 label matches no
		// namespace on any cluster -- and one the selector cannot even carry
		// would have the API server reject the policy on every reconcile. Clear
		// it either way, so the rule is not rendered and the poller, which could
		// reach no pod without it, is not started.
		setupLog.Info("the operator's namespace is not a valid namespace name (DNS-1123 label); the agent policies will not admit this operator on the metrics ports, status.usage's counters will not advance, credential-proxy falls back to Recreate without standby, and the webhook admits a PlatformAgent in any namespace",
			"variable", controller.OperatorNamespaceEnv, "value", operatorNamespace)
		operatorNamespace = ""
	}
	var rbacChecker *controller.RBACChecker
	if clientset, err := kubernetes.NewForConfig(mgr.GetConfig()); err != nil {
		setupLog.Error(err, "RBAC self-check disabled: could not build a clientset")
	} else {
		rbacChecker = controller.NewRBACChecker(clientset.AuthorizationV1().SelfSubjectAccessReviews(), operatorNamespace)
		denied, err := rbacChecker.Probe(context.Background())
		if err != nil {
			setupLog.Error(err, "RBAC self-check could not run; the controller retries it during reconciles")
		} else if len(denied) > 0 {
			setupLog.Error(nil, "RBAC self-check failed: "+controller.RBACIncompleteCause, "denied", denied)
		} else {
			setupLog.Info("RBAC self-check passed: every permission the controller's RBAC markers declare is granted")
		}
		// Re-probe on the checker's own ticker, off the reconcile worker.
		if err := mgr.Add(rbacChecker); err != nil {
			setupLog.Error(err, "Failed to add the RBAC self-check to the manager")
			os.Exit(1)
		}
	}

	apiHost := os.Getenv("KUBERNETES_SERVICE_HOST")
	if mgr.GetConfig() != nil && mgr.GetConfig().Host != "" {
		rawHost := mgr.GetConfig().Host
		if strings.HasPrefix(rawHost, "http://") || strings.HasPrefix(rawHost, "https://") {
			if u, err := url.Parse(rawHost); err == nil && u.Hostname() != "" {
				apiHost = u.Hostname()
			}
		} else {
			host, _, err := net.SplitHostPort(rawHost)
			if err != nil {
				host = rawHost // no port present, use as-is
			}
			host = strings.Trim(host, "[]")
			if host != "" {
				apiHost = host
			}
		}
	}

	reconciler := &controller.PlatformAgentReconciler{
		Client:                   mgr.GetClient(),
		APIReader:                mgr.GetAPIReader(),
		RBAC:                     rbacChecker,
		Recorder:                 mgr.GetEventRecorderFor(controller.PlatformAgentControllerName),
		Scheme:                   mgr.GetScheme(),
		APIServerIP:              apiHost,
		APIServerCIDROverride:    apiServerCIDR,
		DNSClusterIPOverride:     dnsClusterIP,
		MetadataDaemonIPOverride: metadataDaemonIP,
		OperatorNamespace:        operatorNamespace,
		UniverseDomainDetector:   controller.ProbeGCEUniverseDomain,
	}
	if err := reconciler.SetupWithManager(mgr); err != nil {
		setupLog.Error(err, "Failed to create controller", "controller", "platformagent")
		os.Exit(1)
	}
	// status.usage's counters, read from the agent pods' metrics listeners on
	// the leader, off the reconcile path; see
	// internal/controller/usage_counters_poller.go.
	if operatorNamespace != "" {
		if err := mgr.Add(controller.NewUsageCounterPoller(reconciler)); err != nil {
			setupLog.Error(err, "Failed to add the usage counters poller to the manager")
			os.Exit(1)
		}
	}
	// The ChatDeliveryHealthy condition, from each agent's AgentSchedules'
	// report deliveries, on the leader; see
	// internal/controller/chat_delivery.go.
	// main.go tells it below whether the AgentSchedule reconciler, the
	// writer of the deliveries it reads, was registered.
	chatDeliveryPoller := controller.NewChatDeliveryPoller(reconciler)
	if err := mgr.Add(chatDeliveryPoller); err != nil {
		setupLog.Error(err, "Failed to add the chat delivery poller to the manager")
		os.Exit(1)
	}
	// The A2A bus-stream check, read from the bus's metrics exporter on the
	// leader; see internal/controller/platformagent_a2a_bus_streams.go.
	if err := mgr.Add(controller.NewBusStreamPoller(reconciler)); err != nil {
		setupLog.Error(err, "Failed to add the bus stream poller to the manager")
		os.Exit(1)
	}

	// The AgentProfile reconciler, when the CRD is installed. An operator
	// upgraded ahead of its CRDs keeps running everything else. Only a real
	// "no such kind" skips it: any other discovery error (an API server
	// timeout during a control-plane upgrade, say) exits, so the restart
	// tries again instead of running without the controller until the next
	// one.
	profileGVK := agentv1alpha1.GroupVersion.WithKind("AgentProfile")
	_, mapErr := mgr.GetRESTMapper().RESTMapping(profileGVK.GroupKind(), profileGVK.Version)
	profileDenied := controller.AgentProfileAccessDenied(rbacChecker)
	switch {
	case mapErr == nil && len(profileDenied) > 0:
		// An informer the role cannot list never syncs, and a cache that
		// fails to sync stops the manager, so registering it would crashloop
		// the whole operator on an image deployed ahead of its ClusterRole.
		setupLog.Error(nil, "The operator's role cannot read AgentProfiles; skipping the AgentProfile controller. Restart the operator after applying the current ClusterRole.", "denied", profileDenied)
	case mapErr == nil:
		if err := (&controller.AgentProfileReconciler{
			Client:    mgr.GetClient(),
			Scheme:    mgr.GetScheme(),
			APIReader: mgr.GetAPIReader(),
			Recorder:  mgr.GetEventRecorderFor("agentprofile-controller"),
			// A role that can't read Tiers lists none: a cached list would
			// start an informer that never syncs (#3659, #1009's case).
			TiersUnreadable: len(controller.TierAccessDenied(rbacChecker)) > 0,
		}).SetupWithManager(mgr); err != nil {
			setupLog.Error(err, "Failed to create controller", "controller", "agentprofile")
			os.Exit(1)
		}
	case meta.IsNoMatchError(mapErr):
		setupLog.Info("AgentProfile CRD is not installed on cluster; skipping the AgentProfile controller. Restart the operator after installing the CRD to enable it.")
	default:
		setupLog.Error(mapErr, "Failed to discover the AgentProfile kind")
		os.Exit(1)
	}

	// The Tier reconciler, gated as the AgentProfile one is (#3659).
	tierGVK := agentv1alpha1.GroupVersion.WithKind("Tier")
	_, tierMapErr := mgr.GetRESTMapper().RESTMapping(tierGVK.GroupKind(), tierGVK.Version)
	tierDenied := controller.TierAccessDenied(rbacChecker)
	switch {
	case tierMapErr == nil && len(tierDenied) > 0:
		setupLog.Error(nil, "The operator's role cannot read Tiers; skipping the Tier controller. Restart the operator after applying the current ClusterRole.", "denied", tierDenied)
	case tierMapErr == nil:
		if err := (&controller.TierReconciler{Client: mgr.GetClient(), Scheme: mgr.GetScheme()}).SetupWithManager(mgr); err != nil {
			setupLog.Error(err, "Failed to create controller", "controller", "tier")
			os.Exit(1)
		}
	case meta.IsNoMatchError(tierMapErr):
		setupLog.Info("Tier CRD is not installed on cluster; skipping the Tier controller. Restart the operator after installing the CRD to enable it.")
	default:
		setupLog.Error(tierMapErr, "Failed to discover the Tier kind")
		os.Exit(1)
	}

	// The AgentSchedule reconciler (#5617), on unless A2A_AGENT_SCHEDULES is
	// "false", and gated as the Tier one is: a missing CRD or
	// a role that can't read schedules skips it rather than crashlooping. It
	// also watches and reads AgentProfiles, so it needs the AgentProfile
	// controller's gate too: without that kind, or a role that can list it,
	// its informer never syncs and the manager stops.
	if controller.AgentSchedulesEnabled() {
		schedGVK := agentv1alpha1.GroupVersion.WithKind("AgentSchedule")
		_, schedMapErr := mgr.GetRESTMapper().RESTMapping(schedGVK.GroupKind(), schedGVK.Version)
		schedDenied := controller.AgentScheduleAccessDenied(rbacChecker)
		switch {
		case schedMapErr == nil && len(schedDenied) > 0:
			setupLog.Error(nil, "The operator's role cannot read AgentSchedules; skipping the AgentSchedule controller. Restart the operator after applying the current ClusterRole.", "denied", schedDenied)
		case schedMapErr == nil && mapErr != nil:
			// Only "no such kind" gets here: any other discovery error
			// exited at the AgentProfile controller above.
			setupLog.Info("AgentProfile CRD is not installed on cluster; skipping the AgentSchedule controller, which reads profiles. Restart the operator after installing the CRD to enable it.")
		case schedMapErr == nil && len(profileDenied) > 0:
			setupLog.Error(nil, "The operator's role cannot read AgentProfiles; skipping the AgentSchedule controller, which reads profiles. Restart the operator after applying the current ClusterRole.", "denied", profileDenied)
		case schedMapErr == nil:
			if err := (&controller.AgentScheduleReconciler{Client: mgr.GetClient(), Scheme: mgr.GetScheme(), APIReader: mgr.GetAPIReader(),
				Recorder: mgr.GetEventRecorderFor("agentschedule-controller"),
				// As the AgentProfile controller's: a cached list of Tiers
				// the role can't read would never sync.
				TiersUnreadable: len(controller.TierAccessDenied(rbacChecker)) > 0}).SetupWithManager(mgr); err != nil {
				setupLog.Error(err, "Failed to create controller", "controller", "agentschedule")
				os.Exit(1)
			}
			chatDeliveryPoller.ScheduleReconcilerRegistered()
		case meta.IsNoMatchError(schedMapErr):
			setupLog.Info("AgentSchedule CRD is not installed on cluster; skipping the AgentSchedule controller. Restart the operator after installing the CRD to enable it.")
		default:
			setupLog.Error(schedMapErr, "Failed to discover the AgentSchedule kind")
			os.Exit(1)
		}
	}

	if os.Getenv("ENABLE_WEBHOOKS") != "false" {
		webhooks := []struct {
			name      string
			setupFunc func(ctrl.Manager) error
		}{
			// The validator holds a PlatformAgent to operatorNamespace, the
			// namespace the write Role is bound in; empty (off the cluster)
			// skips that rule.
			{"PlatformAgent", func(mgr ctrl.Manager) error {
				return agentwebhook.SetupPlatformAgentWebhookWithManager(mgr, operatorNamespace)
			}},
		}

		for _, wh := range webhooks {
			if err := wh.setupFunc(mgr); err != nil {
				setupLog.Error(err, "unable to create webhook", "webhook", wh.name)
				os.Exit(1)
			}
		}
	} else {
		setupLog.Info("Webhooks are disabled via ENABLE_WEBHOOKS env var")
	}
	// +kubebuilder:scaffold:builder

	if err := mgr.AddHealthzCheck("healthz", healthz.Ping); err != nil {
		setupLog.Error(err, "Failed to set up health check")
		os.Exit(1)
	}
	if err := mgr.AddReadyzCheck("readyz", healthz.Ping); err != nil {
		setupLog.Error(err, "Failed to set up ready check")
		os.Exit(1)
	}

	setupLog.Info("Starting manager")
	if err := mgr.Start(ctrl.SetupSignalHandler()); err != nil {
		setupLog.Error(err, "Failed to run manager")
		os.Exit(1)
	}
}

// discoverOwnImage is the image of this pod's manager container (or its only
// container), read through the API from the pod named by HOSTNAME in the
// service account's namespace. Off a cluster (no HOSTNAME or no service
// account namespace) it is "" with no error; a pod read that still fails
// when waitForOwnDigest's bound runs out is an error.
func discoverOwnImage(reader client.Reader) (image, imageID string, err error) {
	podName := os.Getenv(ownPodNameEnv)
	nsBytes, readErr := os.ReadFile(serviceAccountNamespaceFile)
	if readErr != nil || podName == "" {
		return "", "", nil
	}
	key := types.NamespacedName{Namespace: strings.TrimSpace(string(nsBytes)), Name: podName}
	read := func() (string, string, error) {
		var pod corev1.Pod
		if err := reader.Get(context.Background(), key, &pod); err != nil {
			return "", "", err
		}
		image, imageID := ownContainerImage(&pod)
		return image, imageID, nil
	}
	return waitForOwnDigest(read, ownDigestWait, time.Second)
}

// ownDigestWait bounds how long startup waits for the kubelet to report the
// running digest. Under the liveness probe's window, so a slow report delays
// the manager rather than restarting it.
const ownDigestWait = 30 * time.Second

// waitForOwnDigest reads the operator's own image and, while the read fails,
// or its spec image carries no digest and the status has not reported one
// yet, reads it again every interval until wait has passed. A read still
// failing then is returned as the error: the caller exits rather than run
// for its whole life on a startup read the API happened to fail. A read the
// API answers Forbidden (RBAC without get on pods) or NotFound (HOSTNAME is
// not the pod's name) won't come right on a restart, so it is not retried
// and not an error: the operator runs as before this wait existed, with the
// shell staging scripts and run claims refused, and says so. The kubelet writes a container's
// imageID to the API after the container starts, so a first read can race
// it; without the wait, a restart that lost the race would render the shell
// staging scripts for that operator's whole life, and every staged pod would
// roll each time a restart won or lost it (#9327).
func waitForOwnDigest(read func() (string, string, error), wait, interval time.Duration) (image, imageID string, err error) {
	deadline := time.Now().Add(wait)
	for {
		img, id, err := read()
		switch {
		case apierrors.IsForbidden(err) || apierrors.IsNotFound(err):
			setupLog.Error(err, "Could not read the operator's own pod, and a restart won't change that: staging keeps the shell scripts, so an image without /bin/sh fails to stage, and the run claims switch stays refused. Give the operator's ServiceAccount get on its own pod (and check HOSTNAME is the pod's name), then restart it")
			return "", "", nil
		case err != nil && !time.Now().Before(deadline):
			return "", "", err
		case err != nil:
			setupLog.Info("Could not read the operator's own pod; reading it again", "error", err.Error())
		case img == "" || controller.StagerImageRef(img, id) != "":
			return img, id, nil
		case !time.Now().Before(deadline):
			setupLog.Error(nil, "The operator's pod reports no image digest; staging keeps the shell scripts, so an image without /bin/sh cannot be staged until the operator restarts", "image", img, "waited", wait.String())
			return img, id, nil
		}
		time.Sleep(interval)
	}
}

// ownContainerImage is the manager container's spec image and the imageID
// its status reports ("" until the kubelet has pulled it).
func ownContainerImage(pod *corev1.Pod) (image, imageID string) {
	var name string
	for _, c := range pod.Spec.Containers {
		if (c.Name == managerContainerName || len(pod.Spec.Containers) == 1) && c.Image != "" {
			name, image = c.Name, c.Image
			break
		}
	}
	if image == "" {
		return "", ""
	}
	for _, cs := range pod.Status.ContainerStatuses {
		if cs.Name == name {
			imageID = cs.ImageID
		}
	}
	return image, imageID
}
