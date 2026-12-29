package workeradapter

// A script run may ask for script children. The worker serves the
// running script a unix socket of its own, for that one task, and takes two
// kinds of request on it (lib.ScriptDelegateRequest): a delegation, which it
// publishes as the task's delegate artifact as a model task's delegate tool
// does, and a wait, which answers with the round's ends once they are in.
// The gateway's checks on a script child (its card names the script, the
// target is in scope, width and rounds) are the ones that decide; the worker
// adds only the bounds below, and filters no target.
//
// The socket is opened only when every gate holds (scriptDelegateOn): the
// task is a script run (only runScript asks); the pod was started with
// delegates on (Config.DelegateSocket, which main clears unless the operator
// rendered lib.EnvProfileDelegates); its profile is scriptsOnly
// (Config.ProfileScriptsOnly, from lib.EnvProfileScriptsOnly, which the
// operator renders on every worker pod); and the task isn't a child
// (delegateOffForTask: a gateway-minted child carries via). The env check
// is the gate. That a script runs only in Job mode, one task to a pod
// (prepareScript), is the structural backstop under it: no model turn shares
// the pod either way.
//
// From a script, only script entries go: each names a script and an
// addressee and carries no text, so a script can't write a prompt for a
// model child, and an entry names a script only when the run's
// delegateTargets part advertised script children and lists that script for
// that target. One round is live at a time, at most the width and rounds the
// gateway advertised, and none starts after the deadline reserve's time.
//
// The socket and the targets file live in a fresh directory under the
// worker's workdir, 0700, the socket and the file 0600, and the directory is
// removed when the script ends, however it ends. A child the script leaves
// running is cancelled by the gateway when the task's terminal arrives
// (cancelOrphanedChildren), as for a model parent.

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"net"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

const (
	// scriptDelegateDirPattern names a script run's per-task delegate
	// directory (os.MkdirTemp adds the random part).
	scriptDelegateDirPattern = "script-delegate-"
	// scriptDelegateSocketName and scriptDelegateTargetsName are the socket
	// and the targets file in it.
	scriptDelegateSocketName  = "d.sock"
	scriptDelegateTargetsName = "targets.json"
	// scriptDelegateDirMode and scriptDelegateFileMode keep both to the
	// worker's own uid.
	scriptDelegateDirMode  = 0o700
	scriptDelegateFileMode = 0o600
	// scriptDelegateRequestMax bounds one request's bytes: a full batch of
	// script entries with their parameters is far under it.
	scriptDelegateRequestMax = 1 << 20
	// profileScriptsOnlyOn is lib.EnvProfileScriptsOnly's one "on" value.
	profileScriptsOnlyOn = "true"
)

// scriptDelegateConnDeadline bounds a delegate connection's read and every
// answer but a wait's, which lifts it. A variable so a test can hold a wait
// past it.
var scriptDelegateConnDeadline = delegateConnDeadline

// The socket's answers to a request it refuses.
const (
	refuseScriptEntryNotScript = "a script asks for script children only: each entry names a script and carries no text, so a model or text entry is refused"
	refuseScriptNoAddressee    = "addressee is required"
	refuseScriptToPlatform     = "platform takes no script child"
	refuseScriptNoChildren     = "this run's gateway offers no script children, so nothing is sent"
	refuseScriptNotAdvertised  = "%s is not offered script %q on this run (the targets file lists what each target takes), so nothing is sent"
	refuseScriptBatchNoWidth   = "this run takes one task a request; send addressee, script and parameters"
	refuseScriptRoundLive      = "a delegation round is still live; wait for its results before starting the next"
	refuseScriptRoundsUsed     = "this task has used its %d delegation rounds"
	refuseScriptNoTime         = "this task's time is nearly up, so it can't start another delegation round"
	refuseScriptWaitNoRound    = "no delegation round has been started, so there is nothing to wait for"
	refuseScriptUnknownKind    = "unknown request kind %q"
	refuseScriptUnreadable     = "unreadable request"
	refuseScriptPublishFailed  = "could not publish the delegation; try again"
	scriptDelegateEnded        = "the task has ended"
)

// ProfileScriptsOnly reports a profile worker whose AgentProfile sets
// spec.scriptsOnly: the operator renders lib.EnvProfileScriptsOnly "true" for
// it and "" for every other profile, and only the literal "true" is on.
func ProfileScriptsOnly(getenv func(string) string) bool {
	return getenv(lib.EnvProfileScriptsOnly) == profileScriptsOnlyOn
}

// scriptDelegateOn reports whether a script run's task gets the delegate
// socket: a dispatched task on a pod started with delegates on, whose
// profile is scriptsOnly, and which isn't a gateway-minted child.
func (a *adapter) scriptDelegateOn(origin *lib.Envelope) bool {
	return a.dispatched && a.cfg.DelegateSocket != "" && a.cfg.ProfileScriptsOnly && !delegateOffForTask(origin)
}

// scriptAsk is one request handed from the socket to the delegator, which
// answers it exactly once on reply.
type scriptAsk struct {
	req   lib.ScriptDelegateRequest
	reply chan lib.ScriptDelegateReply
}

// scriptDelegateDir is a script run's open delegate directory: the socket,
// the targets file, and what closes them.
type scriptDelegateDir struct {
	dir, socket, targetsFile string
	asks                     <-chan scriptAsk
	ln                       net.Listener
	done                     chan struct{}
}

// openScriptDelegateDir makes the per-task directory under root, writes the
// targets file and starts the socket's listener. On an error nothing is left
// behind.
func openScriptDelegateDir(root string, origin *lib.Envelope, log *slog.Logger) (_ *scriptDelegateDir, err error) {
	dir, err := os.MkdirTemp(root, scriptDelegateDirPattern)
	if err != nil {
		return nil, fmt.Errorf("the script's delegate directory: %w", err)
	}
	defer func() {
		if err != nil {
			_ = os.RemoveAll(dir)
		}
	}()
	if err := os.Chmod(dir, scriptDelegateDirMode); err != nil { // #nosec G302 -- a directory needs its search bit; 0700 is owner-only
		return nil, err
	}
	d := &scriptDelegateDir{dir: dir, socket: filepath.Join(dir, scriptDelegateSocketName),
		targetsFile: filepath.Join(dir, scriptDelegateTargetsName), done: make(chan struct{})}
	raw, err := json.Marshal(scriptDelegateTargetsOf(origin))
	if err != nil {
		return nil, err
	}
	f, err := os.OpenFile(d.targetsFile, os.O_CREATE|os.O_EXCL|os.O_WRONLY, scriptDelegateFileMode) // #nosec G304 -- a fixed name in the directory just made
	if err != nil {
		return nil, err
	}
	_, werr := f.Write(raw)
	if cerr := f.Close(); werr == nil {
		werr = cerr
	}
	if werr != nil {
		return nil, werr
	}
	ln, err := net.Listen("unix", d.socket)
	if err != nil {
		return nil, err
	}
	if err := os.Chmod(d.socket, scriptDelegateFileMode); err != nil {
		_ = ln.Close()
		return nil, err
	}
	d.ln = ln
	ch := make(chan scriptAsk)
	d.asks = ch
	go func() {
		for {
			c, err := ln.Accept()
			if err != nil {
				return
			}
			go serveScriptDelegateConn(c, ch, d.done, log)
		}
	}()
	return d, nil
}

// close stops the listener and removes the directory with everything in it.
func (d *scriptDelegateDir) close() error {
	close(d.done)
	_ = d.ln.Close()
	return os.RemoveAll(d.dir)
}

// serveScriptDelegateConn reads one request and answers it once. A wait
// lifts the connection's deadline: the round it waits on is bounded by the
// deadline reserve, and the delegator answers every wait when the script
// ends.
func serveScriptDelegateConn(c net.Conn, ch chan<- scriptAsk, done <-chan struct{}, log *slog.Logger) {
	defer c.Close()
	_ = c.SetDeadline(time.Now().Add(scriptDelegateConnDeadline))
	enc := json.NewEncoder(c)
	var req lib.ScriptDelegateRequest
	if err := json.NewDecoder(io.LimitReader(c, scriptDelegateRequestMax)).Decode(&req); err != nil {
		log.Warn("script delegate: unreadable request", "err", err)
		_ = enc.Encode(lib.ScriptDelegateReply{Message: refuseScriptUnreadable})
		return
	}
	if req.Kind == lib.ScriptDelegateKindWait {
		_ = c.SetDeadline(time.Time{})
	}
	ask := scriptAsk{req: req, reply: make(chan lib.ScriptDelegateReply, 1)}
	handoff := time.NewTimer(delegateHandoffWait)
	defer handoff.Stop()
	select {
	case ch <- ask:
	case <-done:
		_ = enc.Encode(lib.ScriptDelegateReply{Message: scriptDelegateEnded})
		return
	case <-handoff.C:
		_ = enc.Encode(lib.ScriptDelegateReply{Message: "the task is not accepting requests"})
		return
	}
	select {
	case r := <-ask.reply:
		_ = enc.Encode(r)
	case <-done:
		_ = enc.Encode(lib.ScriptDelegateReply{Message: scriptDelegateEnded})
	}
}

// scriptDelegateTargetsOf is the submission's delegateTargets, scopeClusters
// and scopeClustersSweep parts as the targets file holds them: each nil when
// the submission has none, or one that doesn't parse.
func scriptDelegateTargetsOf(origin *lib.Envelope) lib.ScriptDelegateTargets {
	var out lib.ScriptDelegateTargets
	var m lib.Message
	if err := json.Unmarshal(origin.Payload, &m); err != nil {
		return out
	}
	if t, ok, err := lib.DelegateTargetsOf(m.Parts); ok && err == nil {
		out.DelegateTargets = &t
	}
	if s, ok, err := lib.ScopeClustersOf(m.Parts); ok && err == nil {
		out.ScopeClusters = &s
	}
	if s, ok, err := lib.ScopeClustersSweepOf(m.Parts); ok && err == nil {
		out.ScopeClustersSweep = &s
	}
	return out
}

// validateScriptDelegate is the worker's share of the check on a script's
// delegation: the request's shape, the width the run's targets advertised,
// and each entry a script entry the targets list for its addressee. The
// gateway's checks are the ones that decide; this one refuses what a script
// may never send.
func validateScriptDelegate(req lib.DelegateRequest, targets lib.DelegateTargets) string {
	if req.IsBatch() {
		if req.Addressee != "" || req.Text != "" || req.Script != "" || len(req.Parameters) > 0 || len(req.Tasks) == 0 || len(req.Tasks) > lib.DelegateBatchMax {
			return lib.ValidateDelegateRequest(req).Error()
		}
		if width := targets.Width(); width <= 1 {
			return refuseScriptBatchNoWidth
		} else if len(req.Tasks) > width {
			return fmt.Sprintf(refuseBatchOverWidth, len(req.Tasks), width)
		}
	}
	for i, e := range req.Entries() {
		if why := scriptEntryRefusal(e, targets); why != "" {
			if req.IsBatch() {
				return fmt.Sprintf(batchEntryRefusal, i+1, why)
			}
			return why
		}
	}
	if err := lib.ValidateDelegateRequest(req); err != nil {
		return err.Error()
	}
	return ""
}

// scriptEntryRefusal is why one entry may not go from a script, or "": it
// must name a script, carry no text, have an addressee other than platform
// and parameters within the bounds, and the run's targets must offer that
// script to that addressee.
func scriptEntryRefusal(e lib.DelegateTask, targets lib.DelegateTargets) string {
	addressee := strings.TrimSpace(e.Addressee)
	switch {
	case e.Script == "" || e.Text != "":
		return refuseScriptEntryNotScript
	case addressee == "":
		return refuseScriptNoAddressee
	case addressee == delegatePlatform:
		return refuseScriptToPlatform
	}
	if err := lib.ValidateTaskParameters(e.Parameters); err != nil {
		return err.Error()
	}
	if !targets.ScriptChildren {
		return refuseScriptNoChildren
	}
	i := slices.IndexFunc(targets.Targets, func(t lib.DelegateTarget) bool { return t.Name == addressee })
	if i < 0 || !slices.Contains(targets.Targets[i].Scripts, e.Script) {
		return fmt.Sprintf(refuseScriptNotAdvertised, addressee, e.Script)
	}
	return ""
}

// scriptResults is the settled wait's ends as a script's wait returns them,
// built as childDelivery builds a model's (childText: capped, scrubbed): a
// refused round is every entry refused with the gateway's notice. When every
// end names its entry, one result per entry in the request's order, each
// carrying its entry and an entry the reserve settled without reported in
// its own place; one target can serve every entry of a round, so the entry
// is what tells a script which task an end answers. Otherwise each end in
// entry order, then the ends still out, which can only be counted.
func (w *childWait) scriptResults(scrub func(string) string) []lib.ScriptChildResult {
	// Trimmed as scriptEntryRefusal trims before it checks the target, so a
	// padded addressee it accepted is named here too.
	target := func(addressee string) string {
		if a := strings.TrimSpace(addressee); lib.ValidSubjectToken(a) {
			return a
		}
		return ""
	}
	out := []lib.ScriptChildResult{}
	if w.refusal != nil {
		notice := childText(scrub, w.refusal.Text)
		for i, e := range w.asked {
			out = append(out, lib.ScriptChildResult{Entry: i + 1, Target: target(e.Addressee), State: lib.ScriptChildRefused, Text: notice})
		}
		return out
	}
	// A one-task request goes as the single shape and its end names no
	// entry, yet it answers entry 1, as its unreported and refused results
	// say. add already refused an entry past the request.
	end := func(c lib.ChildResult) lib.ScriptChildResult {
		entry := c.Entry
		if entry == 0 && len(w.asked) == 1 {
			entry = 1
		}
		return lib.ScriptChildResult{Entry: entry, Target: target(w.addresseeOf(c)), State: plainState(c.State), Text: childText(scrub, c.Text)}
	}
	if len(w.entries) == len(w.got) {
		byEntry := make(map[int]lib.ChildResult, len(w.got))
		for _, c := range w.got {
			byEntry[c.Entry] = c
		}
		for i, e := range w.asked {
			if c, ok := byEntry[i+1]; ok {
				out = append(out, end(c))
				continue
			}
			out = append(out, lib.ScriptChildResult{Entry: i + 1, Target: target(e.Addressee), State: lib.ScriptChildUnreported})
		}
		return out
	}
	for _, c := range w.sortedEnds() {
		out = append(out, end(c))
	}
	for range w.outstanding() {
		out = append(out, lib.ScriptChildResult{State: lib.ScriptChildUnreported})
	}
	return out
}

// scriptDelegator is one script run's side of the socket: the run's
// advertised targets, its rounds, the live round's wait and the waits
// blocked on it. Only its own goroutine touches it (run).
type scriptDelegator struct {
	a         *adapter
	ctx       context.Context
	targets   lib.DelegateTargets
	reserveAt time.Time

	roundsUsed int
	wait       *childWait
	results    []lib.ScriptChildResult
	waiters    []chan lib.ScriptDelegateReply
	reserve    *time.Timer
	reserveC   <-chan time.Time
}

// scriptDelegateReserveAt is when a delegating script's deadline reserve
// starts: the reserve's length before the end of the bound the kill timer
// uses (scriptRun.boundFrom), so the reserve falls inside the run however
// tight the task's deadline is.
func scriptDelegateReserveAt(sr *scriptRun, start time.Time) time.Time {
	bound := sr.boundFrom(start)
	return start.Add(bound - childWaitReserve(bound))
}

// startScriptDelegate opens the script's delegate directory and starts its
// delegator. It returns sr with the socket and the targets file in its
// environment, and what ends both: the delegator first, answering every wait,
// then the listener and the directory. The end is safe to call more than
// once. The deadline reserve is measured against the script's own bound,
// which is what ends it.
func (a *adapter) startScriptDelegate(ctx context.Context, origin *lib.Envelope, sr *scriptRun, start time.Time) (*scriptRun, func(), error) {
	root := a.cfg.ScriptDelegateRoot
	if root == "" {
		root = filepath.Dir(a.cfg.DelegateSocket)
	}
	d, err := openScriptDelegateDir(root, origin, a.log)
	if err != nil {
		return nil, nil, err
	}
	a.log.Info("script's delegate socket opened")
	var targets lib.DelegateTargets
	if t := scriptDelegateTargetsOf(origin).DelegateTargets; t != nil {
		targets = *t
	}
	s := &scriptDelegator{a: a, ctx: ctx, targets: targets, reserveAt: scriptDelegateReserveAt(sr, start)}
	stop, stopped := make(chan struct{}), make(chan struct{})
	go func() {
		defer close(stopped)
		s.run(d.asks, stop)
	}()
	run := *sr
	run.env = append(slices.Clone(sr.env), EnvDelegateSocket+"="+d.socket, lib.EnvScriptDelegateTargetsFile+"="+d.targetsFile)
	var once sync.Once
	end := func() {
		once.Do(func() {
			close(stop)
			<-stopped
			if err := d.close(); err != nil {
				a.log.Warn("script's delegate directory not removed", "err", err)
				return
			}
			a.log.Info("script's delegate socket closed and its directory removed")
		})
	}
	return &run, end, nil
}

// run serves the script's requests and the round's ends until stop.
func (s *scriptDelegator) run(asks <-chan scriptAsk, stop <-chan struct{}) {
	defer func() {
		if s.reserve != nil {
			s.reserve.Stop()
		}
	}()
	for {
		select {
		case ask := <-asks:
			s.take(ask)
		case end := <-s.a.childCh:
			s.end(end)
		case <-s.reserveC:
			s.reserveC = nil
			s.deliver("deadline-reserve")
		case <-stop:
			for _, w := range s.waiters {
				w <- lib.ScriptDelegateReply{Message: scriptDelegateEnded}
			}
			s.waiters = nil
			return
		}
	}
}

func (s *scriptDelegator) take(ask scriptAsk) {
	switch ask.req.Kind {
	case "":
		ask.reply <- s.delegate(ask.req.DelegateRequest)
	case lib.ScriptDelegateKindWait:
		switch {
		case s.wait == nil:
			ask.reply <- lib.ScriptDelegateReply{Message: refuseScriptWaitNoRound}
		case s.wait.delivered:
			ask.reply <- lib.ScriptDelegateReply{OK: true, Message: "delivered", Results: s.results}
		default:
			s.waiters = append(s.waiters, ask.reply)
		}
	default:
		ask.reply <- lib.ScriptDelegateReply{Message: fmt.Sprintf(refuseScriptUnknownKind, truncate(ask.req.Kind, otherRoundRefusalLogCap))}
	}
}

// delegate publishes one round, held to the bounds supervise holds a model
// task's to: one live round, the rounds advertised, none after the reserve's
// time, and the script-only check.
func (s *scriptDelegator) delegate(req lib.DelegateRequest) lib.ScriptDelegateReply {
	refuse := func(msg string) lib.ScriptDelegateReply { return lib.ScriptDelegateReply{Message: msg} }
	switch {
	case s.wait != nil && !s.wait.delivered:
		return refuse(refuseScriptRoundLive)
	case s.roundsUsed >= s.targets.Rounds():
		return refuse(fmt.Sprintf(refuseScriptRoundsUsed, s.targets.Rounds()))
	case !time.Now().Before(s.reserveAt):
		return refuse(refuseScriptNoTime)
	}
	if why := validateScriptDelegate(req, s.targets); why != "" {
		return refuse(why)
	}
	if err := s.a.publishDelegate(s.ctx, req); err != nil {
		s.a.log.Warn("script delegate artifact publish failed", "err", err)
		return refuse(refuseScriptPublishFailed)
	}
	s.roundsUsed++
	s.wait, s.results = newChildWait(req, s.roundsUsed), nil
	s.reserve = time.NewTimer(max(time.Until(s.reserveAt), 0))
	s.reserveC = s.reserve.C
	line := delegatedTo(req)
	s.a.log.Info("script delegation published; the script may wait on its children", "tasks", len(s.wait.asked), "delegated", line)
	return lib.ScriptDelegateReply{OK: true, Message: line}
}

// end takes one message from the gateway, as supervise does: a refusal of
// the live round settles it (a busy one gives its round back), a child's end
// is counted, and the last one settles the round.
func (s *scriptDelegator) end(end childEnd) {
	if s.wait == nil || s.wait.delivered {
		s.a.log.Warn("child result with no open wait dropped")
		return
	}
	if end.refusal != nil {
		if !s.wait.refusalEnds(*end.refusal) {
			s.a.log.Info("delegation refusal for another round dropped; the wait goes on",
				"round", roundOf(end.refusal.Round), "waitRound", s.wait.round)
			return
		}
		s.wait.refusal = end.refusal
		if end.refusal.Busy && s.roundsUsed > 0 {
			s.roundsUsed--
		}
		s.deliver("refused")
		return
	}
	if !s.wait.add(*end.result) {
		return
	}
	if s.wait.complete() {
		s.deliver("complete")
	}
}

// deliver settles the live round once and answers every wait on it. A round
// that minted children is closed on the gateway, as a model's delivery
// closes it, so a later child's answer isn't left to this task.
func (s *scriptDelegator) deliver(why string) {
	if s.wait == nil || s.wait.delivered {
		return
	}
	s.wait.delivered = true
	if s.reserve != nil {
		s.reserve.Stop()
		s.reserveC = nil
	}
	if s.wait.refusal == nil {
		s.a.publishWaitClosed(s.wait.round)
	}
	s.results = s.wait.scriptResults(s.a.scrub)
	s.a.log.Info("script's delegated round settled", "why", why,
		"results", len(s.wait.got), "asked", len(s.wait.asked), "refused", s.wait.refusal != nil)
	for _, w := range s.waiters {
		w <- lib.ScriptDelegateReply{OK: true, Message: why, Results: s.results}
	}
	s.waiters = nil
}
