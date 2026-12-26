// The a2a chatops gateway: chat in (every armed backend of Google Chat, Slack, Teams
// and Discord, behind one mux beside the console), tasks on the bus out.
//
// PLAYGROUND POSTURE: bot token as a plain Secret, no exporter, no breaker,
// gateway sweep as the only janitor. Each has a decided design in
// docs/designs/spec-nats-deployment.md and spec-chatops-gateway.md.
//
// The auth callout is no longer on that list - it is armed, and the sessions
// this gateway spawns authenticate through it with per-pod grants. The gateway
// itself dials as the static NATS user (NATS_USER/NATS_PASSWORD) by default,
// or, at A2A_GATEWAY_BUS_AUTH=token, with its projected ServiceAccount token,
// which the callout mints from the gateway's own map entry (#5301). Both are
// rendered until the static user is retired a release after the flip.
package main

import (
	"context"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"os"
	"os/signal"
	"syscall"

	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/a2a/auditexport"
	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/gateway"
	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/spans"
	"k8s.io/client-go/dynamic"
	"k8s.io/client-go/kubernetes"
)

const (
	// exitFailure is the one non-zero exit code this binary has: config,
	// dial, adapter and run failures all leave through it, each having
	// logged its own reason at the site that found it.
	exitFailure = 1

	// metricsUnavailableAlert is the one line a metrics listener that could
	// not start leaves, whichever step refused it.
	metricsUnavailableAlert = "ALERT metrics listener unavailable; the gateway serves no /metrics and no /readyz until it restarts, so the pod never reads Ready and the PlatformAgent stays Provisioning; conversations are unaffected"

	// auditExporterStoppedAlert is logged on stderr if the opt-in TASKS audit
	// stdout exporter exits unexpectedly while the gateway is still leading.
	auditExporterStoppedAlert = "ALERT tasks audit stdout exporter stopped unexpectedly; conversations are unaffected"
)

// terminationLogPath is the kubelet's default terminationMessagePath.
var terminationLogPath = "/dev/termination-log"

// homeLearnBackends maps a chat.notify route's platform to the gateway
// backend that can learn that platform's home channel (armHomeLearn).
var homeLearnBackends = map[string]string{
	lib.NotifyPlatformSlack: gateway.BackendSlack,
	lib.NotifyPlatformGchat: gateway.BackendGchat,
}

// terminationLogMode is the termination message's file mode: owner-only,
// as gosec's G306 asks. The kubelet reads the file through its host-side
// mount, not as the container's user, so it still reads it.
const terminationLogMode = 0o600

func main() {
	os.Exit(run())
}

// run owns what a test cannot: the process logger, the signal context and
// the exit code. Everything that can fail is in realMain, which returns the
// error instead of exiting so a test can drive it to each failure.
func run() int {
	log := slog.New(slog.NewJSONHandler(os.Stderr, nil))
	slog.SetDefault(log)

	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()

	if args := os.Args[1:]; isFeedbackCommand(args) {
		if err := feedbackMain(ctx, args, os.Stdout, os.Stderr, log); err != nil {
			return exitFailure
		}
		return 0
	}
	// Task spans (spans.Setup): off unless the operator named a collector. A
	// failure to start the exporter leaves the binary running without them.
	if shutdownSpans, err := spans.Setup(ctx); err != nil {
		log.Warn("task spans: the exporter did not start; spans are off", "err", err)
	} else {
		defer spans.Flush(shutdownSpans, log)
	}
	if err := realMain(ctx, log); err != nil {
		return exitFailure
	}
	return 0
}

// buildAdapters puts every configured chat backend (backends, keyed by
// backend name) and the console adapter behind one mux. The console runs
// whenever the gateway runs: its identity renders under mode next like the
// rest of the bus, and a render that predates it surfaces as a logged
// refusal on the console subscription, not a boot failure
// (spec-chatops-gateway.md, "The console adapter"). With no real backend (an
// inject-only eval install) the console is the only chat backend and is
// returned alone, since a mux of one would need a key for nothing.
func buildAdapters(cfg *gateway.Config, backends map[string]gateway.Adapter, natsOpts []nats.Option, log *slog.Logger) (gateway.Adapter, error) {
	console, err := gateway.NewConsoleAdapter(cfg.NATSURL, natsOpts, log)
	if err != nil {
		return nil, err
	}
	return buildAdaptersWith(backends, console, log)
}

// a2aDoorOptions carries the A2A door's configuration from the environment
// to the door: the card's public URL and addressee, the task deadline, and
// each sign-in class's arming and allowlist. One function, so a class the
// config reads cannot be left out of the door that would check it.
func a2aDoorOptions(cfg *gateway.Config, log *slog.Logger) gateway.A2ADoorOptions {
	return gateway.A2ADoorOptions{
		PublicURL:          cfg.A2ADoorPublicURL,
		DefaultAddressee:   cfg.DefaultAddressee,
		TaskDeadline:       cfg.TaskDeadline,
		GoogleClientID:     cfg.A2ADoorGoogleClientID,
		GoogleAllowedUsers: cfg.A2ADoorAllowedUsers,
		EntraTenantID:      cfg.A2ADoorEntraTenantID,
		EntraClientID:      cfg.A2ADoorEntraClientID,
		EntraAllowedUsers:  cfg.A2ADoorEntraAllowedUsers,
		Logger:             log,
	}
}

// buildAdaptersWith is buildAdapters around a console adapter already
// dialed, which realMain keeps for the console's chat.notify route. A lone
// real backend is the mux's primary; with two or more no one backend is.
func buildAdaptersWith(backends map[string]gateway.Adapter, console *gateway.ConsoleAdapter, log *slog.Logger) (gateway.Adapter, error) {
	if len(backends) == 0 {
		return console, nil
	}
	all := map[string]gateway.Adapter{gateway.BackendConsole: console}
	primary := ""
	for name, a := range backends {
		all[name] = a
		if len(backends) == 1 {
			primary = name
		}
	}
	return gateway.NewMultiAdapter(primary, gateway.BackendConsole, all, log)
}

// buildBackendAdapters builds one adapter per backend in cfg.Backends(),
// keyed by backend name. One set of metrics serves them all.
func buildBackendAdapters(cfg *gateway.Config, metrics *gateway.Metrics, log *slog.Logger) (map[string]gateway.Adapter, error) {
	adapters := map[string]gateway.Adapter{}
	for _, backend := range cfg.Backends() {
		switch backend {
		case gateway.BackendGchat:
			chat, err := gateway.NewGoogleChatAdapter(cfg.GchatRelayURL, cfg.GchatTokenPath, log)
			if err != nil {
				return nil, fmt.Errorf("%s: %w", backend, err)
			}
			chat.SetMetrics(metrics)
			adapters[backend] = chat
		case gateway.BackendSlack:
			sl, err := gateway.NewSlackAdapter(cfg.SlackBotToken, cfg.SlackAppToken, log)
			if err != nil {
				return nil, fmt.Errorf("%s: %w", backend, err)
			}
			// The allowlist's T…:U… entries: other workspaces' members it serves.
			sl.SetAllowedGuests(cfg.SlackAllowedUsers)
			sl.SetMetrics(metrics)
			// End-to-end test users, meant for CI and eval installs; the
			// allowlist still decides who is served.
			sl.SetTestUsers(cfg.SlackTestUsers)
			adapters[backend] = sl
		case gateway.BackendTeams:
			tm, err := gateway.NewTeamsAdapter(cfg.TeamsRelayURL, cfg.TeamsTokenPath, cfg.TeamsTenantID, cfg.TeamsAdaptiveCards, log)
			if err != nil {
				return nil, fmt.Errorf("%s: %w", backend, err)
			}
			// The allowlist, so a sender listed by either of their ids is
			// handed over under the listed one; the gateway still decides.
			tm.SetAllowedUsers(cfg.TeamsAllowedUsers, cfg.TeamsAllowAllUsers)
			tm.SetMessageMarks(cfg.TeamsMessageMarks)
			tm.SetMetrics(metrics)
			adapters[backend] = tm
		case gateway.BackendDiscord:
			dc, err := gateway.NewDiscordAdapter(cfg.DiscordToken, log)
			if err != nil {
				return nil, fmt.Errorf("%s: %w", backend, err)
			}
			adapters[backend] = dc
		default:
			return nil, fmt.Errorf("unknown chat backend %q", backend)
		}
	}
	return adapters, nil
}

// composeAdapters is the whole stack the gateway drives: the chat backends
// behind the mux, and the doors (inject, A2A), when armed, beside the mux
// rather than inside it. The order matters. The gateway finds the door's
// ProbeSink, TaskObserver and InboundObserver by type assertion on the top
// of the stack, and the side door implements them for exactly that reason
// (sidedoor.go). MultiAdapter has no ProbeSink or InboundObserver and its
// prefix dispatch has no key for an inject: or a2a: conversation. It does pass
// TaskObserver and SessionLookupSink on to the chat backend, which is how
// the Slack adapter below it learns its session threads.
func composeAdapters(cfg *gateway.Config, backends map[string]gateway.Adapter, doors []gateway.DoorSpec, natsOpts []nats.Option, log *slog.Logger) (gateway.Adapter, error) {
	console, err := gateway.NewConsoleAdapter(cfg.NATSURL, natsOpts, log)
	if err != nil {
		return nil, err
	}
	return composeAdaptersWith(backends, console, doors, log)
}

// composeAdaptersWith is composeAdapters around a console adapter already
// dialed.
func composeAdaptersWith(backends map[string]gateway.Adapter, console *gateway.ConsoleAdapter, doors []gateway.DoorSpec, log *slog.Logger) (gateway.Adapter, error) {
	chat, err := buildAdaptersWith(backends, console, log)
	if err != nil {
		return nil, err
	}
	if len(doors) == 0 {
		return chat, nil
	}
	return gateway.WithSideDoors(chat, doors, log), nil
}

// realMain is the gateway from configuration to shutdown. Every failure is
// logged where it is found and then returned; realMain itself logs nothing
// about the exit, and run maps every error to the same exit code.
// gateway.FromEnv is the first call, so a configuration error returns before
// anything is dialed.
func realMain(ctx context.Context, log *slog.Logger) error {
	cfg, err := gateway.FromEnv()
	if err != nil {
		log.Error("config", "err", err)
		return err
	}
	logSessionHarnessRefused(log, cfg)
	// The install's Tier resources, rendered by the operator (#3659): the
	// mint validates every grant against the tier table.
	capability.StartTierFile(ctx, os.Getenv, log)

	natsOpts, err := gatewayNATSOptions(cfg)
	if err != nil {
		log.Error("nats auth", "err", err)
		return err
	}
	// The profile supervisor gate (#5301): the cutoff and the profile names,
	// both unset until the operator renders them from the latched profile
	// supervisor form. A malformed cutoff reads as latched at this start.
	gate := lib.ProfileSupervisorGateFromEnv(ctx, os.Getenv, log)
	client, err := lib.Connect(ctx, cfg.NATSURL, append([]lib.ClientOption{
		lib.WithName("a2a-gateway"),
		lib.WithLogger(log),
		lib.WithAgreementPolicy(gateway.SupervisorAgreement(cfg)),
		lib.WithNATSOptions(natsOpts...),
	}, gate.ClientOptions()...)...)
	if err != nil {
		log.Error("nats connect", "err", err)
		return err
	}
	defer client.Close()

	// FromEnv already enforced that the door carries a token if it is armed
	// at all. Every armed real backend runs; cfg.Backend() is the first of
	// them, or "" when only a door is armed (gateway.New then picks the door
	// default), and stays the gateway's authority default.
	backend := cfg.Backend()
	// One set of counters for the whole process: the gateway counts what it
	// relays, the Chat adapter counts its pulls, the Slack adapter reports its
	// connection, and the metrics listener serves them all (gateway/metrics.go).
	metrics := gateway.NewMetrics()
	metrics.SetProfileSupervisorGate(gate, client.ProfileSupervisorDrops)
	backendAdapters, err := buildBackendAdapters(cfg, metrics, log)
	if err != nil {
		log.Error("adapter", "backends", cfg.Backends(), "err", err)
		return err
	}
	if len(backendAdapters) == 0 && !cfg.InjectArmed() && !cfg.A2ADoorArmed() {
		// No real backend: the doors (inject, A2A) and the console are the
		// only ingresses, which is what lets an eval install's gateway start
		// at all (#1660).
		log.Info("console-only: no chat backend, serving the console door")
	}
	// The door is a side door, not a backend: it can be armed beside any
	// of the above, and the composite routes by conversation key. Dev and
	// eval installs only; the operator renders A2A_INJECT_LISTEN and the
	// token only under its eval flag. See a2a/gateway/inject.go.
	var doors []gateway.DoorSpec
	var injectDoor *gateway.InjectAdapter
	if cfg.InjectArmed() {
		door, err := newInjectDoor(cfg, log)
		if err != nil {
			log.Error("inject door", "err", err)
			return err
		}
		doors = append(doors, gateway.InjectDoorSpec(door))
		injectDoor = door
	}
	// The A2A door is the same kind of thing for an agent caller: armed
	// beside any backend or alone, routed by its own key prefix, its
	// callers resolved through its own map. See a2a/gateway/a2adoor.go.
	if cfg.A2ADoorArmed() {
		door, err := gateway.NewA2ADoor(cfg.A2ADoorListen, cfg.A2ADoorToken, a2aDoorOptions(cfg, log))
		if err != nil {
			log.Error("A2A door", "err", err)
			return err
		}
		doors = append(doors, gateway.A2ADoorSpec(door))
	}

	console, err := gateway.NewConsoleAdapter(cfg.NATSURL, natsOpts, log)
	if err != nil {
		log.Error("console adapter", "err", err)
		return err
	}
	adapter, err := composeAdaptersWith(backendAdapters, console, doors, log)
	if err != nil {
		log.Error("console adapter", "err", err)
		return err
	}

	gw, err := gateway.New(gateway.Options{
		Client:  client,
		Adapter: adapter,
		Config:  cfg,
		Logger:  log,
		Backend: backend,
		Metrics: metrics,
	})
	if err != nil {
		log.Error("gateway", "err", err)
		return err
	}
	// The console adapter checks a frame's login token with the gateway's
	// own verifier (#9208): one key cache, one start-up log line.
	console.SetIdentityVerifier(gw.ConsoleIdentity())
	gw.SetConsoleReplySink(console)
	armResolvedScope(cfg, gw, log)
	armScheduleCheck(ctx, cfg, gw, log)
	// lead is all of the gateway's work: the chat.notify routes and Run.
	// Under the election it runs only while this replica holds the lease.
	lead := func(ctx context.Context, opts gateway.RunOptions) error {
		notifiers := chatNotifiers(cfg, backendAdapters, gw.Conversations, log)
		// A schedule trigger's report posts to the home channel, or to its
		// schedule's destination, through the same routes
		// (gateway/scheduled_reports.go).
		gw.SetHomeReporters(notifiers...)
		for _, notifier := range notifiers {
			// Home posts refused for want of a home channel are kept in the
			// session-state bucket and digested when a channel arrives
			// (gateway/notify_refused.go), each backend in its own store.
			notifier.SetKept(gateway.NewRefusedStore(client, notifier.Backend()))
			// The home source is wired before the route starts: Start's boot
			// line reads it, and nothing writes it after. The Slack and Chat
			// routes learn their homes; armHomeLearn returns early for the
			// rest, and for a backend the operator did not arm.
			if backend, ok := homeLearnBackends[notifier.Backend()]; ok {
				armHomeLearn(cfg, backend, backendAdapters[backend], notifier, log)
			}
			defer runNotifier(ctx, notifier, client)()
		}
		// The console's route runs whenever the console does: a card filed
		// from a console turn reports back into its conversation as a notify
		// frame.
		consoleNotifier := gateway.NewConsoleNotifier(console, log)
		consoleNotifier.SetConversations(gw.Conversations(console))
		defer runNotifier(ctx, consoleNotifier, client)()
		// The inject door's route, on the console's code path, runs only
		// with the door armed: a card filed from an eval turn reports back
		// into its inject conversation, where the harness reads it. On any
		// other gateway nothing subscribes to chat.notify.inject, and the
		// operator grants the subject only under the same eval flag.
		if n := injectNotifier(injectDoor, gw.Conversations, log); n != nil {
			defer runNotifier(ctx, n, client)()
		}
		// The opt-in TASKS audit stdout exporter runs only while this replica
		// leads, writing structured JSONL records to stdout while operational
		// logs remain on stderr. Defers are LIFO, so stopAudit drains before
		// client.Close.
		if cfg.AuditExport {
			stopAudit, err := startAuditExporter(ctx, client, cfg, os.Stdout, log)
			if err != nil {
				log.Error("tasks audit exporter", "err", err)
				return err
			}
			defer stopAudit()
		}
		return gw.RunWith(ctx, opts)
	}

	log.Info("a2a gateway starting",
		"nats", cfg.NATSURL,
		"backends", cfg.Backends(),
		"injectDoor", cfg.InjectArmed(),
		"a2aDoor", cfg.A2ADoorArmed(),
		"defaultAddressee", cfg.DefaultAddressee,
		"spawnSessions", cfg.SpawnSessions,
		"auditExport", cfg.AuditExport,
		"idleTTL", cfg.IdleTTL.String(),
		"dmIdleTTL", cfg.DMIdleTTL.String(),
		"elected", cfg.Elected())
	if !cfg.Elected() {
		return serve(ctx, cfg, gw.Metrics(), gw.Readiness, log, func(ctx context.Context) error {
			return lead(ctx, gateway.RunOptions{})
		})
	}
	election, err := gatewayElection(cfg, log)
	if err != nil {
		log.Error("gateway election", "err", err)
		return err
	}
	// While it stands by, the replica answers on its doors' addresses with
	// the holder and the port-forward that reaches it; leading, it closes
	// them first so the doors can bind.
	election.View = &gateway.LeaseView{}
	standby, err := gateway.StartStandbyDoors(standbyListens(cfg), cfg.Namespace, election.View, log)
	if err != nil {
		log.Error("standby doors", "err", err)
		return err
	}
	defer standby.Stop()
	return serve(ctx, cfg, gw.Metrics(), gateway.ElectedReadiness(gw, election.View, election.Identity), log, func(ctx context.Context) error {
		return election.Run(ctx, gw, leadAfterStandby(standby, lead))
	})
}

// leadAfterStandby is lead with the standby's doors closed first, so the
// doors can bind the addresses the standby answered on.
func leadAfterStandby(standby *gateway.StandbyDoors, lead func(context.Context, gateway.RunOptions) error) func(context.Context, gateway.RunOptions) error {
	return func(ctx context.Context, opts gateway.RunOptions) error {
		standby.Stop()
		return lead(ctx, opts)
	}
}

// standbyListens is the armed doors' addresses, which a standby answers on.
func standbyListens(cfg *gateway.Config) []string {
	var listens []string
	if cfg.InjectArmed() {
		listens = append(listens, cfg.InjectListen)
	}
	if cfg.A2ADoorArmed() {
		listens = append(listens, cfg.A2ADoorListen)
	}
	return listens
}

// gatewayElection is the campaign for the gateway's Lease, through the pod's
// own ServiceAccount.
func gatewayElection(cfg *gateway.Config, log *slog.Logger) (gateway.Election, error) {
	rc, err := gateway.InClusterRESTConfig()
	if err != nil {
		return gateway.Election{}, fmt.Errorf("the election is configured (lease %s) but there is no in-cluster config: %w", cfg.GatewayLease, err)
	}
	cs, err := kubernetes.NewForConfig(rc)
	if err != nil {
		return gateway.Election{}, fmt.Errorf("the election's Kubernetes client: %w", err)
	}
	return gateway.Election{
		Client:    cs,
		Namespace: cfg.Namespace,
		Lease:     cfg.GatewayLease,
		Identity:  cfg.PodName,
		Log:       log,
	}, nil
}

// gatewayInboxOwner is the gateway user's inbox owner, _INBOX.gateway: the
// static user's name and the callout map entry's user alike.
const gatewayInboxOwner = "gateway"

// gatewayNATSOptions is how the gateway's user dials, the gateway's own
// connection and the feedback export's alike: as the static user, or on
// A2A_GATEWAY_BUS_AUTH=token with its ServiceAccount token, which the
// callout mints as the same user with the same inbox (#5301).
func gatewayNATSOptions(cfg *gateway.Config) ([]nats.Option, error) {
	if cfg.BusAuth == gateway.BusAuthToken {
		return lib.KSATokenNATSOptions(cfg.BusTokenFile, gatewayInboxOwner)
	}
	natsOpts := []nats.Option{
		// The gateway user may only subscribe under its own inbox prefix
		// (per-user _INBOX prefixes, deployment spec); the JS API replies
		// every publish and consume depends on land there.
		nats.CustomInboxPrefix("_INBOX." + gatewayInboxOwner),
	}
	if cfg.NATSUser != "" {
		natsOpts = append(natsOpts, nats.UserInfo(cfg.NATSUser, cfg.NATSPassword))
	}
	return natsOpts, nil
}

// chatNotifiers builds one chat.notify route per real backend adapter, in
// cfg.Backends() order; a backend whose route does not arm is left out.
func chatNotifiers(cfg *gateway.Config, backends map[string]gateway.Adapter, conversations func(gateway.Adapter) gateway.NotifyConversations,
	log *slog.Logger) []*gateway.Notifier {
	var notifiers []*gateway.Notifier
	for _, name := range cfg.Backends() {
		a, ok := backends[name]
		if !ok {
			continue
		}
		if n := chatNotifier(cfg, a, conversations, log); n != nil {
			notifiers = append(notifiers, n)
		}
	}
	return notifiers
}

// injectNotifier builds the inject door's chat.notify route, or nil when the
// door is not armed (door nil): the gateway then neither subscribes to nor
// answers chat.notify.inject, and a publish there finds no responder even
// where a grant would let it through. It also arms the door's eval-only plant
// route with the same conversations' report keeper (inject_plant.go), so the
// plant route exists exactly where the inject notify route does.
func injectNotifier(door *gateway.InjectAdapter, conversations func(gateway.Adapter) gateway.NotifyConversations, log *slog.Logger) *gateway.Notifier {
	if door == nil {
		return nil
	}
	conv := conversations(door)
	n := gateway.NewInjectNotifier(door, log)
	n.SetConversations(conv)
	if keeper, ok := conv.(gateway.ReportKeeper); ok {
		door.SetReportKeeper(keeper)
	}
	return n
}

// chatNotifier builds the chat.notify route for the backend adapter, or nil
// when the backend has none. The route posts the agent's messages that answer
// no live turn: proactive posts to the home channel, and a kanban card's
// report back into the conversation it came from, checked against the
// gateway's session records (conversations is gw.Conversations). With no home
// channel it serves conversation requests, and a schedule's destination, only. A malformed home channel
// leaves the route unarmed rather than the gateway down: chat ingress matters
// more than these posts.
func chatNotifier(cfg *gateway.Config, backend gateway.Adapter, conversations func(gateway.Adapter) gateway.NotifyConversations,
	log *slog.Logger) *gateway.Notifier {
	if slack, ok := backend.(*gateway.SlackAdapter); ok {
		switch {
		case cfg.SlackHomeChannel != "":
		case cfg.HomeLearnArmed():
			log.Info("chat.notify home posts use a learned home channel: none is configured, so they go to the channel the gateway learned, or wait for the first mention in a channel to set one; conversation posts are armed")
		default:
			log.Warn("chat.notify home posts not armed: no Slack home channel configured; conversation posts are")
		}
		n, err := gateway.NewSlackNotifier(slack, cfg.SlackHomeChannel, log)
		if err != nil {
			log.Error("chat.notify route not armed", "err", err)
			return nil
		}
		n.SetConversations(conversations(slack))
		// A built-in schedule's destination passes Slack's check before each
		// post to it (gateway/schedule_destinations.go).
		n.SetDestinationVerifier(slack.CheckDestination)
		return n
	}
	if teams, ok := backend.(*gateway.TeamsAdapter); ok {
		if cfg.TeamsHomeChannel == "" {
			log.Warn("chat.notify home posts not armed: no Teams home channel configured; conversation posts are")
		}
		n, err := gateway.NewTeamsNotifier(teams, cfg.TeamsHomeChannel, log)
		if err != nil {
			log.Error("chat.notify route not armed", "err", err)
			return nil
		}
		n.SetConversations(conversations(teams))
		return n
	}
	gchat, ok := backend.(*gateway.GoogleChatAdapter)
	if !ok {
		return nil
	}
	switch {
	case cfg.GchatHomeChannel != "":
	case cfg.GchatHomeLearnArmed():
		log.Info("chat.notify home posts use a learned home channel: none is configured, so they go to the space the gateway learned, or wait for the first mention in a space to set one; conversation posts are armed")
	default:
		log.Warn("chat.notify home posts not armed: no home channel configured; conversation posts are")
	}
	n, err := gateway.NewGchatNotifier(gchat, cfg.GchatHomeChannel, log)
	if err != nil {
		log.Error("chat.notify route not armed", "err", err)
		return nil
	}
	n.SetConversations(conversations(gchat))
	n.SetDestinationVerifier(gchat.CheckDestination)
	return n
}

// armResolvedScope points the profile-route scope check at the scope
// publisher's ConfigMap (Config.ResolvedScopeConfigMap), read with the pod's
// own ServiceAccount, whose Role allows get on that one name. Without it, or
// when the client cannot be built, a target only a resolution can confirm is
// refused as unconfirmed.
func armResolvedScope(cfg *gateway.Config, gw *gateway.Gateway, log *slog.Logger) {
	if cfg.ResolvedScopeConfigMap == "" {
		return
	}
	rc, err := gateway.InClusterRESTConfig()
	if err != nil {
		log.Error("resolved scope not armed: no in-cluster config", "err", err)
		return
	}
	cs, err := kubernetes.NewForConfig(rc)
	if err != nil {
		log.Error("resolved scope not armed: no Kubernetes client", "err", err)
		return
	}
	gw.SetResolvedScope(cs, cfg.Namespace, cfg.ResolvedScopeConfigMap)
	gw.SetScopeClusters(cfg.ScopeClustersConfigMap)
	log.Info("resolved scope armed", "configmap", cfg.ResolvedScopeConfigMap)
}

// armScheduleCheck starts the AgentSchedule watch the schedule check reads
// (Config.ScheduleCheck), on every replica, so a new leader's cache is
// already warm. With the check on and no watch (no in-cluster config, no
// client), every schedule submission is answered unavailable: the check
// fails closed, never open.
func armScheduleCheck(ctx context.Context, cfg *gateway.Config, gw *gateway.Gateway, log *slog.Logger) {
	if !cfg.ScheduleCheck {
		return
	}
	rc, err := gateway.InClusterRESTConfig()
	if err != nil {
		log.Error("schedule check has no watch: no in-cluster config; schedule submissions are answered unavailable", "err", err)
		return
	}
	dc, err := dynamic.NewForConfig(rc)
	if err != nil {
		log.Error("schedule check has no watch: no Kubernetes client; schedule submissions are answered unavailable", "err", err)
		return
	}
	gw.SetScheduleSource(ctx, dc, cfg.Namespace)
	log.Info("schedule check armed", "namespace", cfg.Namespace)
}

// armHomeLearn lets a Slack or Google Chat backend learn its home channel
// from the first admitted mention outside a direct message and record it
// (gateway/home_channel.go), when the operator armed it for that backend
// (Config.HomeLearnArmedFor), and points the notify route at the home channel
// the operator projects into this pod as a file. The record client is the
// pod's own ServiceAccount, whose Role reaches that one ConfigMap; one that
// cannot be built leaves the learn off and chat ingress untouched.
func armHomeLearn(cfg *gateway.Config, name string, backend gateway.Adapter, notifier *gateway.Notifier, log *slog.Logger) {
	learner, ok := backend.(gateway.HomeLearner)
	if !ok || !cfg.HomeLearnArmedFor(name) {
		return
	}
	rc, err := gateway.InClusterRESTConfig()
	if err != nil {
		log.Error("home channel learn not armed: no in-cluster config", "backend", name, "err", err)
		return
	}
	cs, err := kubernetes.NewForConfig(rc)
	if err != nil {
		log.Error("home channel learn not armed: no Kubernetes client", "backend", name, "err", err)
		return
	}
	learner.SetHomeLearner(cs, cfg.Namespace, cfg.HomeChannelRecord, cfg.SelfImage, gateway.HomeFileDir)
	if notifier != nil {
		notifier.SetHomeSource(learner.LearnedHome)
		notifier.SetHomeVerifier(learner.VerifyHomeForPost)
	}
	log.Info("home channel learn armed", "backend", name, "record", cfg.HomeChannelRecord, "file", gateway.HomeFileDir)
}

// runNotifier runs a chat.notify route until ctx ends, and returns the stop
// the caller defers. Run retries a failed bind and stops the route when its
// context ends. The deferred stop runs before client.Close (defers are
// LIFO), so every request the route accepted is answered on an open
// connection.
func runNotifier(ctx context.Context, n *gateway.Notifier, client *lib.Client) func() {
	notifyCtx, cancel := context.WithCancel(ctx)
	done := make(chan struct{})
	go func() {
		defer close(done)
		n.Run(notifyCtx, client)
	}()
	return func() {
		cancel()
		<-done
	}
}

// startAuditExporter starts the opt-in TASKS audit stdout exporter goroutine
// and returns a stop func that cancels it and waits for clean shutdown.
func startAuditExporter(ctx context.Context, source auditexport.JetStreamSource, cfg *gateway.Config, out io.Writer, log *slog.Logger) (func(), error) {
	exp, err := auditexport.New(source, auditexport.Config{
		Durable: cfg.AuditDurable,
		Writer:  out,
		Logger:  log,
	})
	if err != nil {
		return nil, err
	}
	auditCtx, cancel := context.WithCancel(ctx)
	done := make(chan struct{})
	go func() {
		defer close(done)
		if err := exp.Run(auditCtx); err != nil && auditCtx.Err() == nil {
			log.Error(auditExporterStoppedAlert, "durable", cfg.AuditDurable, "err", err)
		}
	}()
	return func() {
		cancel()
		<-done
	}, nil
}

// serve is realMain's last step: the metrics listener beside the gateway,
// then the gateway until ctx is done. run is the gateway's work (lead, or the
// election that runs it) and readiness is gw.Readiness; they are parameters so
// a test can reach this step without a bus and see that a metrics listener
// which cannot start leaves its ALERT line and does not stop the gateway.
func serve(ctx context.Context, cfg *gateway.Config, metrics *gateway.Metrics, readiness func() (bool, string), log *slog.Logger, run func(context.Context) error) error {
	startMetricsListener(ctx, cfg, metrics, readiness, log)
	if err := run(ctx); err != nil && ctx.Err() == nil {
		if errors.Is(err, gateway.ErrTermBusLost) {
			// A restart that kubectl describe can explain: the kubelet shows
			// the termination message as the last state's message.
			msg := "ErrTermBusLost: " + err.Error() + "; the lease is released and the restarted container stands by"
			log.Error("gateway exited: the bus was down mid-term (ErrTermBusLost)", "err", err)
			_ = os.WriteFile(terminationLogPath, []byte(msg), terminationLogMode)
			return err
		}
		log.Error("gateway exited", "err", err)
		return err
	}
	return nil
}

// startMetricsListener serves the counters on A2A_METRICS_PORT when it is
// set, on a goroutine of its own. Never fatal, the broker's rule for its own
// listener: a port that will not bind costs the gateway its metrics and its
// readiness (/readyz is served there too), not the conversations it exists
// to carry, and the ALERT line is the signal.
func startMetricsListener(ctx context.Context, cfg *gateway.Config, metrics *gateway.Metrics, readiness func() (bool, string), log *slog.Logger) {
	if cfg.MetricsPort == 0 {
		log.Info("metrics listener disabled: A2A_METRICS_PORT is unset")
		return
	}
	srv, err := gateway.NewMetricsServer(cfg.MetricsPort, metrics, log)
	if err != nil {
		log.Error(metricsUnavailableAlert, "err", err)
		return
	}
	srv.SetReadiness(readiness)
	go func() {
		if err := srv.Run(ctx); err != nil {
			log.Error(metricsUnavailableAlert, "err", err)
		}
	}()
}

// newInjectDoor builds the inject door from the config, armed for intent
// "confirm" only when A2A_INJECT_CONFIRM is set (Config.InjectConfirm). It is
// realMain's one route to the door, split out so the wiring is testable.
func newInjectDoor(cfg *gateway.Config, log *slog.Logger) (*gateway.InjectAdapter, error) {
	door, err := gateway.NewInjectAdapter(cfg.InjectListen, cfg.InjectToken, cfg.FirstEventGrace, log)
	if err != nil {
		return nil, err
	}
	if cfg.InjectConfirm {
		door.AllowConfirm()
	}
	return door, nil
}

// logSessionHarnessRefused says, at error level, that A2A_SESSION_HARNESS
// named a harness this gateway doesn't spawn sessions for and that session
// pods run the default harness instead. It is the gateway's half of making
// that fallback loud (the operator's is the SessionHarness condition).
func logSessionHarnessRefused(log *slog.Logger, cfg *gateway.Config) {
	if cfg.SessionHarnessRefused == "" {
		return
	}
	log.Error("A2A_SESSION_HARNESS names a harness this gateway doesn't spawn sessions for; session pods run the default harness (core-agent)",
		"harness", cfg.SessionHarnessRefused)
}
