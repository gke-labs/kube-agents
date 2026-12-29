package workeradapter

// The profile worker: a pod of an AgentProfile's (profile, tier) pool, which
// takes its tasks from the dispatcher rather than from a stream (#3655,
// contract addendum 5). It connects as its pod, listens on its own dispatch
// subject, and runs one task at a time through the same execute path a
// session pod uses; only how a task arrives differs.
//
// The hand-off: the dispatcher offers a task, the worker accepts or
// declines, and an accept is answered with confirm (start) or abandon
// (drop). The worker renews the task's lease from acceptance until it has
// published the terminal, then once more with Final. On an abandon the
// dispatcher writes the terminal itself, so the worker stops the harness and
// publishes nothing more.

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"log/slog"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync/atomic"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/persona"
	"github.com/gke-labs/kube-agents/a2a/lib/persona/render"
	"github.com/gke-labs/kube-agents/a2a/taskcred"
)

// EnvProfileRestartAfterTask set to profileRestartAfterTaskOn turns on
// ProfileWorkerConfig.RestartAfterTask: the worker ends after each task that
// reached its start, and the kubelet starts its container again. The operator
// renders it on the warm pool of a profile with the mark (spec.targetShape:
// namespace), under the same name (k8s-operator's
// profileWorkerRestartAfterTaskEnv). Any other value, and no value, is off
// (ProfileRestartAfterTask).
const (
	EnvProfileRestartAfterTask = "A2A_PROFILE_RESTART_AFTER_TASK"
	profileRestartAfterTaskOn  = "true"
)

// finalRenewalRetryPause is the pause between two tries to flush a final
// renewal that the first flush did not send (flushFinalRenewal).
const finalRenewalRetryPause = 250 * time.Millisecond

// ProfileRestartAfterTask reads EnvProfileRestartAfterTask through getenv:
// whether the worker ends after each task that reached its start
// (ProfileWorkerConfig.RestartAfterTask). Only the value the operator renders
// is on.
func ProfileRestartAfterTask(getenv func(string) string) bool {
	return getenv(EnvProfileRestartAfterTask) == profileRestartAfterTaskOn
}

// ProfileWorkerConfig is what a profile worker needs beyond Config, which
// must be a profile executor (ProfileExecutor, a pod name and the bus token).
type ProfileWorkerConfig struct {
	// Tier is the tier this pod's pool serves; with the profile and the pod
	// it names the dispatch subject.
	Tier string
	// OneShot ends the worker after its first task: after the final renewal,
	// after an abandon, or when no confirm arrives in time. A Job's pod runs
	// this way (PR 6); a warm pool's pods don't.
	OneShot bool
	// RestartAfterTask ends the worker, with no error, after each task that
	// reached its start (its confirm came in time, and start ran for it):
	// after the after-task reset and, for a task that owes a final renewal,
	// after a flush of that renewal passed or the task's lease is over. The
	// worker of a warm pool runs this way when the operator sets
	// EnvProfileRestartAfterTask: the kubelet then starts the container
	// again (the pool's restartPolicy is Always). The worker empties
	// ResetPaths after the task and again at its start, and each process of
	// the container ends with the container. The worker does not end for a
	// task that did not reach its start (an abandon before the confirm, no
	// confirm in time, a confirm too late to run). The worker says so in
	// each answer to an offer (lib.DispatchAccept.RestartsAfterTask). It is
	// not OneShot: a script still runs only in Job mode.
	RestartAfterTask bool
	// ReadyAddr is the pod-local address the readiness endpoint listens on.
	// /readyz answers 200 only once the dispatch subscription is live, so
	// the dispatcher, which offers only to Ready pods, never offers into a
	// worker that isn't listening yet. Empty disables the listener.
	ReadyAddr string
	// PersonaDir is the profile's persona, mounted read-only (/persona,
	// #3662). It is loaded once, at start, for the profile's tool grant and
	// MCP servers; the harness reads its own sealed rendering. Empty runs the
	// harness as configured, which only tests do.
	PersonaDir string
	// RequirePersonaIntegrity refuses a persona that carries no build-time
	// content manifest (lib.EnvPersonaIntegrity). A manifest that is
	// present is checked either way.
	RequirePersonaIntegrity bool
	// HarnessPersonaDir is the persona as the harness reads it, rendered by
	// the operator's init container (/var/lib/agent-persona for core-agent):
	// the paths the persona's text points the model at. Empty when the
	// harness reads none.
	HarnessPersonaDir string
	// Harness is the persona adapter to render with (persona.CoreAgent).
	Harness persona.Harness
	// Workdir is the harness's working directory, the workspace a
	// core-agent grant's file tools are confined to. A persona that grants
	// the shell lifts that scope for its read tools (the shell reads
	// anywhere it can reach anyway), and grants no file write.
	Workdir string
	// Relay is how the rendered persona's MCP servers reach the broker's
	// relay (ProfileRelay, #5495). Empty refuses a persona that declares a
	// broker server.
	Relay persona.Relay
	// MCPServersOff are the broker MCP servers that are off for this
	// profile (lib.EnvProfileMCPServersOff). A persona server with such a
	// broker loses its tools entries before the render, so the adapter
	// drops it and no bridge starts for it.
	MCPServersOff []string
	// TaskTokenFile is where the confirm's proxy token is written for the
	// task's lifetime (CREDENTIAL_PROXY_TASK_TOKEN_FILE, a tmpfs emptyDir),
	// for the kubectl and gcloud shims to send to the broker. Empty skips it.
	TaskTokenFile string
	// ResetPaths are the writable directories the harness can reach that
	// outlive a task on a warm pod (its working directory, $HOME, /tmp, the
	// config root, the token directory). Their contents are removed after
	// every task, before the outcome is reported, so one task's files never
	// reach the next. The operator names them (lib.EnvProfileResetPaths);
	// the worker never guesses, so it can't empty a directory it wasn't
	// given.
	ResetPaths []string
	// TaskSigningKeys is the install's task-signing public keys
	// (A2A_TASK_SIGNING_PUBLIC_KEYS), rendered into a profile's Job template:
	// what a script-run task's credential is verified against (#5622).
	// Without them no script runs.
	TaskSigningKeys string
	// KubeProxy is the pod's kube-proxy, when its environment names one
	// (kubeproxy.go): the worker then stands a loopback proxy in front of it
	// and points each task's kubectl there. Without one, nothing starts and
	// kubectl goes to the broker as before.
	KubeProxy KubeProxyLoopbackConfig
	// kubeProxyTaskEndHook, when set, runs as each task's end at the
	// loopback begins. Tests use it to see what has been reported by then.
	kubeProxyTaskEndHook func(task string)
	// scriptCheck replaces the image's script-file check in tests.
	scriptCheck scriptFileCheck
	// resetTimeout replaces resetTimeout in tests.
	resetTimeout time.Duration
	// resetHook, when set, runs at the start of each reset, inside its
	// bound. Tests use it to hold a reset open.
	resetHook func(phase string)
	// readyListener, when set, is a listener already bound to ReadyAddr,
	// which serveReadiness uses instead of binding one. Tests set it, so no
	// other process can take the port between choosing it and listening.
	readyListener net.Listener
	// deadlineMargin is how long before the offer's deadline the harness is
	// stopped, so the worker's own deadline-exceeded terminal and its final
	// renewal reach the bus before the dispatcher's abandon. Zero is
	// defaultDeadlineMargin.
	deadlineMargin time.Duration
}

// defaultDeadlineMargin is added to the harness's kill grace: the worker's
// deadline has to leave room for the harness to be stopped and its terminal
// and final renewal sent before the dispatcher's own deadline.
const defaultDeadlineMargin = 5 * time.Second

// resetTimeout bounds one reset of the workspace, so a huge leftover tree
// fails the worker (and restarts it) rather than hanging it past its probes.
const resetTimeout = 30 * time.Second

// declineBusy is the reason a worker gives for an offer while it holds a
// task. The dispatcher tracks busy pods itself, so this is the race where
// its view lagged.
const declineBusy = "busy: this pod already holds a task"

// errNoTaskCredential ends a task whose confirm carries no task credential.
// The pod connection holds no grant on a task subject (#3889), so the task's
// events and input have no connection to go on.
var errNoTaskCredential = errors.New("the confirm carries no task credential, and a task runs on a task connection only")

// RunProfileWorker serves dispatched tasks until ctx ends or, with OneShot,
// after the first, or, with RestartAfterTask, after the first that reached
// its start. A SIGTERM during a task is the eviction path execute already
// has: the task fails as worker-evicted and the final renewal goes out.
func RunProfileWorker(ctx context.Context, cfg Config, pw ProfileWorkerConfig) error {
	cfg.applyDefaults()
	switch {
	case !cfg.ProfileExecutor:
		return fmt.Errorf("a profile worker needs %s", lib.EnvProfileExecutor)
	case cfg.PodName == "" || cfg.BusTokenFile == "":
		return fmt.Errorf("a profile worker connects as its pod: %s and the bus token file are required", lib.EnvPodName)
	case !lib.ValidSubjectToken(cfg.Profile) || !lib.ValidSubjectToken(pw.Tier) || !lib.ValidSubjectToken(cfg.PodName):
		return fmt.Errorf("profile %q, tier %q and pod %q must each be one subject token", cfg.Profile, pw.Tier, cfg.PodName)
	}
	if err := cfg.validate(); err != nil {
		return err
	}
	// A worker pod serves one profile at one tier: the worker's logger has
	// both from here, so each line of the worker and of its tasks carries
	// them, and no line passes them again.
	cfg.Logger = cfg.Logger.With(lib.LogKeyProfile, cfg.Profile, lib.LogKeyTier, pw.Tier)
	if pw.deadlineMargin <= 0 {
		pw.deadlineMargin = cfg.KillGrace + defaultDeadlineMargin
	}
	// Before the bus: a kube-proxy the pod names but can't be reached
	// through stops the worker before it can be offered a task.
	pw.KubeProxy.ActiveSkillFile = strings.TrimSpace(pw.KubeProxy.ActiveSkillFile)
	if pw.KubeProxy.ActiveSkillFile == "" {
		pw.KubeProxy.ActiveSkillFile = ActiveSkillPathForTokenFile(pw.TaskTokenFile)
	}
	kubeProxy, err := startKubeProxyLoopback(pw.KubeProxy, cfg.Logger)
	if err != nil {
		return err
	}
	if kubeProxy != nil {
		kubeProxy.taskEndHook = pw.kubeProxyTaskEndHook
		defer func() { _ = kubeProxy.Close() }()
	}
	b, closeBus, err := dialBus(ctx, cfg)
	if err != nil {
		return err
	}
	defer closeBus()

	w := &profileWorker{cfg: cfg, pw: pw, b: b, msgs: make(chan *nats.Msg, 16), kubeProxy: kubeProxy}
	// Before anything can be offered: whatever a previous process in this
	// container left (it died mid-task, or its reset failed) goes first.
	if err := w.resetWorkspace(cfg.Logger, "startup"); err != nil {
		return err
	}
	if pw.PersonaDir != "" {
		if w.persona, w.skills, err = renderPersona(pw, cfg.Logger); err != nil {
			return err
		}
		logPersonaWarnings(cfg.Logger, w.persona)
	}
	// core-agent takes its tool grant in each turn's envelope, from the
	// driver: the persona's replaces the empty grant a profile pod's driver
	// starts with (every tool refused), or the worker stops here. Without a persona there is no
	// profile grant to give it.
	if pw.Harness == persona.CoreAgent {
		if w.persona == nil {
			return fmt.Errorf("a core-agent profile worker needs a persona for its tool grant")
		}
		if w.cfg.Driver, err = coreAgentProfileDriver(w.cfg.driver(), *w.persona, pw.Workdir); err != nil {
			return fmt.Errorf("the persona's core-agent tool grant: %w", err)
		}
	}
	sub, err := b.nc.ChanSubscribe(lib.DispatchSubject(cfg.Profile, pw.Tier, cfg.PodName), w.msgs)
	if err != nil {
		return fmt.Errorf("subscribe to the dispatch subject: %w", err)
	}
	defer func() { _ = sub.Unsubscribe() }()
	// The server has the subscription once a flush round-trips; only then
	// can an offer reach this pod.
	flushCtx, cancelFlush := context.WithTimeout(ctx, 10*time.Second)
	defer cancelFlush()
	if err := b.nc.FlushWithContext(flushCtx); err != nil {
		return fmt.Errorf("flush the dispatch subscription: %w", err)
	}
	if pw.ReadyAddr != "" {
		stop, err := w.serveReadiness(pw.ReadyAddr, pw.readyListener)
		if err != nil {
			return err
		}
		defer stop()
	}
	w.ready.Store(true)
	cfg.Logger.Info("profile worker listening", "pod", cfg.PodName, "oneShot", pw.OneShot, "restartAfterTask", pw.RestartAfterTask)
	return w.loop(ctx)
}

type profileWorker struct {
	cfg   Config
	pw    ProfileWorkerConfig
	b     *busConns
	msgs  chan *nats.Msg
	ready atomic.Bool
	// persona is the persona as rendered for the harness, or nil.
	persona *persona.Output
	// skills are the names of the persona's skills, for the per-tool log
	// line's skill key (toollog.go).
	skills []string
	// kubeProxy is the loopback in front of the pod's kube-proxy, nil when
	// the pod names none.
	kubeProxy *KubeProxyLoopback
}

// renderPersona loads the profile's persona and renders it for the harness,
// and also returns the names of the persona's skills.
// It runs once: the persona is the image's and doesn't change under a
// running pod, and a persona that doesn't load stops the worker before it
// takes a task. That includes a persona whose files don't match its
// build-time content manifest, and, under RequirePersonaIntegrity, one with
// no manifest. Which of verified or unverified it loaded as is logged, when
// log is set. A server whose broker is off for the profile (pw.MCPServersOff)
// is left out before the render. The delegate tool isn't rendered: a
// core-agent turn gets it from the delegate server (Config.DelegateMCP).
func renderPersona(pw ProfileWorkerConfig, log *slog.Logger) (*persona.Output, []string, error) {
	// The persona loads, and its files are checked, before the harness is
	// looked at: the check is the same for every harness, and a persona that
	// differs from its build is refused as that, whichever driver the
	// profile runs.
	p, err := persona.LoadWithOptions(pw.PersonaDir, persona.Options{RequireIntegrity: pw.RequirePersonaIntegrity})
	if err != nil {
		return nil, nil, fmt.Errorf("the persona at %s: %w", pw.PersonaDir, err)
	}
	adapter, err := render.For(pw.Harness)
	if err != nil {
		return nil, nil, err
	}
	// Logged once the persona is one this harness can use, so a refused
	// harness doesn't follow a success line.
	if log != nil {
		logPersonaIntegrity(log, pw.PersonaDir, p)
		logPersonaIgnoredOptional(log, pw.PersonaDir, p)
	}
	for _, name := range withoutServersOff(p, pw.MCPServersOff) {
		if log != nil {
			log.Info("persona MCP server left out: its broker server is off for this profile", "server", name, "broker", p.MCP.Servers[name].Broker)
		}
	}
	out, err := adapter.Render(p, persona.Target{Relay: pw.Relay})
	if err != nil {
		return nil, nil, fmt.Errorf("rendering the persona: %w", err)
	}
	if err := render.CheckOutput(out); err != nil {
		return nil, nil, err
	}
	if p.Manifest.Answer != nil {
		out.AnswerOpensWith = slices.Clone(p.Manifest.Answer.OpensWith)
	}
	skills := make([]string, 0, len(p.Skills))
	for _, s := range p.Skills {
		skills = append(skills, s.Name)
	}
	return &out, skills, nil
}

// withoutServersOff takes out of p's tools every entry of a server whose
// broker is in off, and returns the names of those servers. The adapter
// renders no server that nothing grants, and the grant refuses a tools entry
// with no rendered server, so the entries go before the render.
func withoutServersOff(p *persona.Persona, off []string) []string {
	var names []string
	for _, name := range p.SortedServers() {
		if slices.Contains(off, p.MCP.Servers[name].Broker) {
			names = append(names, name)
		}
	}
	if len(names) == 0 {
		return nil
	}
	p.Manifest.Tools = slices.DeleteFunc(p.Manifest.Tools, func(t string) bool {
		server, _, _ := strings.Cut(t, ".")
		return slices.Contains(names, server)
	})
	return names
}

// logPersonaIntegrity says whether the persona's files were checked against
// its build-time manifest. Unverified is a warning: the persona loaded, but
// nothing showed its files are the ones its build produced.
func logPersonaIntegrity(log *slog.Logger, dir string, p *persona.Persona) {
	if p.Integrity == persona.IntegrityVerified {
		log.Info("persona files match their build-time manifest", "dir", dir, "files", p.IntegrityFiles)
		return
	}
	log.Warn("persona integrity unverified: it carries no build-time manifest", "dir", dir, "manifest", persona.IntegrityManifestFile)
}

// logPersonaIgnoredOptional logs the persona's optional fields this worker
// doesn't act on (#9071), naming each, so a persona ahead of its worker, or a
// rollback that drops a field's effect, shows in the worker's log. Nothing is
// logged when there are none.
func logPersonaIgnoredOptional(log *slog.Logger, dir string, p *persona.Persona) {
	if len(p.IgnoredOptional) == 0 {
		return
	}
	log.Warn("persona optional fields ignored: this worker doesn't act on them", "dir", dir, "fields", strings.Join(p.IgnoredOptional, ", "))
}

// ParsePersonaIntegrity reads lib.EnvPersonaIntegrity: empty is false,
// lib.PersonaIntegrityRequired is true, and anything else is an error, so
// a misspelt value stops the worker rather than leave the check off.
func ParsePersonaIntegrity(v string) (bool, error) {
	switch v {
	case "":
		return false, nil
	case lib.PersonaIntegrityRequired:
		return true, nil
	}
	return false, fmt.Errorf("%s=%q: the only value is %q", lib.EnvPersonaIntegrity, v, lib.PersonaIntegrityRequired)
}

// logPersonaWarnings logs what rendering left out of the persona: a broker
// MCP server with no relay target yet, a skill script without a shell
// grant, a server with no tools entry. The render reports them and doesn't
// log, and without this the pod's log would say nothing about a server
// that never appears.
func logPersonaWarnings(log *slog.Logger, out *persona.Output) {
	if out == nil {
		return
	}
	for _, w := range out.Warnings {
		log.Warn("persona render left something out", "warning", w)
	}
}

// held is the task the worker has accepted: pending until the confirm, then
// running.
type held struct {
	offer   lib.DispatchMessage
	origin  *lib.Envelope
	running bool
	// log is the task's logger (tasklog.go): the worker's, with the task
	// keys of the offer and its envelope. Each line of the worker for the
	// held task is on it.
	log *slog.Logger
	// stopRenew ends the renewal loop; renewDone closes when it has.
	stopRenew context.CancelFunc
	renewDone chan struct{}
	// releaseRedial ends the task's hold on the pod connection's redial. The
	// loop calls it when it releases the task, after the final renewal and
	// any flush of it, not when the renewal loop stops.
	releaseRedial func()
	// abandon reaches the running task's supervise loop.
	abandon chan string
	// taskCredential and proxyToken are the confirm's task credentials, when
	// the dispatcher holds a task-signing key (addendum 8).
	taskCredential, proxyToken string
	// proxyTokens is a batch script child's per-member cluster credentials
	// (batch.go), in place of proxyToken.
	proxyTokens []lib.DispatchProxyToken
	// script is the confirm's helper script for a script-run task (#5622),
	// nil for a model task.
	script *lib.DispatchScript
	// done carries the task's outcome once execute returns.
	done chan turnOutcome
}

func (w *profileWorker) loop(ctx context.Context) error {
	log := w.cfg.Logger
	var (
		cur         *held
		acceptTimer <-chan time.Time
		taskDone    <-chan turnOutcome
		// resetDone carries the after-task reset's result. While it runs
		// the task is still held, so an offer is declined as busy.
		resetDone <-chan error
		finished  turnOutcome
	)
	// release ends the held task's renewals and forgets it. It reports
	// whether the worker is done (OneShot).
	release := func() bool {
		if cur != nil {
			cur.stopRenew()
			<-cur.renewDone
			cur.endRedialHold()
		}
		cur, acceptTimer, taskDone, resetDone = nil, nil, nil, nil
		return w.pw.OneShot
	}
	for {
		select {
		case <-ctx.Done():
			if resetDone != nil {
				// The task is finished; its reset is bounded by
				// resetTimeout, and a restart would rerun it anyway.
				<-resetDone
			} else if cur != nil && cur.running {
				// An abandon for this task that's already here goes to it
				// first: the dispatcher writes that terminal, and the
				// eviction mustn't write another.
				w.forwardPendingAbandon(cur)
				// execute sees the same ctx and publishes worker-evicted
				// (or, abandoned, nothing); wait for it so the final
				// renewal still goes out when it's owed.
				out := <-taskDone
				_ = w.finish(cur, out)
			}
			if cur != nil {
				release()
			}
			return nil

		case <-acceptTimer:
			cur.log.Warn("no confirm or abandon within the accept window; dropping the task")
			if release() {
				return nil
			}

		case out := <-taskDone:
			// RestartAfterTask: the worker ends after this task, and a final
			// renewal that its flush did not send would end with the bus
			// client's buffer. So after the reset the worker flushes again,
			// until a flush passes or the task's lease time is over: the
			// dispatcher counts that time from the last renewal it got, which
			// is before now.
			var flushUntil time.Time
			leaseEnd := time.Now().Add(time.Duration(cur.offer.LeaseSeconds) * time.Second)
			if err := w.finish(cur, out); err != nil && w.pw.RestartAfterTask {
				flushUntil = leaseEnd
			}
			// The workspace is emptied after the terminal and the final
			// renewal are out, so the reset never eats into the deadline
			// margin, and before the task is released, so no offer is
			// taken until it's done. It runs beside the loop, which keeps
			// answering offers (busy) meanwhile.
			taskDone, finished = nil, out
			rd := make(chan error, 1)
			go func(log *slog.Logger) {
				err := w.resetWorkspace(log, "after-task")
				if !flushUntil.IsZero() {
					w.flushFinalRenewal(ctx, log, flushUntil)
				}
				rd <- err
			}(cur.log)
			resetDone = rd

		case resetErr := <-resetDone:
			out := finished
			oneShot := release()
			// A pod that can't run a harness, or whose workspace couldn't be
			// emptied, ends rather than taking another task: the kubelet
			// restarts it (and the startup reset runs again).
			if resetErr != nil {
				return resetErr
			}
			if out.podBroken {
				return fmt.Errorf("this pod can't run a harness (%v); ending so it restarts", out.err)
			}
			// RestartAfterTask: this task reached its start, so the worker
			// ends here, after its final renewal and its reset, and the
			// kubelet starts the container again.
			if oneShot || w.pw.RestartAfterTask {
				return nil
			}

		case msg := <-w.msgs:
			var m lib.DispatchMessage
			if err := json.Unmarshal(msg.Data, &m); err != nil {
				log.Warn("an unreadable dispatch message; ignoring it", "err", err)
				continue
			}
			if err := m.Validate(); err != nil {
				log.Warn("a malformed dispatch message; ignoring it", "err", err)
				continue
			}
			switch m.Type {
			case lib.DispatchOffer:
				if cur != nil {
					w.answer(withTaskKey(log, m.TaskID), m.TaskID, false, declineBusy)
					continue
				}

				origin, why := w.admitOffer(m)
				if why != "" {
					declined := withTaskKey(log, m.TaskID)
					declined.Warn("declining an offer", "reason", why)
					w.answer(declined, m.TaskID, false, why)
					continue
				}
				cur = w.hold(ctx, m, origin)
				w.answer(cur.log, m.TaskID, true, "")
				acceptTimer = time.After(time.Duration(m.AcceptSeconds) * time.Second)

			case lib.DispatchConfirm:
				if cur == nil || cur.running || cur.offer.TaskID != m.TaskID {
					log.Warn("a confirm for a task this pod isn't waiting on; ignoring it", lib.LogKeyTask, m.TaskID)
					continue
				}
				if time.Until(cur.offer.Deadline) <= w.pw.deadlineMargin {
					// Too late to run anything inside the deadline. Dropping
					// it lets the lease lapse; starting would spend a turn
					// on a harness killed at once.
					cur.log.Warn("confirmed past the point the task could finish in time; dropping it")
					if release() {
						return nil
					}
					continue
				}
				cur.running, acceptTimer = true, nil
				cur.taskCredential, cur.proxyToken, cur.proxyTokens, cur.script = m.TaskCredential, m.ProxyToken, m.ProxyTokens, m.Script
				taskDone = w.start(ctx, cur)

			case lib.DispatchAbandon:
				if cur == nil || cur.offer.TaskID != m.TaskID {
					continue
				}
				cur.log.Info("the dispatcher abandoned the task", "reason", m.Reason)
				if !cur.running {
					if release() {
						return nil
					}
					continue
				}
				// The dispatcher writes this task's terminal. Pass the abandon
				// to the task, which stops its harness and returns without
				// one, and go back to the loop: the taskDone arm finishes and
				// releases it (finish sends nothing for an abandoned task, and
				// the final renewal if the task finished first). Meanwhile an
				// offer is declined as busy rather than left waiting out the
				// drain.
				select {
				case cur.abandon <- m.Reason:
				default:
				}
			}
		}
	}
}

// forwardPendingAbandon passes the held task an abandon that's already in
// the worker's queue, without waiting for more. The loop's select can take a
// SIGTERM before a message that arrived beside it.
func (w *profileWorker) forwardPendingAbandon(cur *held) {
	for {
		select {
		case msg := <-w.msgs:
			var m lib.DispatchMessage
			if json.Unmarshal(msg.Data, &m) != nil || m.Type != lib.DispatchAbandon || m.TaskID != cur.offer.TaskID {
				continue
			}
			select {
			case cur.abandon <- m.Reason:
			default:
			}
		default:
			return
		}
	}
}

// admitOffer reads the offer's submission and checks it is the task the
// offer names, for this profile. It returns the reason to decline, or "".
func (w *profileWorker) admitOffer(m lib.DispatchMessage) (*lib.Envelope, string) {
	origin, err := lib.ParseEnvelope(m.Envelope)
	switch {
	case err != nil:
		return nil, "unreadable: the offer's envelope does not parse"
	case origin.TaskID != m.TaskID:
		return nil, fmt.Sprintf("mismatch: the envelope is for task %q, the offer for %q", origin.TaskID, m.TaskID)
	case origin.To == nil || origin.To.Session != w.cfg.Profile:
		return nil, "mismatch: the envelope is not addressed to this pod's profile"
	case time.Until(m.Deadline) <= w.pw.deadlineMargin:
		return nil, "expired: the offer's deadline has passed"
	}
	return origin, ""
}

// answer tells the dispatcher whether the pod takes the offer. log has the
// task id: the task's logger for an accept, the worker's for a decline.
func (w *profileWorker) answer(log *slog.Logger, task string, accepted bool, reason string) {
	a := lib.DispatchAccept{TaskID: task, Accepted: accepted, Reason: reason, RestartsAfterTask: w.pw.RestartAfterTask}
	if err := w.publish(lib.DispatchAcceptSubject(w.cfg.Profile, w.pw.Tier, w.cfg.PodName), a); err != nil {
		log.Warn("could not answer an offer", "accepted", accepted, "err", err)
	}
}

// hold takes the offered task and starts renewing its lease, which the
// contract runs from acceptance. Until the loop releases the task, after its
// final renewal and any flush of it, the raw connection the renewals go out
// on redials on today's delay rather than backing off to the longer cap a
// lasting refusal earns: the lease lapses after a gap in renewals as long as
// the lease, and the dispatcher doesn't run a task whose lease lapsed again.
func (w *profileWorker) hold(ctx context.Context, m lib.DispatchMessage, origin *lib.Envelope) *held {
	renewCtx, stop := context.WithCancel(ctx)
	h := &held{offer: m, origin: origin, log: withEnvelopeKeys(withTaskKey(w.cfg.Logger, m.TaskID), origin),
		stopRenew: stop, renewDone: make(chan struct{}), abandon: make(chan string, 1)}
	if w.b != nil {
		h.releaseRedial = w.b.redial.Hold()
	}
	go func() {
		defer close(h.renewDone)
		t := time.NewTicker(time.Duration(m.RenewSeconds) * time.Second)
		defer t.Stop()
		for {
			select {
			case <-renewCtx.Done():
				return
			case <-t.C:
				w.renew(h, false, "")
			}
		}
	}()
	return h
}

// endRedialHold ends the task's hold on the pod connection's redial; a
// second call does nothing.
func (h *held) endRedialHold() {
	if h.releaseRedial != nil {
		h.releaseRedial()
	}
}

// renew sends a renewal of the held task; a final one carries the terminal
// state the worker published (LeaseRenewal.State), "" on every other.
func (w *profileWorker) renew(h *held, final bool, state lib.TaskState) {
	if err := w.publish(lib.DispatchLeaseSubject(w.cfg.Profile, w.pw.Tier, w.cfg.PodName), lib.LeaseRenewal{TaskID: h.offer.TaskID, Final: final, State: state}); err != nil {
		h.log.Warn("lease renewal not sent", "final", final, "err", err)
	}
}

// toolLines is a task's per-tool log settings: the persona's skill names,
// and the roots a failed read's path is written under: the workspace first
// (what a relative path is read against), then the persona as the harness
// reads it and as it is mounted.
func (w *profileWorker) toolLines() *ToolLines {
	return &ToolLines{Skills: w.skills, PathRoots: []string{w.pw.Workdir, w.pw.HarnessPersonaDir, w.pw.PersonaDir}}
}

func (w *profileWorker) publish(subject string, v any) error {
	data, err := json.Marshal(v)
	if err != nil {
		return err
	}
	return w.b.nc.Publish(subject, data)
}

// start runs the confirmed task through execute and returns where its
// outcome arrives. The task's events and input go on a task connection that
// reaches only that task, which the confirm's task credential opens. A
// confirm with no credential (a dispatcher with no signing key) runs
// nothing: the pod connection reaches no task subject.
func (w *profileWorker) start(ctx context.Context, h *held) <-chan turnOutcome {
	cfg := w.cfg
	cfg.TaskID = h.offer.TaskID
	// The task's Config has the task's logger.
	cfg.Logger = h.log
	// A copy: this task's additions must not land in the worker's slice.
	cfg.HarnessEnv = append([]string(nil), w.cfg.HarnessEnv...)
	// A profile task's tool calls go on the worker's log (toollog.go).
	cfg.ToolLines = w.toolLines()
	cfg.VerbatimResults = verbatimFor(h.offer.Kind, w.cfg.VerbatimResults)
	h.done = make(chan turnOutcome, 1)
	if h.taskCredential == "" {
		// Fail closed, as for a refused task connection below: nothing
		// runs on the pod connection, renewals stop when the loop
		// releases the task, and the dispatcher fails it as lease-expired.
		cfg.Logger.Error("the confirm carries no task credential; not running the task")
		h.done <- turnOutcome{err: errNoTaskCredential}
		return h.done
	}
	cfg.TaskStem = lib.TaskConsumerStem(cfg.PodName, cfg.TaskID)
	bus, closeTaskBus, err := dialTaskBus(ctx, cfg, h.taskCredential)
	if err != nil {
		// Fail closed: nothing runs on the pod connection, renewals stop
		// when the loop releases the task, and the dispatcher fails it as
		// lease-expired.
		cfg.Logger.Error("the task connection was refused; not running the task", "err", err)
		h.done <- turnOutcome{err: err}
		return h.done
	}
	// The task connection carries the task's events and terminal, so while
	// its task runs it redials on today's delay too, as the pod connection
	// does while the task is held (NR-6). The hold ends with the connection.
	if bus.redial != nil {
		releaseTaskRedial, closeConns := bus.redial.Hold(), closeTaskBus
		closeTaskBus = func() {
			closeConns()
			releaseTaskRedial()
		}
	}
	var plan turnPlan
	// The persona's MCP servers go in each turn's envelope (core-agent
	// takes them in-process); its grant is the driver's (coreAgentProfileDriver).
	// The harness reads the persona itself, sealed by the operator's
	// persona-render init, so the worker writes no per-task copy of it.
	if w.persona != nil {
		cfg.PersonaMCP = w.persona.MCPServers
		cfg.AnswerOpensWith = w.persona.AnswerOpensWith
	}
	removeToken := w.writeTaskToken(h.proxyToken, cfg.Logger)
	// Cleared now and at the task's end, whatever the task is: no batch
	// file outlives its task, and none from an earlier one is read.
	removeBatch := w.clearBatchFiles()
	endKubeProxy := w.beginKubeProxyTask(&cfg, h)
	removeRefusals := w.makeWriteRefusalFile(&cfg)
	removeActiveSkill := w.makeActiveSkillFile(&cfg)
	// The worker stops short of the dispatcher's deadline, so its own
	// terminal and final renewal land first.
	cfg.TaskDeadline = time.Until(h.offer.Deadline) - w.pw.deadlineMargin
	if h.script == nil {
		// A credential, or the submission's own trigger, naming a script is
		// a script task's, whatever the confirm says: one never runs as a
		// model turn. Both are read unverified, which can only make the
		// worker refuse more, and an authority block that can't be read is
		// refused too.
		from, script, err := scriptMarker(h)
		targets, _ := taskTargets(h.origin)
		switch {
		case len(h.proxyTokens) > 0:
			plan.scriptRefusal = "the confirm carries a batch's per-member cluster credentials but no script, and only a script reads a batch"
			cfg.Logger.Warn("refusing a model turn for a confirm carrying per-member cluster credentials")
		case len(targets) > 0:
			// A batch's members are a script child's to read; a model turn
			// would read only the one cluster its credential names.
			plan.scriptRefusal = "the task names a batch's members, and only a script reads a batch"
			cfg.Logger.Warn("refusing a model turn for a task naming a batch's members")
		case err != nil:
			plan.scriptRefusal = "the submission's authority block can't be read (" + err.Error() + "), so the task may be a script's, and a script task never runs as a model turn"
			cfg.Logger.Warn("refusing a model turn for a task whose authority block can't be read", "err", err)
		case script != "":
			plan.scriptRefusal = fmt.Sprintf("the %s names script %q but the confirm carries none, and a script task never runs as a model turn", from, script)
			cfg.Logger.Warn("refusing a model turn for a script task", "script", script, "namedBy", from)
		}
	}
	if h.script != nil {
		plan.script, plan.scriptRefusal = w.prepareScript(h, cfg.TaskDeadline)
		if plan.scriptRefusal != "" {
			cfg.Logger.Warn("refusing the script-run task", "script", h.script.Name, "reason", plan.scriptRefusal)
		}
	}
	cfg.HarnessEnv = append(cfg.HarnessEnv, taskParameterEnv(h.origin, cfg.Logger)...)
	// The task's own cap on its model turns, below the worker's budget
	// (#8121), in this task's copy of the driver only.
	cfg.Driver = taskTurnBudget(cfg.driver(), taskMaxTurns(h.origin), cfg.Logger)
	// After the parameters, so that even a name they could spell can't stand
	// in for the trigger's (they can't: their prefix is PROFILE_TASK_).
	cfg.HarnessEnv = append(withoutTriggerEnv(cfg.HarnessEnv), taskTriggerEnv(h.origin, cfg.Logger)...)
	a := newTaskAdapter(cfg, bus)
	a.dispatched = true
	a.abandon = h.abandon
	go func() {
		// Follow-ups and cancels arrive on the task's own .in; the
		// submission isn't there (it's on PROFILE_SUBMITS), so the reader
		// opens at the subject's start.
		out := a.execute(ctx, h.origin, 0, plan)
		// Cleaned up before the outcome is reported, so the final renewal,
		// and with it the next task, never overlaps this task's token,
		// or connections to kube-proxy. The connections go first: a watch a
		// leftover process still holds ends here.
		endKubeProxy()
		removeToken()
		removeBatch()
		removeRefusals()
		removeActiveSkill()
		closeTaskBus()
		h.done <- out
	}()
	return h.done
}

// resetWorkspace empties each of the reset paths: everything inside goes,
// the directory itself stays (it's a mount). It runs before the worker first
// goes Ready, so a restarted container never takes a task over what the last
// process left, and after every task. It's bounded by resetTimeout. A reset
// that fails or runs over is returned, and the worker ends on it: the kubelet
// restarts the container, whose startup reset tries again, and a reset that
// keeps failing shows as a restart loop, never as a pod taking tasks. log is
// the worker's logger at startup and the task's logger after a task.
func (w *profileWorker) resetWorkspace(log *slog.Logger, phase string) error {
	if len(w.pw.ResetPaths) == 0 {
		return nil
	}
	done := make(chan error, 1)
	go func() {
		if w.pw.resetHook != nil {
			w.pw.resetHook(phase)
		}
		var errs []error
		for _, dir := range w.pw.ResetPaths {
			entries, err := os.ReadDir(dir)
			if err != nil {
				errs = append(errs, err)
				continue
			}
			for _, e := range entries {
				if err := removeAllWritable(filepath.Join(dir, e.Name())); err != nil {
					errs = append(errs, err)
				}
			}
		}
		done <- errors.Join(errs...)
	}()
	var err error
	select {
	case err = <-done:
	case <-time.After(w.resetTimeout()):
		err = fmt.Errorf("the reset took longer than %s", w.resetTimeout())
	}
	if err != nil {
		log.Error("workspace reset failed; the worker ends", "phase", phase, "paths", len(w.pw.ResetPaths), "err", err)
		return fmt.Errorf("workspace reset (%s): %w", phase, err)
	}
	log.Info("workspace reset", "phase", phase, "paths", len(w.pw.ResetPaths), "ok", true)
	return nil
}

func (w *profileWorker) resetTimeout() time.Duration {
	if w.pw.resetTimeout > 0 {
		return w.pw.resetTimeout
	}
	return resetTimeout
}

// removeAllWritable removes path and everything under it, first making
// directories writable again: a task can leave a directory without its write
// bit, and such a directory can't have its entries removed.
func removeAllWritable(path string) error {
	_ = filepath.WalkDir(path, func(p string, d fs.DirEntry, err error) error {
		if err == nil && d.IsDir() {
			_ = os.Chmod(p, 0o700) // #nosec G122 G302 -- gives the owner write back on the worker's own tree so it can be removed
		}
		return nil
	})
	return os.RemoveAll(path)
}

// writeTaskToken writes the proxy token where the shims read it, for the
// task's lifetime, and returns what removes it. A task with no token (no
// target and not a report credential, or no signing key) leaves no file, so the broker gives its calls
// no cluster. log is the task's logger.
func (w *profileWorker) writeTaskToken(token string, log *slog.Logger) func() {
	path := w.pw.TaskTokenFile
	if path == "" {
		return func() {}
	}
	_ = os.Remove(path)
	if token == "" {
		return func() {}
	}
	if err := os.WriteFile(path, []byte(token), 0o600); err != nil {
		log.Error("could not write the proxy token; the task's cluster calls will be refused", "path", path, "err", err)
		return func() {}
	}
	return func() { _ = os.Remove(path) }
}

// beginKubeProxyTask makes h the loopback's active task, with the cluster
// credential the confirm carried, and points the task's harness at the
// loopback in place of the pod's kube-proxy, with the task's target cluster
// as the context a bare kubectl reads. It returns what ends the task there.
// Without a loopback it does nothing, and for a batch neither: a batch's
// script reads through the credential proxy's shims, one member's token at
// a time (batch.go), and the loopback holds one cluster.
func (w *profileWorker) beginKubeProxyTask(cfg *Config, h *held) func() {
	if w.kubeProxy == nil || len(h.proxyTokens) > 0 {
		return func() {}
	}
	env := cfg.HarnessEnv
	if w.cfg.HarnessEnv == nil {
		// A nil HarnessEnv means the harness inherits this process's
		// environment; that is what the pod's kube-proxy is replaced in.
		env = append(os.Environ(), env...)
	}
	// One reading of the credential: the context the harness is given is
	// the one the loopback holds the task to.
	target, end := w.kubeProxy.BeginTask(cfg.Logger, cfg.TaskID, h.proxyToken)
	cfg.HarnessEnv = kubeProxyTaskEnv(env, w.kubeProxy.URL, target)
	return end
}

// makeWriteRefusalFile makes the task's write-refusal record file empty
// beside the task token, on the same tmpfs, names it to the broker client
// (EnvWriteRefusalFile, with the task in EnvWriteRefusalTask) and to the
// adapter (Config.WriteRefusalFile), and returns what removes it. The client
// appends to the file and never creates it, so a stale one from an earlier
// task is removed first. With the stop off or no token directory, or when
// the file can't be made, there is no file: the task runs, and is never
// stopped at a refusal (refusal.go says why that is safe).
func (w *profileWorker) makeWriteRefusalFile(cfg *Config) func() {
	if !cfg.StopOnWriteRefusal || w.pw.TaskTokenFile == "" {
		return func() {}
	}
	path := filepath.Join(filepath.Dir(w.pw.TaskTokenFile), writeRefusalFileName)
	_ = os.Remove(path)
	f, err := os.OpenFile(path, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0o600) // #nosec G304 -- the worker's own per-task file
	if err != nil {
		cfg.Logger.Warn("could not make the write-refusal record; the task won't stop at a write refusal", "path", path, "err", err)
		return func() {}
	}
	_ = f.Close()
	cfg.WriteRefusalFile = path
	cfg.HarnessEnv = append(cfg.HarnessEnv, EnvWriteRefusalFile+"="+path, EnvWriteRefusalTask+"="+cfg.TaskID)
	return func() { _ = os.Remove(path) }
}

// makeActiveSkillFile binds the per-task active-skill file beside
// TaskTokenFile (on the task-token tmpfs off /scratch) so core-agent-harness
// can record loaded skills for mcp-relay, credential_proxy_client, and
// KubeProxyLoopback. Any leftover file from an earlier task is removed first
// and again on task exit.
func (w *profileWorker) makeActiveSkillFile(cfg *Config) func() {
	path := ActiveSkillPathForTokenFile(w.pw.TaskTokenFile)
	if path == "" {
		return func() {}
	}
	ClearActiveSkill(path)
	cfg.ActiveSkillFile = path
	return func() { ClearActiveSkill(path) }
}

// finish sends the final renewal for a task whose terminal went out. A task
// that ended without one (abandoned, or refused before any publish) gets
// none, and its lease settles the way the dispatcher decides. It returns the
// error of the final renewal's flush, nil when the flush passed or no
// renewal was owed.
func (w *profileWorker) finish(h *held, out turnOutcome) error {
	if out.err != nil {
		h.log.Warn("the task ended with an error", "err", out.err)
	}
	// An error means no terminal went out (the publish of working or of
	// the terminal itself failed), so there's nothing for a final renewal
	// to vouch for: the lease settles it, as for an abandon.
	if out.res.State == "" || out.res.Abandoned || out.err != nil {
		return nil
	}
	// Renewals stop before the final one, so Final is the last word.
	h.stopRenew()
	<-h.renewDone
	w.renew(h, true, out.res.State)
	err := w.b.nc.Flush()
	if err != nil {
		h.log.Warn("flushing the final renewal", "err", err)
	}
	return err
}

// flushFinalRenewal flushes the pod connection again, for a final renewal
// that finish's flush did not send, until a flush passes, until is over, or
// ctx ends. The bus client keeps the renewal in its buffer while it
// reconnects and sends it once it is connected again; a flush that passes
// says the server has it. log is the task's logger.
func (w *profileWorker) flushFinalRenewal(ctx context.Context, log *slog.Logger, until time.Time) {
	flushCtx, cancel := context.WithDeadline(ctx, until)
	defer cancel()
	for {
		err := w.b.nc.FlushWithContext(flushCtx)
		if err == nil {
			log.Info("the final renewal is out after a new flush")
			return
		}
		if flushCtx.Err() != nil || w.b.nc.IsClosed() {
			log.Warn("the final renewal was not flushed before the end of the task's lease", "err", err)
			return
		}
		select {
		case <-flushCtx.Done():
		case <-time.After(finalRenewalRetryPause):
		}
	}
}

// The trigger a dispatched task came from (#4685, #5623), as the harness
// reads it. Runtime-owned: they come from the submission's authority block,
// never from a task parameter, whose names all take the PROFILE_TASK_ prefix
// (taskParameterEnv), so no parameter can set or override them, and the
// pod's own environment is stripped of them first (withoutTriggerEnv), so an
// untriggered task never inherits one. The fleet audit's shadow run names
// its report stream after the schedule (audit_report.py, #6956).
const (
	profileTriggerStreamEnv = "PROFILE_TRIGGER_STREAM"
	profileTriggerOriginEnv = "PROFILE_TRIGGER_ORIGIN"
)

// taskTriggerEnv is the submission's trigger, PROFILE_TRIGGER_STREAM and
// PROFILE_TRIGGER_ORIGIN, each only when the trigger names it; nothing for a
// task no trigger started. The block's trigger is a claim the dispatcher
// checked against the grant before it offered the task; a script that acts
// on the stream does it through the broker, which holds every report write
// to the stream the signed task credential names. A block that can't be read
// passes none on.
func taskTriggerEnv(origin *lib.Envelope, log interface{ Warn(string, ...any) }) []string {
	trigger, err := capability.TriggerFromAuthority(origin.Authority)
	if err != nil {
		log.Warn("the submission's trigger can't be read; none is passed on", "err", err)
		return nil
	}
	if trigger == nil {
		return nil
	}
	var env []string
	if trigger.Stream != "" {
		env = append(env, profileTriggerStreamEnv+"="+trigger.Stream)
	}
	if trigger.Origin != "" {
		env = append(env, profileTriggerOriginEnv+"="+trigger.Origin)
	}
	return env
}

// withoutTriggerEnv is env with any PROFILE_TRIGGER_STREAM or
// PROFILE_TRIGGER_ORIGIN entry removed: only the task's own trigger sets them.
func withoutTriggerEnv(env []string) []string {
	out := make([]string, 0, len(env))
	for _, kv := range env {
		name, _, _ := strings.Cut(kv, "=")
		if name == profileTriggerStreamEnv || name == profileTriggerOriginEnv {
			continue
		}
		out = append(out, kv)
	}
	return out
}

// taskParameterEnv is the submission's declared parameters as the harness
// reads them, PROFILE_TASK_<NAME>=value. A set that fails the bounds is
// dropped whole: the dispatcher already admitted the task on them, so this
// is a submission the worker can't trust to be the one admitted.
func taskParameterEnv(origin *lib.Envelope, log interface{ Warn(string, ...any) }) []string {
	params, err := taskParameters(origin)
	if err != nil {
		log.Warn("the submission's task parameters are malformed; none are passed on", "err", err)
		return nil
	}
	env := make([]string, 0, len(params))
	for name, value := range params {
		env = append(env, "PROFILE_TASK_"+strings.ToUpper(name)+"="+value)
	}
	return env
}

// taskMaxTurns is the submission's cap on the task's model turns, zero
// (none) when it carries none or its task parameters can't be read (which
// taskParameterEnv logs).
func taskMaxTurns(origin *lib.Envelope) int32 {
	var msg lib.Message
	if err := json.Unmarshal(origin.Payload, &msg); err != nil {
		return 0
	}
	params, ok, err := lib.TaskParametersOf(msg.Parts)
	if err != nil || !ok {
		return 0
	}
	return params.MaxTurns
}

// taskParameters is the submission's declared parameters, none when it
// declares none. A payload that isn't a message carries none.
func taskParameters(origin *lib.Envelope) (map[string]string, error) {
	var msg lib.Message
	if err := json.Unmarshal(origin.Payload, &msg); err != nil {
		return nil, nil
	}
	params, ok, err := lib.TaskParametersOf(msg.Parts)
	if err != nil || !ok {
		return nil, err
	}
	return params.Parameters, nil
}

// scriptMarker is the script a held task is marked with, and what marks
// it: the task credential's trigger or child script (#8282), else the
// submission's own (its authority block's trigger or child script, which
// admission checked). Both are "" for a model task.
func scriptMarker(h *held) (from, script string, err error) {
	if h.proxyToken != "" {
		if tr, err := taskcred.UnverifiedTrigger(h.proxyToken); err == nil && tr != nil && tr.Script != "" {
			return "task credential", tr.Script, nil
		}
		if cs, err := taskcred.UnverifiedChildScript(h.proxyToken); err == nil && cs != "" {
			return "task credential", cs, nil
		}
	}
	if h.origin != nil {
		tr, err := capability.TriggerFromAuthority(h.origin.Authority)
		if err != nil {
			// Admission refuses such a block, so none should reach here;
			// one that does may be a script task's, and is refused.
			return "", "", err
		}
		if tr != nil && tr.Script != "" {
			return "submission's trigger", tr.Script, nil
		}
		cs, err := capability.ChildScriptFromAuthority(h.origin.Authority)
		if err != nil {
			return "", "", err
		}
		if cs != "" {
			return "submission's child script", cs, nil
		}
	}
	return "", "", nil
}

// prepareScript clears a script-run task's script to run, or says why it
// can't (script.go): Job mode, the credential cross-check, the file, and the
// environment. Its bound is the script's timeout within the task's own.
func (w *profileWorker) prepareScript(h *held, taskDeadline time.Duration) (*scriptRun, string) {
	sc := h.script
	if !w.pw.OneShot {
		return nil, "a script runs only in Job mode, and this worker serves a pool"
	}
	keys, err := taskcred.ParseTrustedKeys(w.pw.TaskSigningKeys)
	if err != nil {
		return nil, "the worker's task-signing keys are malformed: " + err.Error()
	}
	batchFile := ""
	if len(h.proxyTokens) > 0 {
		var refusal string
		if batchFile, refusal = w.prepareBatch(h, keys, time.Now()); refusal != "" {
			return nil, refusal
		}
	} else {
		// A task naming a batch's members that arrives with one credential
		// (a dispatcher that predates batches mints member 1's alone) is
		// refused, not run on its first member.
		targets, err := taskTargets(h.origin)
		if err != nil {
			return nil, "the task's parameters can't be read: " + err.Error()
		}
		if len(targets) > 0 {
			return nil, "the task names a batch's members but the confirm carries no per-member credentials"
		}
		if err := verifyScriptCredential(h.proxyToken, keys, time.Now(), h.offer.TaskID, w.cfg.PodName, sc.Name); err != nil {
			return nil, err.Error()
		}
	}
	path, err := w.pw.scriptCheck.resolve(sc.Path)
	if err != nil {
		return nil, err.Error()
	}
	env, err := scriptEnv(h.origin, os.Getenv)
	if err != nil {
		return nil, err.Error()
	}
	env = append(env, scriptBusEnv(*sc, w.cfg, w.pw.Tier, os.Getenv)...)
	if batchFile != "" {
		env = batchScriptEnv(env, batchFile)
	}
	timeout := min(time.Duration(sc.TimeoutSeconds)*time.Second, taskDeadline)
	if timeout <= 0 {
		return nil, "no time is left in the task's deadline to run the script"
	}
	return &scriptRun{name: sc.Name, path: path, env: env, timeout: timeout, end: time.Now().Add(taskDeadline), batch: batchFile != ""}, ""
}

// serveReadiness answers /readyz with 200 once the worker is listening, and
// /healthz always.
func (w *profileWorker) serveReadiness(addr string, ln net.Listener) (func(), error) {
	if ln == nil {
		var err error
		if ln, err = net.Listen("tcp", addr); err != nil {
			return nil, fmt.Errorf("readiness listener: %w", err)
		}
	}
	mux := http.NewServeMux()
	mux.HandleFunc("/readyz", func(rw http.ResponseWriter, _ *http.Request) {
		// Listening, and still connected: a pod that lost the bus can't
		// hear an offer, so it stops being Ready until it reconnects.
		if !w.ready.Load() || !w.b.nc.IsConnected() {
			http.Error(rw, "not listening", http.StatusServiceUnavailable)
			return
		}
		_, _ = rw.Write([]byte("ok"))
	})
	// Alive while its bus connection is: one that has closed for good (it
	// reconnects forever, so only a fatal error closes it) can't take a task
	// again, so liveness fails and the kubelet restarts the worker.
	//
	// A bus that refuses the worker's credential after it has connected does
	// not close the connection: the raw connection ignores nats.go's close
	// after repeated authentication errors (dialBus). With a projected token (BusTokenFile) it reads the
	// file again on every dial, so a rotated token is picked up without a
	// restart; a static user and password is what a restart would dial with
	// too. A worker refused for good therefore stays alive but not Ready,
	// and takes no offers; the kubelet does not restart it.
	mux.HandleFunc("/healthz", func(rw http.ResponseWriter, _ *http.Request) {
		if w.b.nc.IsClosed() {
			http.Error(rw, "the bus connection is closed", http.StatusServiceUnavailable)
			return
		}
		_, _ = rw.Write([]byte("ok"))
	})
	srv := &http.Server{Handler: mux, ReadHeaderTimeout: 5 * time.Second}
	go func() {
		if err := srv.Serve(ln); err != nil && !errors.Is(err, http.ErrServerClosed) {
			w.cfg.Logger.Warn("readiness listener stopped", "err", err)
		}
	}()
	return func() { _ = srv.Close() }, nil
}
