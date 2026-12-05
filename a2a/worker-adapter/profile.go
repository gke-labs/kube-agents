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
	// ReadyAddr is the pod-local address the readiness endpoint listens on.
	// /readyz answers 200 only once the dispatch subscription is live, so
	// the dispatcher, which offers only to Ready pods, never offers into a
	// worker that isn't listening yet. Empty disables the listener.
	ReadyAddr string
	// PersonaDir is the profile's persona, mounted read-only (/persona,
	// #3662). It is loaded once, at start, and rendered for the harness into
	// a fresh CLAUDE_CONFIG_DIR under ConfigRoot for each task, so nothing a
	// task leaves in its config reaches the next. Empty runs the harness as
	// configured, which only tests do.
	PersonaDir string
	// RequirePersonaIntegrity refuses a persona that carries no build-time
	// content manifest (lib.EnvPersonaIntegrity). A manifest that is
	// present is checked either way.
	RequirePersonaIntegrity bool
	// Harness is the persona adapter to render with (persona.ClaudeCode).
	Harness persona.Harness
	// Workdir is the harness's working directory, the workspace a
	// core-agent grant's file tools are confined to. A persona that grants
	// the shell lifts that scope for its read tools (the shell reads
	// anywhere it can reach anyway), and grants no file write.
	Workdir string
	// Relay is how the rendered persona's MCP servers reach the broker's
	// relay (ProfileRelay, #5495). Empty drops every MCP server the persona
	// declares, and the render says so.
	Relay persona.Relay
	// Delegate is the delegate tool's MCP server (ProfileDelegate), for a
	// profile that delegates (lib.EnvProfileDelegates) and a Config with a
	// delegate socket. It is rendered beside the persona's servers for a
	// task the tool is on for; a child or a wake (a task with via) gets the
	// persona without it. Zero renders no tool.
	Delegate persona.Delegate
	// ConfigRoot is where each task's config directory is made: its own
	// emptyDir, not the harness's working directory.
	ConfigRoot string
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

// RunProfileWorker serves dispatched tasks until ctx ends or, with OneShot,
// after the first. A SIGTERM during a task is the eviction path execute
// already has: the task fails as worker-evicted and the final renewal goes
// out.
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
	if pw.deadlineMargin <= 0 {
		pw.deadlineMargin = cfg.KillGrace + defaultDeadlineMargin
	}
	// Before the bus: a kube-proxy the pod names but can't be reached
	// through stops the worker before it can be offered a task.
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
	if err := w.resetWorkspace("startup", ""); err != nil {
		return err
	}
	if pw.PersonaDir != "" {
		if w.persona, w.skills, err = renderPersona(pw, persona.Delegate{}, cfg.Logger); err != nil {
			return err
		}
		logPersonaWarnings(cfg.Logger, w.persona)
		// A harness that takes its delegate tool from the persona render
		// (Claude Code) gets a second rendering with it. core-agent takes it
		// from the per-turn delegate server instead (Config.DelegateMCP), so
		// it needs none.
		if cfg.DelegateSocket != "" && pw.Delegate.Command != "" && pw.Harness != persona.CoreAgent {
			if w.personaDelegate, _, err = renderPersona(pw, pw.Delegate, nil); err != nil {
				return err
			}
		}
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
	cfg.Logger.Info("profile worker listening", "profile", cfg.Profile, "tier", pw.Tier, "pod", cfg.PodName, "oneShot", pw.OneShot)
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
	// personaDelegate is the same persona rendered with the delegate tool,
	// for a profile that delegates on a harness whose render carries it; nil
	// otherwise, and always on core-agent (Config.DelegateMCP carries it).
	personaDelegate *persona.Output
}

// renderPersona loads the profile's persona and renders it for the harness,
// and also returns the names of the persona's skills.
// It runs once: the persona is the image's and doesn't change under a
// running pod, and a persona that doesn't load stops the worker before it
// takes a task. That includes a persona whose files don't match its
// build-time content manifest, and, under RequirePersonaIntegrity, one with
// no manifest. Which of verified or unverified it loaded as is logged, when
// log is set: the delegate render of the same persona passes nil.
func renderPersona(pw ProfileWorkerConfig, delegate persona.Delegate, log *slog.Logger) (*persona.Output, []string, error) {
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
	}
	out, err := adapter.Render(p, persona.Target{Relay: pw.Relay, Delegate: delegate})
	if err != nil {
		return nil, nil, fmt.Errorf("rendering the persona: %w", err)
	}
	if err := render.CheckOutput(out); err != nil {
		return nil, nil, err
	}
	skills := make([]string, 0, len(p.Skills))
	for _, s := range p.Skills {
		skills = append(skills, s.Name)
	}
	return &out, skills, nil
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

// userSettingsFile is the harness's user settings, the only settings source
// it reads (--setting-sources user). Settings can carry hooks, which run
// commands, so the worker owns this file and the model never writes it.
const userSettingsFile = "settings.json"

// taskConfigDir writes the rendered persona into a fresh config directory
// for one task and returns it, with what removes it.
//
// What keeps the model from configuring its own harness is that no harness
// ever reads a config directory after a model could have touched it: each
// task gets a fresh one, written before that task's only harness start
// (the profile worker never resumes or restarts a harness on it) and
// removed after, and the harness takes its hooks and instructions at
// startup. Everything the worker writes here is also made read-only, with
// an empty settings.json, as defence in depth. That stops an in-place
// overwrite, not an unlink or a rename, since the directory itself stays
// writable for the harness's own session state.
func (w *profileWorker) taskConfigDir(task string) (string, func(), error) {
	dir, err := os.MkdirTemp(w.pw.ConfigRoot, "config-"+task+"-")
	if err != nil {
		return "", nil, err
	}
	remove := func() {
		// Give the owner back write on the read-only tree so it can be
		// removed.
		_ = filepath.WalkDir(dir, func(p string, d fs.DirEntry, err error) error {
			if err == nil && d.IsDir() {
				_ = os.Chmod(p, 0o755) // #nosec G122 G302 -- gives the owner write back on the worker's own temp tree so it can be removed
			}
			return nil
		})
		_ = os.RemoveAll(dir)
	}
	files := append(append([]persona.File(nil), w.persona.Files...), persona.File{Path: userSettingsFile, Data: []byte("{}\n")})
	if err := render.WriteFiles(dir, files); err != nil {
		remove()
		return "", nil, err
	}
	if err := lockRendered(dir); err != nil {
		remove()
		return "", nil, err
	}
	return dir, remove, nil
}

// lockRendered makes everything under dir read-only (files 0444, or 0555
// when executable; directories 0555), leaving dir itself writable. A
// directory is chmodded after WalkDir has listed it, so the walk still
// reaches what's inside.
func lockRendered(dir string) error {
	return filepath.WalkDir(dir, func(p string, d fs.DirEntry, err error) error {
		if err != nil || p == dir {
			return err
		}
		if d.IsDir() {
			return os.Chmod(p, 0o555) // #nosec G122 G302 -- 0555 locks the worker's own rendered tree read-only; that is the point
		}
		info, err := d.Info()
		if err != nil {
			return err
		}
		mode := os.FileMode(0o444)
		if info.Mode()&0o100 != 0 {
			mode = 0o555
		}
		return os.Chmod(p, mode) // #nosec G122 -- the worker's own rendered tree, as above
	})
}

// held is the task the worker has accepted: pending until the confirm, then
// running.
type held struct {
	offer   lib.DispatchMessage
	origin  *lib.Envelope
	running bool
	// stopRenew ends the renewal loop; renewDone closes when it has.
	stopRenew context.CancelFunc
	renewDone chan struct{}
	// abandon reaches the running task's supervise loop.
	abandon chan string
	// taskCredential and proxyToken are the confirm's task credentials, when
	// the dispatcher holds a task-signing key (addendum 8).
	taskCredential, proxyToken string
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
				w.finish(cur, out)
			}
			if cur != nil {
				release()
			}
			return nil

		case <-acceptTimer:
			log.Warn("no confirm or abandon within the accept window; dropping the task", "task", cur.offer.TaskID)
			if release() {
				return nil
			}

		case out := <-taskDone:
			w.finish(cur, out)
			// The workspace is emptied after the terminal and the final
			// renewal are out, so the reset never eats into the deadline
			// margin, and before the task is released, so no offer is
			// taken until it's done. It runs beside the loop, which keeps
			// answering offers (busy) meanwhile.
			taskDone, finished = nil, out
			rd := make(chan error, 1)
			go func(task string) { rd <- w.resetWorkspace("after-task", task) }(cur.offer.TaskID)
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
			if oneShot {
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
					w.answer(m.TaskID, false, declineBusy)
					continue
				}

				origin, why := w.admitOffer(m)
				if why != "" {
					log.Warn("declining an offer", "task", m.TaskID, "reason", why)
					w.answer(m.TaskID, false, why)
					continue
				}
				cur = w.hold(ctx, m, origin)
				w.answer(m.TaskID, true, "")
				acceptTimer = time.After(time.Duration(m.AcceptSeconds) * time.Second)

			case lib.DispatchConfirm:
				if cur == nil || cur.running || cur.offer.TaskID != m.TaskID {
					log.Warn("a confirm for a task this pod isn't waiting on; ignoring it", "task", m.TaskID)
					continue
				}
				if time.Until(cur.offer.Deadline) <= w.pw.deadlineMargin {
					// Too late to run anything inside the deadline. Dropping
					// it lets the lease lapse; starting would spend a turn
					// on a harness killed at once.
					log.Warn("confirmed past the point the task could finish in time; dropping it", "task", m.TaskID)
					if release() {
						return nil
					}
					continue
				}
				cur.running, acceptTimer = true, nil
				cur.taskCredential, cur.proxyToken, cur.script = m.TaskCredential, m.ProxyToken, m.Script
				taskDone = w.start(ctx, cur)

			case lib.DispatchAbandon:
				if cur == nil || cur.offer.TaskID != m.TaskID {
					continue
				}
				log.Info("the dispatcher abandoned the task", "task", m.TaskID, "reason", m.Reason)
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

func (w *profileWorker) answer(task string, accepted bool, reason string) {
	a := lib.DispatchAccept{TaskID: task, Accepted: accepted, Reason: reason}
	if err := w.publish(lib.DispatchAcceptSubject(w.cfg.Profile, w.pw.Tier, w.cfg.PodName), a); err != nil {
		w.cfg.Logger.Warn("could not answer an offer", "task", task, "accepted", accepted, "err", err)
	}
}

// hold takes the offered task and starts renewing its lease, which the
// contract runs from acceptance.
func (w *profileWorker) hold(ctx context.Context, m lib.DispatchMessage, origin *lib.Envelope) *held {
	renewCtx, stop := context.WithCancel(ctx)
	h := &held{offer: m, origin: origin, stopRenew: stop, renewDone: make(chan struct{}), abandon: make(chan string, 1)}
	go func() {
		defer close(h.renewDone)
		t := time.NewTicker(time.Duration(m.RenewSeconds) * time.Second)
		defer t.Stop()
		for {
			select {
			case <-renewCtx.Done():
				return
			case <-t.C:
				w.renew(m.TaskID, false)
			}
		}
	}()
	return h
}

func (w *profileWorker) renew(task string, final bool) {
	if err := w.publish(lib.DispatchLeaseSubject(w.cfg.Profile, w.pw.Tier, w.cfg.PodName), lib.LeaseRenewal{TaskID: task, Final: final}); err != nil {
		w.cfg.Logger.Warn("lease renewal not sent", "task", task, "final", final, "err", err)
	}
}

func (w *profileWorker) publish(subject string, v any) error {
	data, err := json.Marshal(v)
	if err != nil {
		return err
	}
	return w.b.nc.Publish(subject, data)
}

// start runs the confirmed task through execute and returns where its
// outcome arrives. With a task credential, the task's events and input go
// on a task connection that reaches only that task; without one (a
// dispatcher with no signing key), on the pod connection.
func (w *profileWorker) start(ctx context.Context, h *held) <-chan turnOutcome {
	cfg := w.cfg
	cfg.TaskID = h.offer.TaskID
	// A copy: this task's additions must not land in the worker's slice.
	cfg.HarnessEnv = append([]string(nil), w.cfg.HarnessEnv...)
	// A profile task's tool calls go on the worker's log (toollog.go).
	cfg.ToolLines = &ToolLines{Skills: w.skills}
	h.done = make(chan turnOutcome, 1)
	bus, closeTaskBus := w.b, func() {}
	if h.taskCredential != "" {
		cfg.TaskStem = lib.TaskConsumerStem(cfg.PodName, cfg.TaskID)
		tb, closeTB, err := dialTaskBus(ctx, cfg, h.taskCredential)
		if err != nil {
			// Fail closed: nothing runs on the pod connection's wider
			// grants, renewals stop when the loop releases the task, and
			// the dispatcher fails it as lease-expired.
			w.cfg.Logger.Error("the task connection was refused; not running the task", "task", cfg.TaskID, "err", err)
			h.done <- turnOutcome{err: err}
			return h.done
		}
		bus, closeTaskBus = tb, closeTB
	}
	removeConfig := func() {}
	var plan turnPlan
	if w.persona != nil {
		dir, remove, err := w.taskConfigDir(cfg.TaskID)
		if err != nil {
			// The config root is the pod's: every task would fail the same
			// way. The run publishes this task's failed terminal and runs
			// nothing, and the pod then ends rather than taking the next.
			w.cfg.Logger.Error("could not write the task's persona config; not running the task", "task", cfg.TaskID, "err", err)
			plan.setupErr = err
		} else {
			removeConfig = remove
			// The persona's flags (its tool allowlist and denylist, MCP and
			// setting sources) after the base argv, which carries none. A
			// harness that takes MCP in-process (core-agent) has no flags
			// for it; its servers go in PersonaMCP, for each turn's envelope.
			// A profile that delegates runs with the delegate tool rendered
			// in, and without it for a task the tool is off for
			// (delegateOffForTask).
			base := cfg.HarnessCommand
			cfg.HarnessCommand = append(append([]string(nil), base...), w.persona.Args...)
			cfg.HarnessCommandNoDelegate = nil
			if w.personaDelegate != nil {
				cfg.HarnessCommandNoDelegate = cfg.HarnessCommand
				cfg.HarnessCommand = append(append([]string(nil), base...), w.personaDelegate.Args...)
			}
			// A harness that reads no config dir names none.
			if kv := cfg.driver().ConfigDirEnv(dir); kv != "" {
				cfg.HarnessEnv = append(cfg.HarnessEnv, kv)
			}
			cfg.PersonaMCP = w.persona.MCPServers
		}
	}
	removeToken := w.writeTaskToken(h.proxyToken)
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
		switch {
		case err != nil:
			plan.scriptRefusal = "the submission's authority block can't be read (" + err.Error() + "), so the task may be a script's, and a script task never runs as a model turn"
			cfg.Logger.Warn("refusing a model turn for a task whose authority block can't be read", "task", cfg.TaskID, "err", err)
		case script != "":
			plan.scriptRefusal = fmt.Sprintf("the %s names script %q but the confirm carries none, and a script task never runs as a model turn", from, script)
			cfg.Logger.Warn("refusing a model turn for a script task", "task", cfg.TaskID, "script", script, "namedBy", from)
		}
	}
	if h.script != nil {
		plan.script, plan.scriptRefusal = w.prepareScript(h, cfg.TaskDeadline)
		if plan.scriptRefusal != "" {
			cfg.Logger.Warn("refusing the script-run task", "task", cfg.TaskID, "script", h.script.Name, "reason", plan.scriptRefusal)
		}
	}
	cfg.HarnessEnv = append(cfg.HarnessEnv, taskParameterEnv(h.origin, cfg.Logger)...)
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
		// config or connections to kube-proxy. The connections go first:
		// a watch a leftover process still holds ends here.
		endKubeProxy()
		removeConfig()
		removeToken()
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
// keeps failing shows as a restart loop, never as a pod taking tasks.
func (w *profileWorker) resetWorkspace(phase, task string) error {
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
		w.cfg.Logger.Error("workspace reset failed; the worker ends", "phase", phase, "task", task, "paths", len(w.pw.ResetPaths), "err", err)
		return fmt.Errorf("workspace reset (%s): %w", phase, err)
	}
	w.cfg.Logger.Info("workspace reset", "phase", phase, "task", task, "paths", len(w.pw.ResetPaths), "ok", true)
	return nil
}

func (w *profileWorker) resetTimeout() time.Duration {
	if w.pw.resetTimeout > 0 {
		return w.pw.resetTimeout
	}
	return resetTimeout
}

// removeAllWritable removes path and everything under it, first making
// directories writable again: the persona's rendered files are locked
// read-only (lockRendered), and a directory without its write bit can't
// have its entries removed.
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
// no cluster.
func (w *profileWorker) writeTaskToken(token string) func() {
	path := w.pw.TaskTokenFile
	if path == "" {
		return func() {}
	}
	_ = os.Remove(path)
	if token == "" {
		return func() {}
	}
	if err := os.WriteFile(path, []byte(token), 0o600); err != nil {
		w.cfg.Logger.Error("could not write the proxy token; the task's cluster calls will be refused", "path", path, "err", err)
		return func() {}
	}
	return func() { _ = os.Remove(path) }
}

// beginKubeProxyTask makes h the loopback's active task, with the cluster
// credential the confirm carried, and points the task's harness at the
// loopback in place of the pod's kube-proxy, with the task's target cluster
// as the context a bare kubectl reads. It returns what ends the task there.
// Without a loopback it does nothing.
func (w *profileWorker) beginKubeProxyTask(cfg *Config, h *held) func() {
	if w.kubeProxy == nil {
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
	target, end := w.kubeProxy.BeginTask(cfg.TaskID, h.proxyToken)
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
		w.cfg.Logger.Warn("could not make the write-refusal record; the task won't stop at a write refusal", "path", path, "err", err)
		return func() {}
	}
	_ = f.Close()
	cfg.WriteRefusalFile = path
	cfg.HarnessEnv = append(cfg.HarnessEnv, EnvWriteRefusalFile+"="+path, EnvWriteRefusalTask+"="+cfg.TaskID)
	return func() { _ = os.Remove(path) }
}

// makeActiveSkillFile binds the per-task active-skill file beside
// TaskTokenFile (outside the model's writable workdir) so core-agent-harness
// can record loaded skills for mcp-relay and credential_proxy_client. Any
// leftover file from an earlier task is removed first and again on task exit.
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
// none, and its lease settles the way the dispatcher decides.
func (w *profileWorker) finish(h *held, out turnOutcome) {
	if out.err != nil {
		w.cfg.Logger.Warn("the task ended with an error", "task", h.offer.TaskID, "err", out.err)
	}
	// An error means no terminal went out (the publish of working or of
	// the terminal itself failed), so there's nothing for a final renewal
	// to vouch for: the lease settles it, as for an abandon.
	if out.res.State == "" || out.res.Abandoned || out.err != nil {
		return
	}
	// Renewals stop before the final one, so Final is the last word.
	h.stopRenew()
	<-h.renewDone
	w.renew(h.offer.TaskID, true)
	if err := w.b.nc.Flush(); err != nil {
		w.cfg.Logger.Warn("flushing the final renewal", "task", h.offer.TaskID, "err", err)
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
		log.Warn("the submission's trigger can't be read; none is passed on", "task", origin.TaskID, "err", err)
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
		log.Warn("the submission's task parameters are malformed; none are passed on", "task", origin.TaskID, "err", err)
		return nil
	}
	env := make([]string, 0, len(params))
	for name, value := range params {
		env = append(env, "PROFILE_TASK_"+strings.ToUpper(name)+"="+value)
	}
	return env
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
	if err := verifyScriptCredential(h.proxyToken, keys, time.Now(), h.offer.TaskID, w.cfg.PodName, sc.Name); err != nil {
		return nil, err.Error()
	}
	path, err := w.pw.scriptCheck.resolve(sc.Path)
	if err != nil {
		return nil, err.Error()
	}
	env, err := scriptEnv(h.origin, os.Getenv)
	if err != nil {
		return nil, err.Error()
	}
	timeout := min(time.Duration(sc.TimeoutSeconds)*time.Second, taskDeadline)
	if timeout <= 0 {
		return nil, "no time is left in the task's deadline to run the script"
	}
	return &scriptRun{name: sc.Name, path: path, env: env, timeout: timeout}, ""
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
