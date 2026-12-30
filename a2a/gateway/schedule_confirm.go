package gateway

// The schedule tool's create and update (scheduling-on-profiles.md section 6;
// decided on #4685, I-411 and I-453). Neither writes on the tool call: the
// gateway proposes the exact schedule (confirm.go, Propose), and the person's
// confirm commits it here (commitScheduleProposal). The commit reads the
// proposal record alone, never the tool call's arguments, so what is written
// is what the person saw and confirmed, and the creator stamped is the
// record's requester, whom the confirm's press already matched.
//
// Admission bounds who may stamp a creator (the creator policy lets only the
// namespace's listed A2A gateway set the creator keys on create, and keep them
// unchanged on update, #9233); the operator's reconciler bounds which stamps
// count (a provenance that isn't the live policy's uid reads NeedsAdoption).

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"sort"
	"strings"
	"sync"
	"time"
	"unicode/utf8"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/robfig/cron/v3"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/util/validation"
)

const (
	// agentScheduleCreatedUnderPolicyAnnotation is the creator's provenance:
	// the creator admission policy's uid when the creator was stamped.
	agentScheduleCreatedUnderPolicyAnnotation = "kubeagents.x-k8s.io/created-under-policy"
	// scheduleCanonicalVersion is the canonical form's version, carried in
	// the form itself so a commit never reads a form it doesn't know.
	scheduleCanonicalVersion = 1
	// scheduleProposedText is create's and update's answer once the card is
	// posted.
	scheduleProposedText = "I've posted the exact schedule for you to confirm. Nothing is written until you confirm it on the card."
)

// The AgentSchedule CRD's limits on what a schedule of the tool's writes
// (k8s-operator/api/v1alpha1/agentschedule_types.go): checked here so a
// change the API server would refuse is never put to the person to confirm.
const (
	scheduleMaxScheduleLen = 128
	scheduleMaxPromptLen   = 16384
	scheduleMaxProfileLen  = 63
	scheduleMaxParameters  = 16
	scheduleMaxSkills      = 16
)

// scheduleContent is what a person's create or update sets: the content
// fields of an AgentSchedule's spec, and its name.
type scheduleContent struct {
	Name            string
	Schedule        string
	Prompt          string
	Profile         string
	Parameters      map[string]string
	Skills          []string
	DeliveryMode    string
	SilentWhenClean *bool
}

// scheduleCanonical is the proposal's exact change, as stored and hashed.
type scheduleCanonical struct {
	Version  int                   `json:"version"`
	Action   string                `json:"action"`
	Metadata scheduleCanonicalMeta `json:"metadata"`
	Spec     scheduleCanonicalSpec `json:"spec"`
}

type scheduleCanonicalMeta struct {
	Name string `json:"name"`
	// Generation is the spec generation an update was read at. Not the
	// resourceVersion: the operator's status writes move that every pass,
	// and would void nearly every confirm; the generation moves only when
	// the spec does.
	Generation int64 `json:"generation,omitempty"`
	// UID is the schedule an update was read from, so a schedule deleted
	// and created again under the name is not the one confirmed.
	UID string `json:"uid,omitempty"`
}

type scheduleCanonicalSpec struct {
	Schedule   string                     `json:"schedule"`
	Prompt     string                     `json:"prompt"`
	ProfileRef scheduleCanonicalProfile   `json:"profileRef"`
	Parameters map[string]string          `json:"parameters,omitempty"`
	Skills     []string                   `json:"skills,omitempty"`
	Delivery   *scheduleCanonicalDelivery `json:"delivery,omitempty"`
}

type scheduleCanonicalProfile struct {
	Name string `json:"name"`
}

type scheduleCanonicalDelivery struct {
	Mode            string `json:"mode,omitempty"`
	SilentWhenClean *bool  `json:"silentWhenClean,omitempty"`
}

// scheduleWriteArguments is what create and update read from the tool call.
type scheduleWriteArguments struct {
	Name       string  `json:"name"`
	Schedule   *string `json:"schedule"`
	Prompt     *string `json:"prompt"`
	ProfileRef *struct {
		Name string `json:"name"`
	} `json:"profileRef"`
	Parameters map[string]string `json:"parameters"`
	Skills     []string          `json:"skills"`
	Delivery   *struct {
		Mode            *string `json:"mode"`
		SilentWhenClean *bool   `json:"silentWhenClean"`
	} `json:"delivery"`
}

// normalizeScheduleText is the one form a text field is shown, hashed and
// written in: line ends as LF, no-break spaces as spaces, soft hyphens gone,
// and no trailing space on any line or around the whole.
func normalizeScheduleText(s string) string {
	s = strings.ReplaceAll(s, "\r\n", "\n")
	s = strings.ReplaceAll(s, "\r", "\n")
	s = strings.ReplaceAll(s, "\u00a0", " ")
	s = strings.ReplaceAll(s, "\u00ad", "")
	lines := strings.Split(s, "\n")
	for i := range lines {
		lines[i] = strings.TrimRight(lines[i], " \t")
	}
	return strings.TrimSpace(strings.Join(lines, "\n"))
}

// scheduleContentRefusal is why c can't be proposed, or "".
func scheduleContentRefusal(c scheduleContent) string {
	switch {
	case c.Name == "":
		return "the schedule needs a name"
	case len(validation.IsDNS1123Label(c.Name)) > 0:
		return "the name must be lowercase letters, digits and '-', at most 63 characters"
	case len(strings.Fields(c.Schedule)) != 5 || c.Schedule != strings.Join(strings.Fields(c.Schedule), " "):
		return "the schedule must be a 5-field cron expression in UTC, single-spaced"
	case !isASCII(c.Schedule):
		return "the schedule must be plain ASCII"
	case len(c.Schedule) > scheduleMaxScheduleLen:
		return fmt.Sprintf("the schedule must be at most %d characters", scheduleMaxScheduleLen)
	case c.Prompt == "":
		return "the schedule needs a prompt: what each run is asked to do"
	case utf8.RuneCountInString(c.Prompt) > scheduleMaxPromptLen:
		return fmt.Sprintf("the prompt must be at most %d characters", scheduleMaxPromptLen)
	case c.Profile == "" || len(c.Profile) > scheduleMaxProfileLen || len(validation.IsDNS1123Subdomain(c.Profile)) > 0:
		return fmt.Sprintf("the schedule needs the name of the AgentProfile each run uses: lowercase letters, digits, '-' and '.', at most %d characters", scheduleMaxProfileLen)
	case len(c.Parameters) > scheduleMaxParameters:
		return fmt.Sprintf("a schedule takes at most %d parameters", scheduleMaxParameters)
	case len(c.Skills) > scheduleMaxSkills:
		return fmt.Sprintf("a schedule names at most %d skills", scheduleMaxSkills)
	case c.DeliveryMode != "" && c.DeliveryMode != "chat" && c.DeliveryMode != "local":
		return "delivery mode must be chat or local"
	}
	if why := scheduleCronRefusal(c.Schedule, scheduleNow()); why != "" {
		return why
	}
	for k, v := range c.Parameters {
		if k == "stream" {
			// A user schedule writes no report stream, so it can never
			// claim a built-in audit's (scheduling-on-profiles.md section 1).
			return "a schedule of yours can't set the stream parameter"
		}
		if !proposalKeyShape(k) {
			return fmt.Sprintf("the parameter name %q must be letters, digits, '-' and '_'", k)
		}
		if v == "" {
			return fmt.Sprintf("the parameter %q has no value", k)
		}
	}
	seen := map[string]bool{}
	for _, s := range c.Skills {
		if s == "" {
			return "a skill name is empty"
		}
		if seen[s] {
			return fmt.Sprintf("the skill %q is named twice", s)
		}
		seen[s] = true
	}
	return ""
}

// scheduleCronRefusal is why the operator wouldn't read expr as a schedule,
// or "": it parses as the operator's parseAgentSchedule does (robfig cron's
// standard five fields, no time zone prefix), and some date must match it,
// as the operator's accept checks (the 30th of February never comes).
func scheduleCronRefusal(expr string, now time.Time) string {
	if strings.Contains(expr, "TZ=") {
		return "the schedule is read in UTC and takes no time zone prefix"
	}
	sched, err := cron.ParseStandard(expr)
	if err != nil {
		return fmt.Sprintf("the schedule isn't a cron expression the operator reads: %v", err)
	}
	if sched.Next(now).IsZero() {
		return "no date ever matches the schedule"
	}
	return ""
}

// scheduleParameterKeyCollision is why params can't be proposed because two
// of its names are one name once normalized, or "". Which value would
// survive the merge is random, so the call is refused rather than one
// dropped.
func scheduleParameterKeyCollision(params map[string]string) string {
	seen := make(map[string]string, len(params))
	for k := range params {
		n := normalizeScheduleText(k)
		if other, ok := seen[n]; ok {
			return fmt.Sprintf("the parameter names %q and %q are the same name once spacing is set aside; send one", other, k)
		}
		seen[n] = k
	}
	return ""
}

func isASCII(s string) bool {
	for i := 0; i < len(s); i++ {
		if s[i] >= utf8.RuneSelf {
			return false
		}
	}
	return true
}

// contentFromSchedule is u's current content.
func contentFromSchedule(u *unstructured.Unstructured) scheduleContent {
	c := scheduleContent{Name: u.GetName()}
	c.Schedule, _, _ = unstructured.NestedString(u.Object, "spec", "schedule")
	c.Prompt, _, _ = unstructured.NestedString(u.Object, "spec", "prompt")
	c.Profile, _, _ = unstructured.NestedString(u.Object, "spec", "profileRef", "name")
	if p, ok, _ := unstructured.NestedStringMap(u.Object, "spec", "parameters"); ok && len(p) > 0 {
		c.Parameters = p
	}
	if s, ok, _ := unstructured.NestedStringSlice(u.Object, "spec", "skills"); ok && len(s) > 0 {
		c.Skills = s
	}
	c.DeliveryMode, _, _ = unstructured.NestedString(u.Object, "spec", "delivery", "mode")
	if b, ok, _ := unstructured.NestedBool(u.Object, "spec", "delivery", "silentWhenClean"); ok {
		c.SilentWhenClean = &b
	}
	return c
}

// applyScheduleArguments is base with args laid over it, every text field
// normalized.
func applyScheduleArguments(base scheduleContent, args scheduleWriteArguments) scheduleContent {
	c := base
	if args.Schedule != nil {
		c.Schedule = *args.Schedule
	}
	if args.Prompt != nil {
		c.Prompt = *args.Prompt
	}
	if args.ProfileRef != nil {
		c.Profile = args.ProfileRef.Name
	}
	if args.Parameters != nil {
		c.Parameters = args.Parameters
	}
	if args.Skills != nil {
		c.Skills = args.Skills
	}
	if args.Delivery != nil {
		if args.Delivery.Mode != nil {
			c.DeliveryMode = *args.Delivery.Mode
		}
		if args.Delivery.SilentWhenClean != nil {
			v := *args.Delivery.SilentWhenClean
			c.SilentWhenClean = &v
		}
	}
	c.Schedule = normalizeScheduleText(c.Schedule)
	c.Prompt = normalizeScheduleText(c.Prompt)
	c.Profile = normalizeScheduleText(c.Profile)
	c.DeliveryMode = normalizeScheduleText(c.DeliveryMode)
	if len(c.Parameters) > 0 {
		p := make(map[string]string, len(c.Parameters))
		for k, v := range c.Parameters {
			p[normalizeScheduleText(k)] = normalizeScheduleText(v)
		}
		c.Parameters = p
	} else {
		c.Parameters = nil
	}
	if len(c.Skills) > 0 {
		s := make([]string, len(c.Skills))
		for i, v := range c.Skills {
			s[i] = normalizeScheduleText(v)
		}
		c.Skills = s
	} else {
		c.Skills = nil
	}
	return c
}

// canonicalSchedule is c's canonical bytes for action, with the spec
// generation an update was read at.
func canonicalSchedule(action string, c scheduleContent, generation int64, uid string) ([]byte, error) {
	form := scheduleCanonical{
		Version:  scheduleCanonicalVersion,
		Action:   action,
		Metadata: scheduleCanonicalMeta{Name: c.Name, Generation: generation, UID: uid},
		Spec: scheduleCanonicalSpec{
			Schedule:   c.Schedule,
			Prompt:     c.Prompt,
			ProfileRef: scheduleCanonicalProfile{Name: c.Profile},
			Parameters: c.Parameters,
			Skills:     c.Skills,
		},
	}
	if c.DeliveryMode != "" || c.SilentWhenClean != nil {
		form.Spec.Delivery = &scheduleCanonicalDelivery{Mode: c.DeliveryMode, SilentWhenClean: c.SilentWhenClean}
	}
	// encoding/json writes struct fields in declaration order and map keys
	// sorted, so the same content always gives the same bytes.
	return json.Marshal(form)
}

// parseScheduleCanonical reads a stored proposal's change, refusing a form
// it doesn't know.
func parseScheduleCanonical(raw []byte) (scheduleCanonical, error) {
	var form scheduleCanonical
	dec := json.NewDecoder(strings.NewReader(string(raw)))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&form); err != nil {
		return form, fmt.Errorf("the proposal's change is not a schedule: %w", err)
	}
	if form.Version != scheduleCanonicalVersion {
		return form, fmt.Errorf("the proposal's change is form %d, not %d", form.Version, scheduleCanonicalVersion)
	}
	if form.Action != scheduleActionCreate && form.Action != scheduleActionUpdate {
		return form, fmt.Errorf("the proposal's change is %q, not create or update", form.Action)
	}
	if form.Action == scheduleActionUpdate && (form.Metadata.Generation <= 0 || form.Metadata.UID == "") {
		return form, errors.New("the proposal's update names no schedule and version it was read at")
	}
	return form, nil
}

// contentOfCanonical is form's content.
func contentOfCanonical(form scheduleCanonical) scheduleContent {
	c := scheduleContent{
		Name: form.Metadata.Name, Schedule: form.Spec.Schedule, Prompt: form.Spec.Prompt,
		Profile: form.Spec.ProfileRef.Name, Parameters: form.Spec.Parameters, Skills: form.Spec.Skills,
	}
	if form.Spec.Delivery != nil {
		c.DeliveryMode = form.Spec.Delivery.Mode
		c.SilentWhenClean = form.Spec.Delivery.SilentWhenClean
	}
	return c
}

// scheduleProposalLabels names a schedule proposal's card and every field on
// it.
func scheduleProposalLabels(canonical []byte) ProposalLabels {
	l := ProposalLabels{Headline: "Create this schedule?", Keys: map[string]string{
		"version":                       "Form",
		"action":                        "Change",
		"metadata.name":                 "Name",
		"metadata.generation":           "Version it was read at",
		"metadata.uid":                  "Schedule ID",
		"spec.schedule":                 "When (cron, UTC)",
		"spec.prompt":                   "Prompt each run is given",
		"spec.profileRef.name":          "AgentProfile",
		"spec.skills":                   "Skill",
		"spec.delivery.mode":            "Delivery",
		"spec.delivery.silentWhenClean": "Silent when clean",
	}}
	form, err := parseScheduleCanonical(canonical)
	if err != nil {
		return l
	}
	if form.Action == scheduleActionUpdate {
		l.Headline = "Change this schedule to the following?"
	}
	keys := make([]string, 0, len(form.Spec.Parameters))
	for k := range form.Spec.Parameters {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	for _, k := range keys {
		l.Keys["spec.parameters."+k] = "Parameter " + k
	}
	return l
}

// scheduleConfirmReady reports whether create and update can be proposed:
// the kind is registered (only while this replica serves the schedule asks)
// and the creator policy's uid is known, without which no stamp would count.
func (g *Gateway) scheduleConfirmReady() bool {
	if g.cfg.CreatorPolicyUID == "" {
		return false
	}
	_, ok := g.proposalKind(ProposalSchedule)
	return ok
}

// registerScheduleProposals makes schedule proposals confirmable while ctx
// lasts: the commit hook runs where the asks are served, on the elected
// gateway, and nowhere after it loses the lease. The returned channel closes
// once the unregister goroutine has finished (or immediately if the kind was
// not registered).
func (g *Gateway) registerScheduleProposals(ctx context.Context) <-chan struct{} {
	done := make(chan struct{})
	if g.cfg.CreatorPolicyUID == "" {
		g.log.Info("schedule create and update stay refused: the creator policy's uid isn't known to this gateway", "env", EnvCreatorPolicyUID)
		close(done)
		return done
	}
	g.proposals.mu.Lock()
	g.scheduleKindGeneration++
	generation := g.scheduleKindGeneration
	g.proposals.mu.Unlock()
	g.RegisterProposalKind(ProposalSchedule, g.commitScheduleProposal, scheduleProposalLabels)
	go func() {
		defer close(done)
		<-ctx.Done()
		g.proposals.mu.Lock()
		defer g.proposals.mu.Unlock()
		// A quick re-election registers again before this one's lease
		// ends are seen: only the registration still current is removed.
		if g.scheduleKindGeneration == generation {
			delete(g.proposals.kinds, ProposalSchedule)
		}
	}()
	return done
}

// scheduleConfirmAllowedOn is whether a schedule's create or update may be
// put to the person to confirm in conversation, and if not, the one line the
// tool answers instead. It is the one place that choice lives. Every
// conversation may, the A2A door (MCP send_message) included, where the card
// goes out as text and the confirm is typed: the maintainers decided MCP is
// not a lesser access path than chat, and a chat reader can be an agent too.
// The confirm binds the presser to the verified requester on every path.
func scheduleConfirmAllowedOn(conversation string) (bool, string) {
	_ = conversation
	return true, ""
}

// scheduleCall is who asks, in which task and conversation.
type scheduleCall struct {
	requester    TaskRequester
	taskID       string
	conversation string
}

// proposeScheduleWrite answers create or update: it checks the change,
// builds its canonical form and proposes it to the person.
func (g *Gateway) proposeScheduleWrite(ctx context.Context, call scheduleCall, action string, raw json.RawMessage) lib.ScheduleAnswer {
	if !g.scheduleConfirmReady() {
		return scheduleRefused(lib.ScheduleCodeConfirmNotAvailable, scheduleConfirmNotAvailableText)
	}
	if ok, line := scheduleConfirmAllowedOn(call.conversation); !ok {
		return scheduleRefused(lib.ScheduleCodeConfirmNotAvailable, line)
	}
	var args scheduleWriteArguments
	if len(raw) > 0 {
		if err := json.Unmarshal(raw, &args); err != nil {
			return scheduleRefused(lib.ScheduleCodeInvalid, "the arguments are not well formed")
		}
	}
	var items []unstructured.Unstructured
	var base scheduleContent
	var generation int64
	var uid string
	switch action {
	case scheduleActionCreate:
		// Only a create reads every schedule: the cap and a free name.
		var err error
		items, err = g.scheduleStore.List(ctx)
		if err != nil {
			g.log.Warn("schedule list failed", lib.LogKeyTask, call.taskID, "action", action, "err", err)
			return scheduleRefused(lib.ScheduleCodeNotAvailable, "your schedules could not be read")
		}
		if reason := scheduleCapRefusal(items, call.requester); reason != "" {
			return scheduleRefused(lib.ScheduleCodeRefused, reason)
		}
		base = scheduleContent{Name: normalizeScheduleText(args.Name)}
	case scheduleActionUpdate:
		if args.Name == "" {
			return scheduleRefused(lib.ScheduleCodeInvalid, "update needs a name")
		}
		u, err := g.scheduleStore.Get(ctx, args.Name)
		if err != nil && !apierrors.IsNotFound(err) {
			// A failed read says nothing about whose the schedule is, so it
			// is told apart from a missing or another person's schedule.
			g.log.Warn("schedule read failed", lib.LogKeyTask, call.taskID, "action", action, "name", args.Name, "err", err)
			return scheduleRefused(lib.ScheduleCodeNotAvailable, "your schedule could not be read; nothing was proposed")
		}
		if err != nil || u == nil || !scheduleOwnedBy(u, call.requester) {
			return scheduleRefused(lib.ScheduleCodeNotFound, scheduleNotYoursText)
		}
		if reason := scheduleAdoptionRefusal(u, g.cfg.CreatorPolicyUID); reason != "" {
			return scheduleRefused(lib.ScheduleCodeRefused, reason)
		}
		base = contentFromSchedule(u)
		generation, uid = u.GetGeneration(), string(u.GetUID())
		if generation <= 0 || uid == "" {
			return scheduleRefused(lib.ScheduleCodeNotAvailable, "the schedule's version could not be read; nothing was proposed")
		}
	}
	if reason := scheduleParameterKeyCollision(args.Parameters); reason != "" {
		return scheduleRefused(lib.ScheduleCodeInvalid, reason)
	}
	c := applyScheduleArguments(base, args)
	if action == scheduleActionCreate {
		c.Name = base.Name
	}
	if reason := scheduleContentRefusal(c); reason != "" {
		return scheduleRefused(lib.ScheduleCodeInvalid, reason)
	}
	if action == scheduleActionCreate {
		for i := range items {
			if items[i].GetName() == c.Name {
				return scheduleRefused(lib.ScheduleCodeRefused, "a schedule with that name already exists; pick another name")
			}
		}
	}
	canonical, err := canonicalSchedule(action, c, generation, uid)
	if err != nil {
		return scheduleRefused(lib.ScheduleCodeNotAvailable, "the schedule could not be put into its confirm form")
	}
	if _, err := g.Propose(ctx, ProposalSchedule, call.requester, call.taskID, call.conversation, canonical); err != nil {
		var refused *ProposalRefusedError
		switch {
		case errors.Is(err, ErrProposalsUnavailable):
			return scheduleRefused(lib.ScheduleCodeConfirmNotAvailable, scheduleConfirmNotAvailableText)
		case errors.As(err, &refused):
			return scheduleRefused(lib.ScheduleCodeInvalid, refused.Reason)
		default:
			g.log.Warn("schedule proposal failed", lib.LogKeyTask, call.taskID, "err", err, "conversation", call.conversation)
			return scheduleRefused(lib.ScheduleCodeNotAvailable, "the schedule could not be put to you to confirm just now; nothing was written")
		}
	}
	return scheduleOK(scheduleProposedText, map[string]string{"name": c.Name, "action": action})
}

// scheduleAdoptionRefusal is why the gateway won't update u, a person's own
// schedule, or "": its creator wasn't stamped under the live creator policy,
// so it reads NeedsAdoption, and the policy refuses the gateway re-stamping
// a creator on update.
func scheduleAdoptionRefusal(u *unstructured.Unstructured, policyUID string) string {
	if u.GetAnnotations()[agentScheduleCreatedUnderPolicyAnnotation] != policyUID {
		return "this schedule's creator predates the creator policy now in force, so it can't be changed from chat; delete it and create it again"
	}
	return ""
}

// commitScheduleProposal applies a confirmed schedule proposal. It reads the
// record alone: the content and action from its canonical bytes, the creator
// from its requester. It re-checks what may have moved since the proposal
// (the cap, ownership and provenance, the name being free), then writes with
// the gateway's own account: create only creates, and update writes only
// while the spec is at the generation the proposal was read at, over the
// resourceVersion it reads now (the API server's precondition between the
// read and the write).
func (g *Gateway) commitScheduleProposal(ctx context.Context, p Proposal) CommitOutcome {
	form, err := parseScheduleCanonical(p.Canonical)
	if err != nil {
		g.log.Warn("schedule proposal not committed", "proposal", p.ID, "err", err)
		return CommitOutcome{Line: "Not changed: the proposal isn't a schedule this gateway can write."}
	}
	notDone := "Not created: "
	if form.Action == scheduleActionUpdate {
		notDone = "Not changed: "
	}
	if g.scheduleStore == nil || g.cfg.CreatorPolicyUID == "" {
		return CommitOutcome{Line: notDone + "this install doesn't serve the schedule tool now."}
	}
	if p.Requester.Backend == "" || p.Requester.Subject == "" {
		return CommitOutcome{Line: notDone + "the proposal names no one to stamp as its creator."}
	}
	c := contentOfCanonical(form)
	if reason := scheduleContentRefusal(c); reason != "" {
		return CommitOutcome{Line: notDone + reason + "."}
	}
	ctx, cancel := context.WithTimeout(ctx, scheduleAskTimeout)
	defer cancel()
	switch form.Action {
	case scheduleActionCreate:
		// One requester's creates one at a time: two confirms in different
		// conversations could each count under the cap and both write.
		unlock := g.lockScheduleCommits(p.Requester)
		defer unlock()
		items, err := g.scheduleStore.List(ctx)
		if err != nil {
			g.log.Warn("schedule list failed", "action", form.Action, "proposal", p.ID, "name", c.Name, "err", err)
			return CommitOutcome{Line: notDone + "your schedules could not be read."}
		}
		if reason := scheduleCapRefusal(items, p.Requester); reason != "" {
			return CommitOutcome{Line: notDone + reason + "."}
		}
		u := newUserSchedule(c, p.Requester, g.cfg.CreatorPolicyUID)
		if err := g.scheduleStore.Create(ctx, u); err != nil {
			if apierrors.IsAlreadyExists(err) {
				return CommitOutcome{Line: notDone + "a schedule with that name exists now."}
			}
			g.log.Warn("schedule create failed", "proposal", p.ID, "name", c.Name, "err", err)
			return CommitOutcome{Line: notDone + "the schedule could not be written."}
		}
		g.log.Info("schedule created from a confirmed proposal", "proposal", p.ID, "name", c.Name, "requester", p.Requester.Subject, "backend", p.Requester.Backend)
		return CommitOutcome{Done: true, Line: fmt.Sprintf("✅ Created schedule %s.", c.Name)}
	default:
		u, err := g.scheduleStore.Get(ctx, c.Name)
		if err != nil && !apierrors.IsNotFound(err) {
			g.log.Warn("schedule read failed", "action", form.Action, "proposal", p.ID, "name", c.Name, "err", err)
			return CommitOutcome{Line: notDone + "your schedule could not be read."}
		}
		if err != nil || u == nil || !scheduleOwnedBy(u, p.Requester) {
			return CommitOutcome{Line: notDone + "no schedule of yours has that name now."}
		}
		if string(u.GetUID()) != form.Metadata.UID {
			return CommitOutcome{Line: notDone + "the schedule was deleted and created again after it was proposed; ask again."}
		}
		if u.GetGeneration() != form.Metadata.Generation {
			return CommitOutcome{Line: notDone + "the schedule changed after it was proposed; ask again."}
		}
		if reason := scheduleAdoptionRefusal(u, g.cfg.CreatorPolicyUID); reason != "" {
			return CommitOutcome{Line: notDone + reason + "."}
		}
		setScheduleContent(u, c)
		if err := g.scheduleStore.Update(ctx, u); err != nil {
			g.log.Warn("schedule update failed", "proposal", p.ID, "name", c.Name, "err", err)
			switch {
			case apierrors.IsConflict(err) || apierrors.IsNotFound(err):
				return CommitOutcome{Line: notDone + "the schedule changed after it was proposed; ask again."}
			case apierrors.IsForbidden(err) || apierrors.IsInvalid(err):
				return CommitOutcome{Line: notDone + "the cluster refused the change."}
			default:
				return CommitOutcome{Line: notDone + "the schedule could not be written."}
			}
		}
		g.log.Info("schedule changed from a confirmed proposal", "proposal", p.ID, "name", c.Name, "requester", p.Requester.Subject, "backend", p.Requester.Backend)
		return CommitOutcome{Done: true, Line: fmt.Sprintf("✅ Changed schedule %s.", c.Name)}
	}
}

// lockScheduleCommits takes requester's commit lock, returning its release.
func (g *Gateway) lockScheduleCommits(requester TaskRequester) func() {
	m, _ := g.scheduleCommitLocks.LoadOrStore(requester.Backend+"\x00"+requester.Subject, &sync.Mutex{})
	mu := m.(*sync.Mutex)
	mu.Lock()
	return mu.Unlock
}

// newUserSchedule is a new user schedule with content c, its creator
// requester and its provenance policyUID.
func newUserSchedule(c scheduleContent, requester TaskRequester, policyUID string) *unstructured.Unstructured {
	u := &unstructured.Unstructured{Object: map[string]any{
		"apiVersion": agentScheduleOwnerAPIGroup + "/v1alpha1",
		"kind":       "AgentSchedule",
		"metadata":   map[string]any{"name": c.Name},
		"spec":       map[string]any{},
	}}
	u.SetAnnotations(map[string]string{
		agentScheduleCreatedByBackendAnnotation:   requester.Backend,
		agentScheduleCreatedBySubjectAnnotation:   requester.Subject,
		agentScheduleCreatedUnderPolicyAnnotation: policyUID,
	})
	setScheduleContent(u, c)
	return u
}

// setScheduleContent writes c's content fields into u's spec, and nothing
// else: the name, annotations, labels and every other spec field stay.
func setScheduleContent(u *unstructured.Unstructured, c scheduleContent) {
	_ = unstructured.SetNestedField(u.Object, c.Schedule, "spec", "schedule")
	_ = unstructured.SetNestedField(u.Object, c.Prompt, "spec", "prompt")
	_ = unstructured.SetNestedField(u.Object, c.Profile, "spec", "profileRef", "name")
	if len(c.Parameters) > 0 {
		_ = unstructured.SetNestedStringMap(u.Object, c.Parameters, "spec", "parameters")
	} else {
		unstructured.RemoveNestedField(u.Object, "spec", "parameters")
	}
	if len(c.Skills) > 0 {
		_ = unstructured.SetNestedStringSlice(u.Object, c.Skills, "spec", "skills")
	} else {
		unstructured.RemoveNestedField(u.Object, "spec", "skills")
	}
	// Only the two delivery fields a person sets: the rest of delivery
	// (jobKey) stays as it is.
	if c.DeliveryMode != "" {
		_ = unstructured.SetNestedField(u.Object, c.DeliveryMode, "spec", "delivery", "mode")
	} else {
		unstructured.RemoveNestedField(u.Object, "spec", "delivery", "mode")
	}
	if c.SilentWhenClean != nil {
		_ = unstructured.SetNestedField(u.Object, *c.SilentWhenClean, "spec", "delivery", "silentWhenClean")
	} else {
		unstructured.RemoveNestedField(u.Object, "spec", "delivery", "silentWhenClean")
	}
	if d, ok, _ := unstructured.NestedMap(u.Object, "spec", "delivery"); ok && len(d) == 0 {
		unstructured.RemoveNestedField(u.Object, "spec", "delivery")
	}
}
