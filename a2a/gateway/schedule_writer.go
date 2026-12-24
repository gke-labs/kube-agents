package gateway

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"time"

	"github.com/nats-io/nats.go"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/dynamic"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/taskcred"
)

// The schedule tool's writer (cron epic #4685, piece 4; decided on #4685,
// I-162 A, and I-453 A). The credential broker relays each schedule tool call
// here (lib.ScheduleAsk, on lib.ScheduleAskSubject(<calling pod>)), and the
// gateway, on the elected replica only, decides it: it verifies the caller's
// credential itself, with its own keys, and acts on AgentSchedules with its
// own ServiceAccount.
//
// It answers only a reply subject lib.ValidScheduleReplySubject accepts: NATS
// doesn't check a request's reply-to against the asker's grants, so any other
// reply subject could aim the gateway's answer at a subject its wider grants
// reach. Such an ask is dropped unanswered.
//
// Every action needs all of these, each checked here, never taken from the
// broker: the credential verifies (the session-signing key the gateway holds,
// or a task-signing public key it was given) and is claims-only, so interactive
// is true and it names a requester (taskcred.Claims.ClaimsOnly); its bound pod
// is the pod the ask's subject names; and its task is live in the gateway's
// own records, with the same requester: a session turn credential's turn is
// the conversation's active, undetached turn, and the turn's record still
// holds that credential (the turn's end clears it, so a revoked credential
// fails here); a profile task's credential's task is neither terminal nor
// canceled. That last check closes the copied-credential case: a credential
// is useful only while its own task runs.
//
// The actions act on the requester's own schedules alone: a user schedule
// (not a built-in: no builtin origin label and no PlatformAgent controller)
// whose creator annotations name the verified requester. Create and update
// only propose: the write happens when the person confirms the exact
// schedule (I-453 A, schedule_confirm.go), and nothing is written before.

const (
	// scheduleAskRetry paces the subscription's retries.
	scheduleAskRetry = 10 * time.Second
	// scheduleAskTimeout bounds one ask's handling.
	scheduleAskTimeout = 10 * time.Second
	// scheduleAsksInFlight caps the asks handled at once, across every pod.
	scheduleAsksInFlight = 16
	// ScheduleCapPerRequester is how many user schedules one person may have
	// (scheduleCapRefusal), checked when create is proposed and again when it is
	// confirmed.
	ScheduleCapPerRequester = 20
)

// The schedule actions (schedule_tool.VERBS).
const (
	scheduleActionList    = "list"
	scheduleActionGet     = "get"
	scheduleActionHistory = "history"
	scheduleActionCreate  = "create"
	scheduleActionUpdate  = "update"
	scheduleActionPause   = "pause"
	scheduleActionResume  = "resume"
	scheduleActionDelete  = "delete"
	scheduleActionRun     = "run"
)

// scheduleConfirmNotAvailableText is create's and update's answer while this
// gateway can't put a change to the person to confirm: the schedule kind
// isn't registered on it (it isn't the replica serving the asks) or it
// doesn't know the creator policy's uid.
const scheduleConfirmNotAvailableText = "creating or changing a schedule needs your explicit confirm of the exact schedule, and this gateway can't ask for that confirm right now; nothing was written. Listing, running, pausing, resuming and deleting your own schedules still work."

// scheduleNow is the clock run's active-run check reads; tests replace it.
var scheduleNow = time.Now

// scheduleRunToken is a fresh run-now token: unique per call, so a second
// run asks for a second run rather than repeating the first token.
func scheduleRunToken() string {
	var b [8]byte
	_, _ = rand.Read(b[:])
	return fmt.Sprintf("chat-%d-%s", scheduleNow().UTC().Unix(), hex.EncodeToString(b[:]))
}

// scheduleRunLostGrace mirrors the operator's agentScheduleLostGrace
// (k8s-operator/internal/controller/agentschedule_controller.go): how long
// past its deadline a run stays in status.activeTaskID before the operator
// settles it Lost. Until then the operator joins a run-now to that run, so
// no new run starts. The a2a module can't import the operator's package, so
// the two must move together.
const scheduleRunLostGrace = 5 * time.Minute

// scheduleActiveRun is the run in flight on u, as the operator still holds
// it: the status's activeTaskID, accepted at activeTaskStartedAt, until
// activeTaskDeadlineSeconds plus scheduleRunLostGrace after that, which is
// when the operator settles it Lost and a run-now can start a new run.
func scheduleActiveRun(u *unstructured.Unstructured, now time.Time) (taskID string, started time.Time, ok bool) {
	taskID, _, _ = unstructured.NestedString(u.Object, "status", "activeTaskID")
	if taskID == "" {
		return "", time.Time{}, false
	}
	startedRaw, _, _ := unstructured.NestedString(u.Object, "status", "activeTaskStartedAt")
	started, err := time.Parse(time.RFC3339, startedRaw)
	if err != nil {
		// A run is in flight but its start can't be read: treat it as active,
		// since the operator joins a run-now to it anyway.
		return taskID, time.Time{}, true
	}
	deadline, found, _ := unstructured.NestedInt64(u.Object, "status", "activeTaskDeadlineSeconds")
	if found && deadline > 0 && !now.Before(started.Add(time.Duration(deadline)*time.Second+scheduleRunLostGrace)) {
		return "", time.Time{}, false
	}
	return taskID, started, true
}

// The operator's Accepted condition and the reasons the run check reads
// (k8s-operator/internal/controller/agentschedule_controller.go). This
// operator fires no user schedule: user runs come from Track 7's fire path
// (#5624), which it doesn't send yet. Until then an admitted user schedule
// reads UserSchedulesDeferred with status False, and the operator records a
// run-now on it as handled without starting a run (ignoreUserRunNow).
const (
	scheduleConditionAccepted       = "Accepted"
	scheduleReasonUserAdmitted      = "UserSchedulesDeferred"
	scheduleReasonNeedsAdoption     = "NeedsAdoption"
	scheduleReasonProfileNotFound   = "ProfileNotFound"
	scheduleReasonUserLimitExceeded = "UserLimitExceeded"
	scheduleReasonPolicyMissing     = "CreatorPolicyMissing"
)

// scheduleRunAdmissionRefusal is why a run-now on u, the person's own
// schedule, would be ignored by the operator, or "". Its creator must have
// been stamped under the live creator policy, and the operator's Accepted
// condition must say True for u's current spec: that is the only state in
// which the operator fires on a run-now. Anything else is refused, with
// nothing written: a False condition with its reason, a condition from an
// earlier generation or none at all (the operator hasn't read the schedule
// as it is yet), and UserSchedulesDeferred, which an admitted user schedule
// reads while this release fires no user schedule. When the operator fires
// user schedules, it reads Accepted True and a run goes through.
func scheduleRunAdmissionRefusal(u *unstructured.Unstructured, policyUID string) string {
	if u.GetAnnotations()[agentScheduleCreatedUnderPolicyAnnotation] != policyUID {
		return "this schedule's creator predates the creator policy now in force, so it doesn't run; delete it and create it again, then ask for a run"
	}
	conditions, _, _ := unstructured.NestedSlice(u.Object, "status", "conditions")
	for _, raw := range conditions {
		c, ok := raw.(map[string]any)
		if !ok || c["type"] != scheduleConditionAccepted {
			continue
		}
		if g, ok := c["observedGeneration"].(int64); ok && g != 0 && g != u.GetGeneration() {
			return scheduleRunUnreadText
		}
		if c["status"] == "True" {
			return ""
		}
		reason, _ := c["reason"].(string)
		switch reason {
		case scheduleReasonUserAdmitted:
			return "user schedules don't run yet in this release: the operator admits this schedule but doesn't start runs of user schedules, so a run asked for now wouldn't start; nothing was asked for"
		case scheduleReasonNeedsAdoption:
			return "this schedule isn't admitted: its creator wasn't stamped under the creator policy in force, so it doesn't run; delete it and create it again, then ask for a run"
		case scheduleReasonProfileNotFound:
			return "this schedule isn't admitted: the AgentProfile it names doesn't exist, so it doesn't run; update it to name a profile that does, then ask for a run"
		case scheduleReasonUserLimitExceeded:
			return "this schedule isn't admitted: it's past a limit on user schedules (it fires more often than every 5 minutes, or the install already has its most), so it doesn't run; look at its history for which, change or delete it, then ask for a run"
		case scheduleReasonPolicyMissing:
			return "no user schedule runs on this install right now: the creator admission policy isn't in place; an administrator needs to restore it, and nothing was asked for"
		case "":
			return "this schedule isn't admitted, so a run asked for now wouldn't start; look at its history for why, then ask for a run"
		default:
			return fmt.Sprintf("this schedule isn't admitted (%s), so a run asked for now wouldn't start; look at its history for why, fix it, then ask for a run", reason)
		}
	}
	return scheduleRunUnreadText
}

// scheduleRunUnreadText is run's answer while the operator hasn't read the
// schedule as it is now: no Accepted condition yet, or one from an earlier
// spec.
const scheduleRunUnreadText = "the operator hasn't read this schedule as it is now, so it can't say whether a run would start; nothing was asked for; ask again in a minute"

// scheduleRunActiveText is run's answer while a run is still in flight,
// with nothing written.
func scheduleRunActiveText(name, taskID string, started time.Time) string {
	when := "earlier"
	if !started.IsZero() {
		when = started.UTC().Format(time.RFC3339)
	}
	return fmt.Sprintf("A run of %s is already going (started %s, task %s), so no second run starts.", name, when, taskID)
}

// scheduleNotYoursText is the one answer for a schedule that doesn't exist, a
// built-in, and another person's: the caller learns nothing about which.
const scheduleNotYoursText = "no schedule of yours has that name"

// scheduleAskBusyText answers an ask that arrives while the same pod's last
// ask is still being handled, or while the gateway is at its bound.
const scheduleAskBusyText = "another schedule call from this session is still being handled; try again in a moment"

// scheduleStore is the AgentSchedules of the gateway's namespace.
type scheduleStore interface {
	List(ctx context.Context) ([]unstructured.Unstructured, error)
	Get(ctx context.Context, name string) (*unstructured.Unstructured, error)
	Update(ctx context.Context, u *unstructured.Unstructured) error
	// Create creates u, and fails if its name is taken: never an upsert.
	Create(ctx context.Context, u *unstructured.Unstructured) error
	Delete(ctx context.Context, name string, uid types.UID, resourceVersion string) error
}

// dynamicScheduleStore is scheduleStore over the API, as the gateway's own
// ServiceAccount.
type dynamicScheduleStore struct{ r dynamic.ResourceInterface }

func newDynamicScheduleStore(client dynamic.Interface, namespace string) dynamicScheduleStore {
	return dynamicScheduleStore{r: client.Resource(agentScheduleGVR).Namespace(namespace)}
}

func (s dynamicScheduleStore) List(ctx context.Context) ([]unstructured.Unstructured, error) {
	l, err := s.r.List(ctx, metav1.ListOptions{})
	if err != nil {
		return nil, err
	}
	return l.Items, nil
}

func (s dynamicScheduleStore) Get(ctx context.Context, name string) (*unstructured.Unstructured, error) {
	return s.r.Get(ctx, name, metav1.GetOptions{})
}

func (s dynamicScheduleStore) Update(ctx context.Context, u *unstructured.Unstructured) error {
	_, err := s.r.Update(ctx, u, metav1.UpdateOptions{})
	return err
}

func (s dynamicScheduleStore) Create(ctx context.Context, u *unstructured.Unstructured) error {
	_, err := s.r.Create(ctx, u, metav1.CreateOptions{})
	return err
}

func (s dynamicScheduleStore) Delete(ctx context.Context, name string, uid types.UID, resourceVersion string) error {
	return s.r.Delete(ctx, name, metav1.DeleteOptions{Preconditions: &metav1.Preconditions{UID: &uid, ResourceVersion: &resourceVersion}})
}

// warnTaskSigningKeysInvalid logs, once each time this replica starts
// serving schedule asks, that A2A_TASK_SIGNING_PUBLIC_KEYS was set but didn't
// parse, so the writer verifies session turn credentials alone and refuses
// every task credential. It fails closed either way; the line only makes the
// lost task-credential path visible. The parse error itself quotes the
// variable's value, so it isn't logged: the line names the variable alone.
func (g *Gateway) warnTaskSigningKeysInvalid() {
	if g.cfg.TaskSigningPublicKeysInvalid == nil {
		return
	}
	g.log.Warn("the task-signing public keys didn't parse; the schedule writer verifies session turn credentials alone and refuses every task credential",
		"env", EnvTaskSigningPublicKeys)
}

var errScheduleAskRefused = errors.New("the server refused the schedule ask subscription (permissions violation)")

// startScheduleAsks subscribes to every schedule ask on the elected gateway.
// RunWith runs only while this replica holds the lease, and ctx ends when it
// loses it, so the subscription is the leader's alone and drains on handover.
func (g *Gateway) startScheduleAsks(ctx context.Context) {
	g.warnTaskSigningKeysInvalid()
	g.registerScheduleProposals(ctx)
	inFlight := newSessionCredentialAsks(scheduleAsksInFlight)
	denied := make(chan struct{}, 1)
	remove := g.client.OnAsyncError(func(err error) {
		if isScheduleAskRefusal(err) {
			select {
			case denied <- struct{}{}:
			default:
			}
		}
	})
	go func() {
		defer remove()
		for {
			select {
			case <-denied:
			default:
			}
			sub, err := g.client.SubscribeCore(lib.ScheduleAskWildcard, func(m *nats.Msg) {
				pod, err := lib.ParseScheduleAskSubject(m.Subject)
				if err != nil || !lib.ValidScheduleReplySubject(m.Reply) {
					g.log.Info("schedule ask dropped: no pod, or no reply subject in the schedule reply namespace", "subject", m.Subject)
					return
				}
				if !inFlight.take(pod) {
					// Answered at once, never dropped: nothing on the schedule
					// path asks again, so a dropped ask would hang the caller
					// for the relay's whole timeout and read as unanswered.
					// The answer is cheap and starts no goroutine, so a pod
					// flooding its subject still costs no slot.
					g.log.Info("schedule ask turned away: the pod's last ask is still in hand, or the gateway is at its bound", "pod", pod)
					if data, err := json.Marshal(scheduleRefused(lib.ScheduleCodeNotAvailable, scheduleAskBusyText)); err == nil {
						if err := m.Respond(data); err != nil {
							g.log.Warn("schedule answer failed", "pod", pod, "err", err)
						}
					}
					return
				}
				go g.respondScheduleAsk(inFlight, pod, func() lib.ScheduleAnswer {
					return g.handleScheduleAsk(ctx, pod, m.Data)
				}, m.Respond)
			})
			if err == nil {
				select {
				case <-ctx.Done():
					sub.Stop()
					return
				case <-denied:
					sub.Stop()
					err = errScheduleAskRefused
				}
			}
			g.log.Warn("schedule ask subscription failed; retrying", "err", err, "in", scheduleAskRetry)
			select {
			case <-ctx.Done():
				return
			case <-time.After(scheduleAskRetry):
			}
		}
	}()
}

// respondScheduleAsk runs handle for one schedule ask whose slot in inFlight
// was already acquired for pod, releases that slot before calling respond, and
// guards the release with a once-only defer so panics or early returns still
// free the slot once without stealing a slot later re-acquired for pod.
func (g *Gateway) respondScheduleAsk(inFlight *sessionCredentialAsks, pod string, handle func() lib.ScheduleAnswer, respond func([]byte) error) {
	released := false
	release := func() {
		if !released {
			released = true
			inFlight.release(pod)
		}
	}
	defer release()
	ans := handle()
	data, err := json.Marshal(ans)
	if err != nil {
		g.log.Warn("schedule answer not encodable", "pod", pod, "err", err)
		return
	}
	// Release the pod's slot before publishing the reply so a caller that sends
	// its next ask as soon as it reads the reply does not race with defer
	// release() and get turned away as busy.
	release()
	if err := respond(data); err != nil {
		g.log.Warn("schedule answer failed", "pod", pod, "err", err)
	}
}

func isScheduleAskRefusal(err error) bool {
	if err == nil {
		return false
	}
	text := err.Error()
	return (errors.Is(err, nats.ErrPermissionViolation) || strings.Contains(text, "Permissions Violation")) &&
		strings.Contains(text, "Subscription to \""+lib.ScheduleAskWildcard+"\"")
}

func scheduleRefused(code, text string) lib.ScheduleAnswer {
	return lib.ScheduleAnswer{Code: code, Text: text}
}

// scheduleArguments is what the actions served here read: the name.
type scheduleArguments struct {
	Name string `json:"name"`
}

// handleScheduleAsk decides one ask from pod.
func (g *Gateway) handleScheduleAsk(ctx context.Context, pod string, data []byte) lib.ScheduleAnswer {
	ask, err := lib.ParseScheduleAsk(data)
	if err != nil {
		return scheduleRefused(lib.ScheduleCodeInvalid, "the call is not well formed")
	}
	if !g.cfg.MintRunClaims || g.scheduleStore == nil {
		return scheduleRefused(lib.ScheduleCodeNotAvailable, "this install doesn't serve the schedule tool")
	}
	ctx, cancel := context.WithTimeout(ctx, scheduleAskTimeout)
	defer cancel()
	now := time.Now()
	claims, session, err := g.verifyScheduleCredential(ask.Credential, now)
	if err != nil {
		g.log.Warn("schedule ask refused: the credential doesn't verify", "pod", pod, "err", err)
		return scheduleRefused(lib.ScheduleCodeRefused, "your credential doesn't verify")
	}
	requester := TaskRequester{}
	if claims.Requester != nil {
		requester = TaskRequester{Backend: claims.Requester.Backend, Subject: claims.Requester.Subject}
	}
	// The caller's own task, from its verified credential: every line from
	// here on is of that task's ask.
	logArgs := []any{lib.LogKeyTask, claims.Task, "jti", claims.ID, "requester", requester.Subject, "backend", requester.Backend, "pod", pod, "action", ask.Action}
	if reason := scheduleCallerRefusal(claims, pod); reason != "" {
		g.log.Warn("schedule ask refused", append(logArgs, "reason", reason)...)
		return scheduleRefused(lib.ScheduleCodeRefused, reason)
	}
	conversation, reason := g.scheduleTaskRefusal(ctx, claims, session, pod)
	if reason != "" {
		g.log.Warn("schedule ask refused", append(logArgs, "reason", reason)...)
		return scheduleRefused(lib.ScheduleCodeRefused, reason)
	}
	if ask.Action == scheduleActionCreate || ask.Action == scheduleActionUpdate {
		call := scheduleCall{requester: requester, taskID: claims.Task, conversation: conversation}
		ans := g.proposeScheduleWrite(ctx, call, ask.Action, ask.Arguments)
		g.log.Info("schedule ask answered", append(logArgs, "code", ans.Code)...)
		return ans
	}
	var args scheduleArguments
	if len(ask.Arguments) > 0 {
		if err := json.Unmarshal(ask.Arguments, &args); err != nil {
			return scheduleRefused(lib.ScheduleCodeInvalid, "the arguments are not well formed")
		}
	}
	ans := g.scheduleAction(ctx, requester, claims.Task, ask.Action, args)
	g.log.Info("schedule ask answered", append(logArgs, "name", args.Name, "code", ans.Code)...)
	return ans
}

// scheduleCallerRefusal is why claims may not call the tool from pod, or "".
func scheduleCallerRefusal(c taskcred.Claims, pod string) string {
	switch {
	case !c.ClaimsOnly(nil):
		// Claims-only is what a person's own turn that names no cluster
		// gets: interactive true and a requester. nil: the gateway holds no
		// tier table, so ReportTier is the unattended tier it knows, as in
		// the Verify it checked the credential with; the minter already
		// refuses interactive at any unattended tier. Anything else (a report,
		// a repository-read or a targeted credential, a child's) is not a
		// person asking.
		return "only a person's own turn may use the schedule tool"
	case !c.Interactive:
		return "only a person's own turn may use the schedule tool"
	case c.Requester == nil || c.Requester.Backend == "" || c.Requester.Subject == "":
		return "the credential names no requester"
	case c.Pod == "" || c.Pod != pod:
		return "the credential isn't bound to the calling pod"
	}
	return ""
}

// scheduleTaskRefusal is why claims' task isn't live in the gateway's own
// records, or "": see the file's comment.
func (g *Gateway) scheduleTaskRefusal(ctx context.Context, c taskcred.Claims, session bool, pod string) (string, string) {
	const notLive = "the credential's turn isn't live"
	key, err := g.lookupTaskSession(ctx, c.Task)
	if err != nil {
		return "", "the turn could not be read"
	}
	if key == "" {
		return "", notLive
	}
	rec, err := g.reg.Get(ctx, key)
	if err != nil {
		return "", "the turn could not be read"
	}
	if rec == nil {
		return "", notLive
	}
	i := -1
	for j := range rec.Tasks {
		if rec.Tasks[j].ID == c.Task {
			i = j
			break
		}
	}
	if i < 0 || rec.Tasks[i].TerminalObserved || rec.Tasks[i].Canceled {
		return "", notLive
	}
	if r := rec.Tasks[i].Requester; r == nil || r.Backend != c.Requester.Backend || r.Subject != c.Requester.Subject {
		return "", notLive
	}
	if session {
		if rec.ActiveTask == nil || rec.ActiveTask.TaskID != c.Task || rec.ActiveTask.Detached {
			return "", notLive
		}
		if cred := rec.Tasks[i].SessionCredential; cred == nil || cred.ID != c.ID {
			return "", "the credential was revoked"
		}
		if sessionTurnCredentialPod(rec, pod) != pod {
			return "", "the credential isn't bound to the calling pod"
		}
	}
	return key, ""
}

// verifyScheduleCredential verifies token with the gateway's own keys: its
// session-signing key's public half (a session turn credential), else the
// task-signing public keys it was given (a dispatcher's claims-only
// credential). session says which. No key that verifies it is an error.
func (g *Gateway) verifyScheduleCredential(token string, now time.Time) (taskcred.Claims, bool, error) {
	// An unusable lifetime ceiling refuses every credential, as the session
	// credential mint and the auth callout do: never the default in its place.
	if g.cfg.TaskCredentialMaxLifetimeInvalid != nil {
		return taskcred.Claims{}, false, fmt.Errorf("%s is unusable: %w", EnvTaskCredentialMaxLifetime, g.cfg.TaskCredentialMaxLifetimeInvalid)
	}
	maxLifetime := g.cfg.TaskCredentialMaxLifetime
	if maxLifetime < 0 {
		return taskcred.Claims{}, false, fmt.Errorf("%s is negative", EnvTaskCredentialMaxLifetime)
	}
	if maxLifetime == 0 {
		maxLifetime = taskcred.DefaultMaxLifetime
	}
	var errs []error
	if g.cfg.SessionSigningSeedFile != "" {
		pub, err := g.schedulePub.get(g.cfg.SessionSigningSeedFile)
		if err == nil {
			var keys taskcred.SessionKeys
			if keys, err = taskcred.ParseSessionKeys(pub); err == nil {
				var c taskcred.Claims
				if c, err = taskcred.VerifySession(token, keys, now, maxLifetime, taskcred.Skew); err == nil {
					return c, true, nil
				}
			}
		}
		errs = append(errs, fmt.Errorf("as a session turn credential: %w", err))
	}
	if len(g.cfg.TaskSigningPublicKeys) > 0 {
		c, err := taskcred.Verify(token, g.cfg.TaskSigningPublicKeys, taskcred.AudienceCredentialProxy, now, maxLifetime, taskcred.Skew)
		if err == nil {
			return c, false, nil
		}
		errs = append(errs, fmt.Errorf("as a task credential: %w", err))
	}
	if len(errs) == 0 {
		return taskcred.Claims{}, false, errors.New("this gateway holds no key that verifies a schedule tool credential")
	}
	return taskcred.Claims{}, false, errors.Join(errs...)
}

// sessionPubCache holds the session-signing seed's public half, so an ask
// doesn't read and parse the private seed each time. It's derived again only
// when the seed file changes (its modification time or size), since the
// kubelet swaps the file when the Secret rotates.
type sessionPubCache struct {
	mu      sync.Mutex
	path    string
	modTime time.Time
	size    int64
	pub     string
}

func (c *sessionPubCache) get(path string) (string, error) {
	fi, err := os.Stat(filepath.Clean(path))
	if err != nil {
		return "", fmt.Errorf("%s: stat the session-signing seed: %w", EnvSessionSigningSeedFile, err)
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.pub != "" && c.path == path && c.modTime.Equal(fi.ModTime()) && c.size == fi.Size() {
		return c.pub, nil
	}
	pub, err := sessionSigningPublic(path)
	if err != nil {
		return "", err
	}
	c.path, c.modTime, c.size, c.pub = path, fi.ModTime(), fi.Size(), pub
	return pub, nil
}

// sessionSigningPublic is the public half of the session-signing seed at
// path. The seed's bytes are zeroed and the key pair wiped on every way out.
func sessionSigningPublic(path string) (string, error) {
	seed, err := os.ReadFile(filepath.Clean(path))
	if err != nil {
		return "", fmt.Errorf("%s: read the session-signing seed: %w", EnvSessionSigningSeedFile, err)
	}
	defer clear(seed)
	kp, err := taskcred.ParseSigningKey(bytes.TrimSpace(seed))
	if err != nil {
		return "", fmt.Errorf("%s: %w", EnvSessionSigningSeedFile, err)
	}
	defer kp.Wipe()
	return kp.PublicKey()
}

// scheduleIsBuiltin says u is, or could be, a built-in: either mark counts,
// so a schedule half-marked as one is never treated as a user schedule here.
func scheduleIsBuiltin(u *unstructured.Unstructured) bool {
	return u.GetLabels()[agentScheduleOriginLabel] == lib.TriggerOriginBuiltin || controlledByAPlatformAgent(u.GetOwnerReferences())
}

// scheduleOwnedBy says u is requester's own user schedule.
func scheduleOwnedBy(u *unstructured.Unstructured, requester TaskRequester) bool {
	if scheduleIsBuiltin(u) {
		return false
	}
	a := u.GetAnnotations()
	return requester.Backend != "" && requester.Subject != "" &&
		a[agentScheduleCreatedByBackendAnnotation] == requester.Backend &&
		a[agentScheduleCreatedBySubjectAnnotation] == requester.Subject
}

// scheduleCapRefusal is why requester may not have another schedule, given
// the user schedules in the namespace, or "".
func scheduleCapRefusal(items []unstructured.Unstructured, requester TaskRequester) string {
	n := 0
	for i := range items {
		if scheduleOwnedBy(&items[i], requester) {
			n++
		}
	}
	if n >= ScheduleCapPerRequester {
		return fmt.Sprintf("you have %d schedules, the most one person may have (%d); delete one first", n, ScheduleCapPerRequester)
	}
	return ""
}

// scheduleSummary is one schedule as list, get and the write actions show it.
type scheduleSummary struct {
	Name     string         `json:"name"`
	Schedule string         `json:"schedule,omitempty"`
	Profile  string         `json:"profile,omitempty"`
	Suspend  bool           `json:"suspend"`
	Spec     map[string]any `json:"spec,omitempty"`
	Status   map[string]any `json:"status,omitempty"`
}

func summarize(u *unstructured.Unstructured, withSpec, withStatus bool) scheduleSummary {
	s := scheduleSummary{Name: u.GetName()}
	s.Schedule, _, _ = unstructured.NestedString(u.Object, "spec", "schedule")
	s.Profile, _, _ = unstructured.NestedString(u.Object, "spec", "profileRef", "name")
	s.Suspend, _, _ = unstructured.NestedBool(u.Object, "spec", "suspend")
	if withSpec {
		s.Spec, _, _ = unstructured.NestedMap(u.Object, "spec")
	}
	if withStatus {
		s.Status, _, _ = unstructured.NestedMap(u.Object, "status")
	}
	return s
}

func scheduleOK(text string, result any) lib.ScheduleAnswer {
	data, err := json.Marshal(result)
	if err != nil {
		return scheduleRefused(lib.ScheduleCodeNotAvailable, "the answer could not be encoded")
	}
	return lib.ScheduleAnswer{Code: lib.ScheduleCodeOK, Text: text, Result: data}
}

// scheduleAction serves action for requester, who the caller's checks
// already verified.
func (g *Gateway) scheduleAction(ctx context.Context, requester TaskRequester, taskID, action string, args scheduleArguments) lib.ScheduleAnswer {
	switch action {
	case scheduleActionCreate, scheduleActionUpdate:
		// Proposed, never written here (proposeScheduleWrite).
		return scheduleRefused(lib.ScheduleCodeConfirmNotAvailable, scheduleConfirmNotAvailableText)
	case scheduleActionList:
		items, err := g.scheduleStore.List(ctx)
		if err != nil {
			g.log.Warn("schedule list failed", lib.LogKeyTask, taskID, "action", action, "err", err)
			return scheduleRefused(lib.ScheduleCodeNotAvailable, "your schedules could not be read")
		}
		out := []scheduleSummary{}
		for i := range items {
			if scheduleOwnedBy(&items[i], requester) {
				out = append(out, summarize(&items[i], false, false))
			}
		}
		sort.Slice(out, func(a, b int) bool { return out[a].Name < out[b].Name })
		return scheduleOK(fmt.Sprintf("%d schedule(s) of yours", len(out)), out)
	case scheduleActionGet, scheduleActionHistory, scheduleActionRun, scheduleActionPause, scheduleActionResume, scheduleActionDelete:
	default:
		return scheduleRefused(lib.ScheduleCodeInvalid, fmt.Sprintf("unknown action %q", action))
	}
	if args.Name == "" {
		return scheduleRefused(lib.ScheduleCodeInvalid, fmt.Sprintf("%s needs a name", action))
	}
	u, err := g.scheduleStore.Get(ctx, args.Name)
	if err != nil && !apierrors.IsNotFound(err) {
		// A failed read is not a missing schedule: logged, and answered as
		// unreadable rather than as not the person's.
		g.log.Warn("schedule read failed", lib.LogKeyTask, taskID, "action", action, "name", args.Name, "err", err)
		return scheduleRefused(lib.ScheduleCodeNotAvailable, "your schedule could not be read; nothing was done")
	}
	if err != nil || u == nil || !scheduleOwnedBy(u, requester) {
		// A missing schedule, a built-in and another person's all answer
		// the same, so a name says nothing about which.
		return scheduleRefused(lib.ScheduleCodeNotFound, scheduleNotYoursText)
	}
	switch action {
	case scheduleActionGet:
		return scheduleOK("your schedule", summarize(u, true, false))
	case scheduleActionHistory:
		return scheduleOK("your schedule's run history", summarize(u, false, true))
	case scheduleActionDelete:
		if err := g.scheduleStore.Delete(ctx, u.GetName(), u.GetUID(), u.GetResourceVersion()); err != nil {
			g.log.Warn("schedule delete failed", lib.LogKeyTask, taskID, "action", action, "name", u.GetName(), "err", err)
			return scheduleRefused(lib.ScheduleCodeNotAvailable, "the schedule could not be deleted; it may have changed, so look again")
		}
		return scheduleOK("deleted", map[string]string{"name": u.GetName()})
	case scheduleActionRun:
		// One run now: the run-now annotation alone, on the person's own
		// schedule, over the resourceVersion it was read at. The creator
		// policy admits exactly that change from the listed gateway. A run
		// still in flight is answered here, with nothing written.
		// A schedule the operator doesn't admit has its run-now recorded as
		// handled and ignored (ignoreUserRunNow), so run would promise a
		// run that never starts: refused here, with nothing written.
		if g.cfg.CreatorPolicyUID == "" {
			return scheduleRefused(lib.ScheduleCodeNotAvailable, "this gateway doesn't know the creator policy in force, so it can't tell whether your schedule would run; nothing was asked for")
		}
		if reason := scheduleRunAdmissionRefusal(u, g.cfg.CreatorPolicyUID); reason != "" {
			return scheduleRefused(lib.ScheduleCodeRefused, reason)
		}
		if running, started, active := scheduleActiveRun(u, scheduleNow()); active {
			return scheduleRefused(lib.ScheduleCodeRefused, scheduleRunActiveText(u.GetName(), running, started))
		}
		annotations := u.GetAnnotations()
		if annotations == nil {
			annotations = map[string]string{}
		}
		// The run-now annotation (agentScheduleRunNowAnnotation) asks the
		// operator for one run now; the creator admission policy lets the
		// namespace's listed gateway change it alone on a creator-named
		// schedule (#9233).
		annotations[agentScheduleRunNowAnnotation] = scheduleRunToken()
		u.SetAnnotations(annotations)
		if err := g.scheduleStore.Update(ctx, u); err != nil {
			g.log.Warn("schedule run-now write failed", lib.LogKeyTask, taskID, "action", action, "name", u.GetName(), "err", err)
			return scheduleRefused(lib.ScheduleCodeNotAvailable, "the run could not be asked for; the schedule may have changed, so look again")
		}
		return scheduleOK("a run was asked for; it starts shortly", map[string]string{"name": u.GetName()})
	case scheduleActionPause, scheduleActionResume:
		suspend := action == scheduleActionPause
		if err := unstructured.SetNestedField(u.Object, suspend, "spec", "suspend"); err != nil {
			return scheduleRefused(lib.ScheduleCodeNotAvailable, "the schedule could not be changed")
		}
		if err := g.scheduleStore.Update(ctx, u); err != nil {
			g.log.Warn("schedule suspend write failed", lib.LogKeyTask, taskID, "action", action, "name", u.GetName(), "err", err)
			return scheduleRefused(lib.ScheduleCodeNotAvailable, "the schedule could not be changed; it may have changed, so look again")
		}
		return scheduleOK(map[bool]string{true: "paused", false: "resumed"}[suspend], summarize(u, false, false))
	default:
		return scheduleRefused(lib.ScheduleCodeInvalid, fmt.Sprintf("unknown action %q", action))
	}
}
