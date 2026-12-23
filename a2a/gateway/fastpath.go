package gateway

import (
	"cmp"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"slices"
	"strings"
	"time"
	"unicode/utf8"

	"github.com/nats-io/nats.go/jetstream"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/chatmsg"
	"github.com/gke-labs/kube-agents/a2a/lib/chattext"
)

// Deterministic gateway fast-path (docs/designs/spec-chatops-gateway.md):
// answers unambiguous bare slash commands (/version, /model, /clusters,
// /schedules, /overnight) and tightly anchored single-intent factual questions
// directly from authoritative state the gateway already holds, without
// starting a session pod or making a model call. Any compound clause,
// troubleshooting/action request, missing or stale local state, or failed read
// falls through untouched to the normal agent route.

const (
	// Fast-path intent kinds, also used as closed metric labels.
	fastPathVersion        = "version"
	fastPathModel          = "model"
	fastPathClusters       = "clusters"
	fastPathSchedules      = "schedules"
	fastPathOvernight      = "overnight"
	fastPathOvernightCrons = "overnight_crons"

	// fastPathReadTimeout bounds any Kubernetes API or NATS KV read made on
	// the fast path so a slow backend falls through instead of stalling a turn.
	fastPathReadTimeout = 3 * time.Second
	// fastPathOvernightWindow is the lookback window for overnight report
	// summaries; 24 hours covers overnight across time zones.
	fastPathOvernightWindow = 24 * time.Hour
	// fastPathMaxInputLen caps natural-language input considered for exact
	// single-intent matching; longer messages are composed asks and fall through.
	fastPathMaxInputLen = 96

	// Formatting and scan caps keeping chat replies bounded and readable.
	fastPathClustersPageMax    = 200
	fastPathClustersInlineMax  = 25
	fastPathSchedulesInlineMax = 20
	fastPathOvernightInlineMax = 15
	fastPathReportScanMax      = 200
	fastPathSnippetRunes       = 120
	fastPathDigestPreviewLen   = 12
	fastPathJSONNull           = "null"
	fastPathTildeFence         = "~~~"

	// PlatformAgent and AgentSchedule JSON field keys read by fast-path handlers.
	fastPathFieldSpec            = "spec"
	fastPathFieldStatus          = "status"
	fastPathFieldDeployment      = "deployment"
	fastPathFieldTag             = "tag"
	fastPathFieldMode            = "mode"
	fastPathFieldInference       = "inference"
	fastPathFieldProvider        = "provider"
	fastPathFieldModel           = "model"
	fastPathFieldReasoningEffort = "reasoningEffort"
	fastPathFieldConditions      = "conditions"
	fastPathFieldType            = "type"
	fastPathFieldSchedule        = "schedule"
	fastPathFieldTimeZone        = "timeZone"
	fastPathFieldSuspend         = "suspend"
	fastPathFieldLastOutcome     = "lastOutcome"
	fastPathFieldLastCompletion  = "lastCompletionTime"
	fastPathFieldNextSchedule    = "nextScheduleTime"

	// PlatformAgent CR defaults and condition/status values read for version
	// and model answers (matching a2a/lib/feedbacksummary).
	fastPathDefaultMode      = "next"
	fastPathReadyCondition   = "Ready"
	fastPathConditionTrue    = "True"
	fastPathConditionFalse   = "False"
	fastPathReadyLabel       = "ready"
	fastPathNotReadyLabel    = "not ready"
	fastPathCustomProvider   = "custom"
	fastPathUTCTimeZone      = "UTC"
	fastPathImageTagSep      = ":"
	fastPathImageDigestSep   = "@"
	fastPathImagePathSep     = "/"
	fastPathDigestPrefix     = "sha256:"
	fastPathProviderModelSep = "/"

	// Plain-language fold titles, markdown markers, and notices (no plumbing).
	fastPathBoldMarker           = "**"
	fastPathBulletPrefix         = "• "
	fastPathFoldClusters         = "All clusters"
	fastPathFoldSchedules        = "All schedules"
	fastPathFoldOvernight        = "All runs"
	fastPathCallerRefusalNotice  = "You don't have access to fleet data; ask an admin to add you to the platform allowed-users list or ask from an authorized chat channel."
	fastPathTaintedRefusalNotice = "This thread includes someone without fleet access; start a new thread or DM to check fleet data."
	fastPathTaintedUnknownNotice = "Could not confirm everyone in this thread has fleet access; start a new thread or DM to check fleet data."
	fastPathOvernightNote        = "Covers completed scheduled runs and recorded event reports (filtered low-severity cluster events are not included here)."
	fastPathNoSchedulesNotice    = "No schedules are configured."
	fastPathNoOvernightNotice    = "No scheduled runs or event reports finished in the last 24 hours."
	fastPathNoCronsNotice        = "No scheduled runs finished in the last 24 hours."
	fastPathEllipsis             = "…"
	fastPathAgeJustNow           = "just now"
	fastPathAgeRecent            = "recent"
	fastPathDurationUnderMin     = "<1m"
	fastPathSnippetTrimLeading   = "#*-• "

	// Plain-language labels for schedule states and origins.
	fastPathSchedRunning  = "running now"
	fastPathSchedActive   = "active"
	fastPathSchedPaused   = "paused"
	fastPathOriginBuiltin = "built-in"
	fastPathOriginUser    = "personal"

	// Plain-language cause and state mappings for scheduled/event runs.
	fastPathCauseNoReport      = "no report stored"
	fastPathCauseNoScope       = "no cluster in scope"
	fastPathCauseNoList        = "cluster listing unavailable"
	fastPathStateSubmitted     = "submitted"
	fastPathStateWorking       = "working"
	fastPathStateInputRequired = "waiting for input"
	fastPathStateFailed        = "failed"
	fastPathStateCanceled      = "canceled"
	fastPathStateRejected      = "rejected"
	fastPathStateAuthRequired  = "needs authorization"
	fastPathStateUnknown       = "did not complete"

	// Time units for relative age labels.
	fastPathMinutesPerHour = 60
	fastPathHoursPerDay    = 24
)

// errFastPathReportScanTruncated signals that the bucket holds more keys than
// fastPathReportScanMax and the oldest scanned key is still inside the 24-hour
// window (or lacks a valid timestamp), so the fast-path must fall through
// instead of emitting partial counts.
var errFastPathReportScanTruncated = errors.New("fast-path report scan truncated within window")

// fastPathDisallowedChars immediately disqualify natural-language input from
// fast-path matching: compound clauses, shell syntax, directives, or multi-line
// prompts always route to the agent.
const fastPathDisallowedChars = "\n\r;:|&(["

// fastPathPhrases maps normalized single-intent factual questions (exact match
// after normalizeFastPath) to their fast-path kind. Bare single words such as
// "clusters" or "schedules" are intentionally omitted so choice replies never
// misfire; multi-clause prompts and existing eval prompts never match.
var fastPathPhrases = map[string]string{
	// Version
	"what version of kube agents":                  fastPathVersion,
	"what version of kube agents are you running":  fastPathVersion,
	"what version of kube agents is running":       fastPathVersion,
	"what version of kube agents is this":          fastPathVersion,
	"what version of kube agents is installed":     fastPathVersion,
	"which version of kube agents":                 fastPathVersion,
	"which version of kube agents are you running": fastPathVersion,
	"what kube agents version":                     fastPathVersion,
	"what kube agents version are you running":     fastPathVersion,
	"what kube agents version is running":          fastPathVersion,
	"kube agents version":                          fastPathVersion,
	"what version are you running":                 fastPathVersion,
	"which version are you running":                fastPathVersion,
	"what version is this":                         fastPathVersion,
	"what version is installed":                    fastPathVersion,

	// Model
	"what is model default":            fastPathModel,
	"whats model default":              fastPathModel,
	"what model is model default":      fastPathModel,
	"which model is model default":     fastPathModel,
	"what is the default model":        fastPathModel,
	"whats the default model":          fastPathModel,
	"what model are you using":         fastPathModel,
	"which model are you using":        fastPathModel,
	"what llm are you using":           fastPathModel,
	"what backing model are you using": fastPathModel,

	// Managed clusters
	"what clusters are you running":         fastPathClusters,
	"what clusters are you managing":        fastPathClusters,
	"what clusters are you watching":        fastPathClusters,
	"what clusters are you monitoring":      fastPathClusters,
	"which clusters are you running":        fastPathClusters,
	"which clusters are you managing":       fastPathClusters,
	"which clusters are you watching":       fastPathClusters,
	"which clusters are you monitoring":     fastPathClusters,
	"what gke clusters are you running":     fastPathClusters,
	"what gke clusters are you managing":    fastPathClusters,
	"what gke clusters are you watching":    fastPathClusters,
	"what gke clusters are you monitoring":  fastPathClusters,
	"which gke clusters are you running":    fastPathClusters,
	"which gke clusters are you managing":   fastPathClusters,
	"which gke clusters are you watching":   fastPathClusters,
	"which gke clusters are you monitoring": fastPathClusters,
	"list clusters":                         fastPathClusters,
	"list managed clusters":                 fastPathClusters,
	"list gke clusters":                     fastPathClusters,
	"show clusters":                         fastPathClusters,
	"show managed clusters":                 fastPathClusters,
	"managed clusters":                      fastPathClusters,
	"monitored clusters":                    fastPathClusters,

	// Schedules
	"what schedules are running":     fastPathSchedules,
	"what schedules are active":      fastPathSchedules,
	"what schedules are configured":  fastPathSchedules,
	"what schedules do you have":     fastPathSchedules,
	"which schedules are running":    fastPathSchedules,
	"which schedules are active":     fastPathSchedules,
	"which schedules are configured": fastPathSchedules,
	"list schedules":                 fastPathSchedules,
	"show schedules":                 fastPathSchedules,
	"active schedules":               fastPathSchedules,
	"scheduled jobs":                 fastPathSchedules,
	"what crons are running":         fastPathSchedules,
	"what crons are configured":      fastPathSchedules,
	"list crons":                     fastPathSchedules,

	// Overnight scheduled runs (crons)
	"overnight crons":                   fastPathOvernightCrons,
	"overnight schedules":               fastPathOvernightCrons,
	"what crons ran overnight":          fastPathOvernightCrons,
	"what schedules ran overnight":      fastPathOvernightCrons,
	"what scheduled jobs ran overnight": fastPathOvernightCrons,
	"which crons ran overnight":         fastPathOvernightCrons,
	"which schedules ran overnight":     fastPathOvernightCrons,

	// Overnight general activity (scheduled + event reports)
	"what happened overnight":  fastPathOvernight,
	"overnight summary":        fastPathOvernight,
	"overnight report":         fastPathOvernight,
	"overnight reports":        fastPathOvernight,
	"overnight runs":           fastPathOvernight,
	"what ran overnight":       fastPathOvernight,
	"what happened last night": fastPathOvernight,
}

// fastPathSlashKinds maps bare chattext.IsFastPathCommand words to fast-path
// kinds.
var fastPathSlashKinds = map[string]string{
	fastPathVersion:   fastPathVersion,
	fastPathModel:     fastPathModel,
	fastPathClusters:  fastPathClusters,
	fastPathSchedules: fastPathSchedules,
	fastPathOvernight: fastPathOvernight,
}

// fastPathCauseLabels maps internal scheduled-run cause tokens to plain words.
var fastPathCauseLabels = map[string]string{
	scheduledCauseNoStoredReport:          fastPathCauseNoReport,
	scheduledCauseNoClusterInScope:        fastPathCauseNoScope,
	scheduledCauseScopeListingUnavailable: fastPathCauseNoList,
}

// fastPathStateLabels maps A2A TaskState tokens to plain-language labels so
// kebab-case internal tokens never leak into chat replies.
var fastPathStateLabels = map[lib.TaskState]string{
	lib.StateSubmitted:     fastPathStateSubmitted,
	lib.StateWorking:       fastPathStateWorking,
	lib.StateInputRequired: fastPathStateInputRequired,
	lib.StateFailed:        fastPathStateFailed,
	lib.StateCanceled:      fastPathStateCanceled,
	lib.StateRejected:      fastPathStateRejected,
	lib.StateAuthRequired:  fastPathStateAuthRequired,
}

// fastPathReply carries the headline, structured card detail/fold, and optional
// plain-text body (avoiding duplication when detail and fold overlap).
type fastPathReply struct {
	headline  string
	detail    string
	foldTitle string
	foldText  string
	plainBody string
}

// matchFastPath classifies text as a deterministic fast-path query. Bare slash
// commands match regardless of whether a task is active; single-intent natural
// language phrases match only when no task is actively running (so a follow-up
// never steals a steer).
func matchFastPath(text string, activeRunning bool) (kind string, isSlash bool) {
	if cmd, ok := chattext.IsFastPathCommand(text); ok {
		if k, known := fastPathSlashKinds[cmd]; known {
			return k, true
		}
	}
	if activeRunning {
		return "", false
	}
	trimmed := strings.TrimSpace(text)
	if trimmed == "" || len(trimmed) > fastPathMaxInputLen || strings.ContainsAny(trimmed, fastPathDisallowedChars) {
		return "", false
	}
	if k, ok := fastPathPhrases[normalizeFastPath(trimmed)]; ok {
		return k, false
	}
	return "", false
}

// normalizeFastPath lowercases s, drops apostrophes, turns hyphens and
// underscores into single spaces, treats light punctuation as word separators,
// and collapses whitespace.
func normalizeFastPath(s string) string {
	var b strings.Builder
	lastSpace := true
	for _, r := range strings.ToLower(strings.TrimSpace(s)) {
		switch {
		case (r >= 'a' && r <= 'z') || (r >= '0' && r <= '9'):
			b.WriteRune(r)
			lastSpace = false
		case r == '\'' || r == '’':
			// Drop apostrophes: "what's" -> "whats".
		case r == '-' || r == '_' || r == ' ' || r == '\t' || r == '?' || r == '!' || r == '.' || r == ',':
			if !lastSpace {
				b.WriteRune(' ')
				lastSpace = true
			}
		default:
			// Preserve unexpected symbols so unknown punctuation never collides
			// with a known phrase.
			b.WriteRune(r)
			lastSpace = false
		}
	}
	return strings.TrimSpace(b.String())
}

// tryFastPath answers a matching single-intent factual ask or bare slash
// command deterministically from gateway-local state. Returns true only when a
// reply was posted (answer or slash-command authorization refusal); returning
// false lets routeTurn fall through cleanly to the normal agent route.
func (g *Gateway) tryFastPath(ctx context.Context, rec *SessionRecord, msg InboundMessage, backend string, active *ActiveTask) bool {
	if g.cfg.FastPathOff {
		return false
	}
	if msg.Intent != "" || msg.Profile != "" || msg.ReplyTo != "" || msg.Click ||
		msg.GatewayPressOn != "" || msg.Answer || msg.Quoted != "" || msg.QuotedUnread {
		return false
	}
	activeRunning := active != nil && !active.Detached
	kind, isSlash := matchFastPath(msg.Text, activeRunning)
	if kind == "" {
		return false
	}

	requester := TaskRequester{Backend: backend, Subject: requesterSubject(g.ps, backend, msg.AuthorID)}
	if fastPathRequiresFleetAuth(kind) {
		if refusal := g.fastPathFleetRefusal(rec, requester); refusal != "" {
			g.metrics.fastPathAnswer(kind, fastPathOutcomeRefused)
			g.log.Info("fast-path refused: caller not permitted on fleet data",
				"conversation", rec.Key, "backend", backend, "kind", kind, "slash", isSlash)
			if isSlash {
				g.postMessage(rec.Key, buildFastPathMessage(fastPathReply{headline: refusal}))
				return true
			}
			return false
		}
	}

	now := g.fastPathNow()
	rctx, cancel := context.WithTimeout(ctx, fastPathReadTimeout)
	defer cancel()

	var out OutMessage
	var ok bool
	switch kind {
	case fastPathVersion:
		out, ok = g.fastPathVersionReply(rctx)
	case fastPathModel:
		out, ok = g.fastPathModelReply(rctx)
	case fastPathClusters:
		out, ok = g.fastPathClustersReply(rctx, now)
	case fastPathSchedules:
		out, ok = g.fastPathSchedulesReply(rctx, rec, requester, now)
	case fastPathOvernight:
		out, ok = g.fastPathOvernightReply(rctx, rec, requester, now, false)
	case fastPathOvernightCrons:
		out, ok = g.fastPathOvernightReply(rctx, rec, requester, now, true)
	}
	if !ok {
		g.metrics.fastPathAnswer(kind, fastPathOutcomeFallback)
		g.log.Info("fast-path fallback: authoritative local data unavailable or stale",
			"conversation", rec.Key, "backend", backend, "kind", kind)
		return false
	}

	g.metrics.fastPathAnswer(kind, fastPathOutcomeAnswered)
	g.log.Info("fast-path answered", "conversation", rec.Key, "backend", backend, "kind", kind, "slash", isSlash)
	g.postMessage(rec.Key, out)
	return true
}

func (g *Gateway) fastPathNow() time.Time {
	if g.fastPathClock != nil {
		return g.fastPathClock()
	}
	return time.Now()
}

func fastPathRequiresFleetAuth(kind string) bool {
	return kind != fastPathVersion && kind != fastPathModel
}

// fastPathFleetRefusal enforces the same trusted-human allowlist and A2A-door
// gate that delegation to the platform agent applies: A2A-door callers need an
// explicit allowlist entry (doorUnlisted), every configured platform allowlist
// must include the requester, and prior authors in the conversation must pass
// the same check (delegateAuthors). Returns "" when permitted, or a plain-text
// refusal notice distinguishing a caller denial from a tainted thread.
func (g *Gateway) fastPathFleetRefusal(rec *SessionRecord, requester TaskRequester) string {
	if g.authorRefusal(targetPlatform, requester, ruleDelegationAllowedUsers) != "" {
		return fastPathCallerRefusalNotice
	}
	if rec != nil {
		authors, unknown, _ := delegateAuthors(rec, requester)
		if unknown {
			return fastPathTaintedUnknownNotice
		}
		for _, a := range authors {
			if g.authorRefusal(targetPlatform, a, ruleDelegationSessionAuthor) != "" {
				return fastPathTaintedRefusalNotice
			}
		}
	}
	return ""
}

// fastPathVersionReply answers /version and single-intent version queries from
// the PlatformAgent CR (already read by /feedback summary) and /version.
func (g *Gateway) fastPathVersionReply(ctx context.Context) (OutMessage, bool) {
	if g.usage == nil {
		return OutMessage{}, false
	}
	cr, err := g.usage.PlatformAgent(ctx)
	if err != nil || cr == nil {
		return OutMessage{}, false
	}
	tag := fastPathNestedString(cr, fastPathFieldSpec, fastPathFieldDeployment, fastPathFieldTag)
	if tag == "" {
		tag = imageTagFromRef(g.cfg.SelfImage)
	}
	if tag == "" {
		return OutMessage{}, false
	}
	mode := fastPathNestedString(cr, fastPathFieldSpec, fastPathFieldMode)
	if mode == "" {
		mode = fastPathDefaultMode
	}
	ready := fastPathReadySummary(cr)
	headline := fmt.Sprintf("Running kube-agents %s (%s mode).", tag, mode)
	if ready != "" {
		headline = fmt.Sprintf("Running kube-agents %s (%s mode, %s).", tag, mode, ready)
	}

	var details []string
	if modelDesc := fastPathModelSummary(cr); modelDesc != "" {
		details = append(details, "Model: "+modelDesc)
	}
	if k8sVer, err := g.usage.ServerVersion(ctx); err == nil && strings.TrimSpace(k8sVer) != "" {
		details = append(details, "Kubernetes: "+strings.TrimSpace(k8sVer))
	}
	return buildFastPathMessage(fastPathReply{
		headline: headline,
		detail:   strings.Join(details, "\n"),
	}), true
}

// fastPathModelReply answers /model and single-intent default-model queries
// from PlatformAgent status.inference.
func (g *Gateway) fastPathModelReply(ctx context.Context) (OutMessage, bool) {
	if g.usage == nil {
		return OutMessage{}, false
	}
	cr, err := g.usage.PlatformAgent(ctx)
	if err != nil || cr == nil {
		return OutMessage{}, false
	}
	provider, model, effort := fastPathInferenceFields(cr)
	if model == "" {
		return OutMessage{}, false
	}
	headline := fmt.Sprintf("Default backing model is %s.", model)
	if provider != "" {
		headline = fmt.Sprintf("Default backing model is %s on %s.", model, provider)
	}
	detail := ""
	if effort != "" {
		detail = fmt.Sprintf("Reasoning effort: %s.", effort)
	}
	return buildFastPathMessage(fastPathReply{
		headline: headline,
		detail:   detail,
	}), true
}

// fastPathClustersReply answers /clusters and single-intent managed-cluster
// queries from the gateway's scope declaration and verified scope-clusters
// snapshot. Falls through whenever the scope is unbounded, incomplete, stale,
// truncated, or unreadable.
func (g *Gateway) fastPathClustersReply(ctx context.Context, now time.Time) (OutMessage, bool) {
	if g.resolvedScope == nil {
		return OutMessage{}, false
	}
	decl, err := loadScope(g.cfg.ScopeFile)
	if err != nil || decl == nil || !decl.Present {
		return OutMessage{}, false
	}
	doc, err := g.loadResolvedScopeContext(ctx)
	if err != nil || doc == nil || doc.V != resolvedScopeVersion || doc.State != resolvedScopeStateOK {
		return OutMessage{}, false
	}
	idx := newResolvedIndex(doc, decl)
	if !idx.current || !freshWithin(doc.ResolvedAt, now, idx.bound) {
		return OutMessage{}, false
	}
	if !g.fastPathResolvedRowsComplete(decl, doc, now, idx.bound) {
		return OutMessage{}, false
	}
	listing, known, listed := g.resolvedClustersContext(ctx, doc)
	if !known {
		return OutMessage{}, false
	}
	view := g.buildScopeViewForListing(decl, doc, listing, known, listed, g.cfg.AuthorityScope, now, fastPathClustersPageMax)
	if view.page.Unknown || view.page.Unbounded || view.page.UnlistedCount > 0 || view.page.Count > fastPathClustersPageMax || view.setUnknown {
		return OutMessage{}, false
	}
	for _, entry := range view.set {
		if !entry.Complete || entry.At == "" || !freshWithin(entry.At, now, idx.bound) {
			return OutMessage{}, false
		}
		if raw, ok := listing[entry.Project]; ok && len(raw.MissingLocations) > 0 {
			return OutMessage{}, false
		}
	}

	stamp := doc.ResolvedAt
	if view.page.Count > 0 {
		if view.page.OldestListing == "" || !freshWithin(view.page.OldestListing, now, idx.bound) {
			return OutMessage{}, false
		}
		stamp = view.page.OldestListing
	}
	age := fastPathTimestampAge(stamp, now)

	projectCount := len(view.set)
	if view.page.Count == 0 {
		headline := fmt.Sprintf("Managing 0 GKE clusters across %d %s (snapshot %s).",
			projectCount, pluralize(projectCount, "project", "projects"), age)
		return buildFastPathMessage(fastPathReply{headline: headline}), true
	}

	headline := fmt.Sprintf("Managing %d GKE %s across %d %s (snapshot %s).",
		view.page.Count, pluralize(view.page.Count, "cluster", "clusters"),
		projectCount, pluralize(projectCount, "project", "projects"), age)

	var fullLines []string
	var summaryLines []string
	for _, entry := range view.set {
		summaryLines = append(summaryLines, fmt.Sprintf("%s%s: %d %s",
			fastPathBulletPrefix, entry.Project, len(entry.Clusters), pluralize(len(entry.Clusters), "cluster", "clusters")))
		if len(entry.Clusters) == 0 {
			fullLines = append(fullLines, fmt.Sprintf("%s%s (0)", fastPathBulletPrefix, entry.Project))
			continue
		}
		fullLines = append(fullLines, fmt.Sprintf("%s%s (%d):", fastPathBulletPrefix, entry.Project, len(entry.Clusters)))
		for _, pair := range entry.Clusters {
			if len(pair) != 2 {
				continue
			}
			fullLines = append(fullLines, fmt.Sprintf("  - %s (%s)", pair[1], pair[0]))
		}
	}

	fullText := strings.Join(fullLines, "\n")
	if view.page.Count <= fastPathClustersInlineMax {
		return buildFastPathMessage(fastPathReply{
			headline:  headline,
			detail:    fullText,
			foldTitle: fastPathFoldClusters,
		}), true
	}
	return buildFastPathMessage(fastPathReply{
		headline:  headline,
		detail:    strings.Join(summaryLines, "\n"),
		foldTitle: fastPathFoldClusters,
		foldText:  fullText,
		plainBody: fullText,
	}), true
}

// fastPathResolvedRowsComplete verifies every resolved folder/organization
// project row is readable and fresh and every carried entry is accounted for
// (matching scopeHoldsNoCluster in scheduled_reports.go).
func (g *Gateway) fastPathResolvedRowsComplete(decl *scopeDeclaration, doc *resolvedScope, now time.Time, bound time.Duration) bool {
	candidates := slices.Clone(decl.Projects)
	if g.cfg.ManagementProject != "" {
		candidates = append(candidates, g.cfg.ManagementProject)
	}
	for _, r := range doc.Projects {
		if r.Outcome != resolvedOutcomeOK || !freshWithin(r.ConfirmedAt, now, bound) {
			return false
		}
		candidates = append(candidates, r.ID)
	}
	slices.Sort(candidates)
	candidates = slices.Compact(candidates)
	if len(doc.Carried) > 0 && string(doc.Carried) != fastPathJSONNull {
		var carried []struct {
			ID string `json:"id"`
		}
		if json.Unmarshal(doc.Carried, &carried) != nil {
			return false
		}
		for _, c := range carried {
			if _, found := slices.BinarySearch(candidates, c.ID); !found {
				return false
			}
		}
	}
	return true
}

// fastPathScheduleEntry is the display summary of one visible AgentSchedule.
type fastPathScheduleEntry struct {
	name        string
	cron        string
	timeZone    string
	origin      string
	suspended   bool
	running     bool
	lastOutcome string
	lastDone    time.Time
	nextRun     time.Time
}

// fastPathSchedulesReply answers /schedules and single-intent schedule queries
// from the gateway's AgentSchedule watch cache (or scheduleStore fallback).
// Only built-in, migrated, and (in DMs) the requester's own user schedules are
// shown; other people's schedules are never disclosed.
func (g *Gateway) fastPathSchedulesReply(ctx context.Context, rec *SessionRecord, requester TaskRequester, now time.Time) (OutMessage, bool) {
	items, ok := g.fastPathListSchedules(ctx)
	if !ok {
		return OutMessage{}, false
	}
	inGroup := rec == nil || rec.Kind != sessionKindDM
	var entries []fastPathScheduleEntry
	activeCount, runningCount, pausedCount := 0, 0, 0
	for _, u := range items {
		origin, visible := fastPathScheduleVisible(u, requester, inGroup)
		if !visible {
			continue
		}
		e := fastPathExtractSchedule(u, origin, now)
		if e.suspended {
			pausedCount++
		} else {
			activeCount++
		}
		if e.running {
			runningCount++
		}
		entries = append(entries, e)
	}
	if len(entries) == 0 {
		return buildFastPathMessage(fastPathReply{headline: fastPathNoSchedulesNotice}), true
	}

	slices.SortFunc(entries, func(a, b fastPathScheduleEntry) int {
		if a.running != b.running {
			if a.running {
				return -1
			}
			return 1
		}
		if a.suspended != b.suspended {
			if !a.suspended {
				return -1
			}
			return 1
		}
		return cmp.Compare(a.name, b.name)
	})

	var headlineParts []string
	if runningCount > 0 {
		headlineParts = append(headlineParts, fmt.Sprintf("%d running now", runningCount))
	}
	if pausedCount > 0 {
		headlineParts = append(headlineParts, fmt.Sprintf("%d paused", pausedCount))
	}
	headline := fmt.Sprintf("%d active %s.", activeCount, pluralize(activeCount, "schedule", "schedules"))
	if len(headlineParts) > 0 {
		headline = fmt.Sprintf("%d active %s (%s).",
			activeCount, pluralize(activeCount, "schedule", "schedules"), strings.Join(headlineParts, ", "))
	}

	lines := make([]string, 0, len(entries))
	for _, e := range entries {
		lines = append(lines, formatFastPathScheduleLine(e, now))
	}
	fullText := strings.Join(lines, "\n")
	if len(lines) <= fastPathSchedulesInlineMax {
		return buildFastPathMessage(fastPathReply{
			headline:  headline,
			detail:    fullText,
			foldTitle: fastPathFoldSchedules,
		}), true
	}
	return buildFastPathMessage(fastPathReply{
		headline:  headline,
		detail:    strings.Join(lines[:fastPathSchedulesInlineMax], "\n"),
		foldTitle: fastPathFoldSchedules,
		foldText:  fullText,
		plainBody: fullText,
	}), true
}

func (g *Gateway) fastPathListSchedules(ctx context.Context) ([]*unstructured.Unstructured, bool) {
	if g.schedules != nil && g.schedules.synced() {
		if lister, ok := g.schedules.(scheduleLister); ok {
			return lister.list(), true
		}
	}
	if g.scheduleStore != nil {
		raw, err := g.scheduleStore.List(ctx)
		if err != nil {
			return nil, false
		}
		out := make([]*unstructured.Unstructured, len(raw))
		for i := range raw {
			out[i] = &raw[i]
		}
		return out, true
	}
	return nil, false
}

func fastPathScheduleVisible(u *unstructured.Unstructured, requester TaskRequester, inGroup bool) (origin string, visible bool) {
	if scheduleIsBuiltin(u) {
		return fastPathOriginBuiltin, true
	}
	a := u.GetAnnotations()
	if u.GetLabels()[agentScheduleMigratedFromLabel] != "" &&
		a[agentScheduleMigratedJobIDAnnotation] != "" &&
		a[agentScheduleCreatedByBackendAnnotation] == "" &&
		a[agentScheduleCreatedBySubjectAnnotation] == "" {
		return lib.TriggerOriginMigrated, true
	}
	if !inGroup && scheduleOwnedBy(u, requester) {
		return fastPathOriginUser, true
	}
	return "", false
}

func fastPathExtractSchedule(u *unstructured.Unstructured, origin string, now time.Time) fastPathScheduleEntry {
	e := fastPathScheduleEntry{
		name:   u.GetName(),
		origin: origin,
	}
	e.cron, _, _ = unstructured.NestedString(u.Object, fastPathFieldSpec, fastPathFieldSchedule)
	e.timeZone, _, _ = unstructured.NestedString(u.Object, fastPathFieldSpec, fastPathFieldTimeZone)
	e.suspended, _, _ = unstructured.NestedBool(u.Object, fastPathFieldSpec, fastPathFieldSuspend)
	_, _, e.running = scheduleActiveRun(u, now)
	e.lastOutcome, _, _ = unstructured.NestedString(u.Object, fastPathFieldStatus, fastPathFieldLastOutcome)
	if raw, _, _ := unstructured.NestedString(u.Object, fastPathFieldStatus, fastPathFieldLastCompletion); raw != "" {
		if t, err := time.Parse(time.RFC3339, raw); err == nil {
			e.lastDone = t
		}
	}
	if raw, _, _ := unstructured.NestedString(u.Object, fastPathFieldStatus, fastPathFieldNextSchedule); raw != "" {
		if t, err := time.Parse(time.RFC3339, raw); err == nil {
			e.nextRun = t
		}
	}
	return e
}

func formatFastPathScheduleLine(e fastPathScheduleEntry, now time.Time) string {
	state := fastPathSchedActive
	if e.running {
		state = fastPathSchedRunning
	} else if e.suspended {
		state = fastPathSchedPaused
	}
	var parts []string
	parts = append(parts, state)
	if e.cron != "" {
		cronPart := fmt.Sprintf("`%s`", e.cron)
		if e.timeZone != "" && !strings.EqualFold(e.timeZone, fastPathUTCTimeZone) {
			cronPart += " " + e.timeZone
		}
		parts = append(parts, cronPart)
	}
	if e.lastOutcome != "" {
		last := "last: " + strings.ToLower(e.lastOutcome)
		if !e.lastDone.IsZero() && !e.lastDone.After(now) {
			last += " " + formatRelativeAge(now.Sub(e.lastDone))
		}
		parts = append(parts, last)
	}
	if !e.suspended && !e.nextRun.IsZero() && e.nextRun.After(now) {
		parts = append(parts, "next in "+formatRelativeDuration(e.nextRun.Sub(now)))
	}
	return fmt.Sprintf("%s%s — %s", fastPathBulletPrefix, e.name, strings.Join(parts, ", "))
}

// fastPathReportItem is one recent scheduled or event run formatted for an
// overnight summary.
type fastPathReportItem struct {
	isEvent bool
	report  *ScheduledReport
}

// fastPathOvernightReply answers /overnight, "Overnight crons", and
// single-intent overnight questions from SCHEDULED_REPORTS (and EVENT_REPORTS
// when cronsOnly is false). Applies console_reports.go visibility rules and
// omits private user-schedule reports in shared group channels.
func (g *Gateway) fastPathOvernightReply(ctx context.Context, rec *SessionRecord, requester TaskRequester, now time.Time, cronsOnly bool) (OutMessage, bool) {
	src, ok := g.fastPathReportSource()
	if !ok {
		return OutMessage{}, false
	}
	inGroup := rec == nil || rec.Kind != sessionKindDM
	cutoff := now.Add(-fastPathOvernightWindow)
	tier := src.ExplicitTier(requester)

	schedItems, schedErr := readFastPathReports(ctx, src, lib.ScheduledReportsBucket, cutoff, func(r *ScheduledReport) bool {
		if inGroup {
			return strings.HasPrefix(r.TriggerName, lib.TriggerSourceSchedule+"/") &&
				(r.Origin == lib.TriggerOriginBuiltin || r.Origin == lib.TriggerOriginMigrated)
		}
		return scheduledReportVisible(r, requester, tier)
	}, false)
	if schedErr != nil {
		return OutMessage{}, false
	}

	items := schedItems
	if !cronsOnly {
		eventItems, eventErr := readFastPathReports(ctx, src, lib.EventReportsBucket, cutoff, func(r *ScheduledReport) bool {
			return eventReportVisible(r, requester, tier)
		}, true)
		if eventErr != nil && !errors.Is(eventErr, jetstream.ErrBucketNotFound) {
			return OutMessage{}, false
		}
		items = append(items, eventItems...)
	}

	slices.SortStableFunc(items, func(a, b fastPathReportItem) int {
		return b.report.FinishedAt.Compare(a.report.FinishedAt)
	})

	if len(items) == 0 {
		headline := fastPathNoOvernightNotice
		detail := fastPathOvernightNote
		if cronsOnly {
			headline = fastPathNoCronsNotice
			detail = ""
		}
		return buildFastPathMessage(fastPathReply{headline: headline, detail: detail}), true
	}

	schedTotal, eventTotal := 0, 0
	cleanCount, findingsCount, failedCount := 0, 0, 0
	lines := make([]string, 0, len(items))
	for _, it := range items {
		r := it.report
		if it.isEvent {
			eventTotal++
		} else {
			schedTotal++
		}
		switch {
		case r.Cause != "" || r.State != lib.StateCompleted:
			failedCount++
		case r.Silent:
			cleanCount++
		default:
			findingsCount++
		}
		lines = append(lines, formatFastPathReportLine(r, it.isEvent, now))
	}

	headline := formatFastPathOvernightHeadline(schedTotal, eventTotal, cleanCount, findingsCount, failedCount, cronsOnly)
	fullLines := append([]string(nil), lines...)
	inline := append([]string(nil), lines...)
	foldText := ""
	if len(lines) > fastPathOvernightInlineMax {
		inline = append([]string(nil), lines[:fastPathOvernightInlineMax]...)
		foldText = strings.Join(lines, "\n")
	}
	if !cronsOnly {
		inline = append(inline, fastPathOvernightNote)
		fullLines = append(fullLines, fastPathOvernightNote)
	}
	return buildFastPathMessage(fastPathReply{
		headline:  headline,
		detail:    strings.Join(inline, "\n"),
		foldTitle: fastPathFoldOvernight,
		foldText:  foldText,
		plainBody: strings.Join(fullLines, "\n"),
	}), true
}

func (g *Gateway) fastPathReportSource() (consoleReportSource, bool) {
	if g.fastPathReports != nil {
		return g.fastPathReports, true
	}
	if g.client == nil {
		return nil, false
	}
	return gatewayReportSource{g: g}, true
}

func readFastPathReports(ctx context.Context, src consoleReportSource, bucket string, cutoff time.Time, visible func(*ScheduledReport) bool, isEvent bool) ([]fastPathReportItem, error) {
	keys, err := src.ReportKeys(ctx, bucket)
	if err != nil {
		return nil, err
	}
	slices.SortFunc(keys, func(a, b reportKey) int { return cmp.Compare(b.revision, a.revision) })
	truncated := len(keys) > fastPathReportScanMax
	if truncated {
		keys = keys[:fastPathReportScanMax]
	}
	var out []fastPathReportItem
	var lastScanned *ScheduledReport
	for i, k := range keys {
		r, err := src.Report(ctx, bucket, k.key)
		if err != nil {
			return nil, err
		}
		if i == len(keys)-1 {
			lastScanned = r
		}
		if r == nil || r.FinishedAt.IsZero() || r.FinishedAt.Before(cutoff) || !visible(r) {
			continue
		}
		out = append(out, fastPathReportItem{isEvent: isEvent, report: r})
	}
	if truncated && (lastScanned == nil || lastScanned.FinishedAt.IsZero() || !lastScanned.FinishedAt.Before(cutoff)) {
		return nil, errFastPathReportScanTruncated
	}
	return out, nil
}

func formatFastPathOvernightHeadline(schedTotal, eventTotal, cleanCount, findingsCount, failedCount int, cronsOnly bool) string {
	var counts []string
	if cleanCount > 0 {
		counts = append(counts, fmt.Sprintf("%d clean", cleanCount))
	}
	if findingsCount > 0 {
		counts = append(counts, fmt.Sprintf("%d with output", findingsCount))
	}
	if failedCount > 0 {
		counts = append(counts, fmt.Sprintf("%d failed", failedCount))
	}
	breakdown := ""
	if len(counts) > 0 {
		breakdown = " (" + strings.Join(counts, ", ") + ")"
	}
	if cronsOnly || eventTotal == 0 {
		return fmt.Sprintf("%d scheduled %s finished in the last 24 hours%s.",
			schedTotal, pluralize(schedTotal, "run", "runs"), breakdown)
	}
	if schedTotal == 0 {
		return fmt.Sprintf("%d event %s recorded in the last 24 hours%s.",
			eventTotal, pluralize(eventTotal, "report", "reports"), breakdown)
	}
	return fmt.Sprintf("%d scheduled %s and %d event %s in the last 24 hours%s.",
		schedTotal, pluralize(schedTotal, "run", "runs"),
		eventTotal, pluralize(eventTotal, "report", "reports"), breakdown)
}

func formatFastPathReportLine(r *ScheduledReport, isEvent bool, now time.Time) string {
	label := r.JobKey
	if label == "" {
		label = scheduledJobKeyFromTrigger(r.TriggerName)
	}
	if isEvent {
		label += " (event)"
	}
	age := formatRelativeAge(now.Sub(r.FinishedAt))
	switch {
	case r.Cause != "":
		if plain, ok := fastPathCauseLabels[r.Cause]; ok {
			return fmt.Sprintf("%s%s — failed (%s), %s", fastPathBulletPrefix, label, plain, age)
		}
		return fmt.Sprintf("%s%s — %s, %s", fastPathBulletPrefix, label, fastPathStateFailed, age)
	case r.State != lib.StateCompleted:
		state := fastPathStateUnknown
		if plain, ok := fastPathStateLabels[r.State]; ok {
			state = plain
		}
		return fmt.Sprintf("%s%s — %s, %s", fastPathBulletPrefix, label, state, age)
	case r.Silent:
		return fmt.Sprintf("%s%s — clean, %s", fastPathBulletPrefix, label, age)
	default:
		snippet := fastPathSnippet(r.Text)
		if snippet == "" {
			return fmt.Sprintf("%s%s — completed, %s", fastPathBulletPrefix, label, age)
		}
		return fmt.Sprintf("%s%s — completed, %s: %s", fastPathBulletPrefix, label, age, snippet)
	}
}

// fastPathSnippet extracts a single safe summary line from model-authored
// report text, skipping fenced code blocks and reusing sanitizeInlineText so
// mentions, markdown links, and bare URLs cannot trigger pings or spoof links.
func fastPathSnippet(text string) string {
	first := ""
	var fence string
	for _, rawLine := range strings.Split(text, "\n") {
		trimmed := strings.TrimSpace(rawLine)
		if fence != "" {
			if strings.HasPrefix(trimmed, fence) {
				fence = ""
			}
			continue
		}
		switch {
		case strings.HasPrefix(trimmed, mdFence):
			fence = mdFence
			continue
		case strings.HasPrefix(trimmed, fastPathTildeFence):
			fence = fastPathTildeFence
			continue
		}
		line := strings.TrimSpace(strings.TrimLeft(trimmed, fastPathSnippetTrimLeading))
		if line == "" || line == scheduledSilentMarker {
			continue
		}
		first = line
		break
	}
	if first == "" {
		return ""
	}
	return sanitizeInlineText(first, fastPathSnippetRunes)
}

// buildFastPathMessage builds an OutMessage with an answer-first bold headline
// for plain-text surfaces and a validated kube-agents.chat/v1 layout for rich
// chat renderers (Slack, Google Chat, Microsoft Teams). If any detail or fold
// body would exceed the chatmsg caps, Chat is left nil so postMessage delivers
// the complete chunked OutMessage.Text fallback rather than dropping content.
func buildFastPathMessage(r fastPathReply) OutMessage {
	headline := strings.TrimSpace(r.headline)
	detail := strings.TrimSpace(r.detail)
	foldText := strings.TrimSpace(r.foldText)
	plainBody := strings.TrimSpace(r.plainBody)
	if plainBody == "" {
		plainBody = detail
	}

	var plain strings.Builder
	plain.WriteString(fastPathBoldMarker)
	plain.WriteString(headline)
	plain.WriteString(fastPathBoldMarker)
	if plainBody != "" {
		plain.WriteByte('\n')
		plain.WriteString(plainBody)
	}

	chat := &chatmsg.Message{
		Schema:   chatmsg.Schema,
		Headline: clipRunes(headline, chatmsg.HeadlineMax),
	}
	dropChat := false
	if detail != "" {
		if utf8.RuneCountInString(detail) <= chatmsg.DetailMax {
			chat.Detail = detail
		} else if foldText == "" {
			foldText = detail
		} else {
			dropChat = true
		}
	}
	if !dropChat && foldText != "" {
		if utf8.RuneCountInString(foldText) <= chatmsg.FoldTextMax {
			title := r.foldTitle
			if title == "" {
				title = chatmsg.DefaultFoldTitle
			}
			chat.Fold = &chatmsg.Fold{Title: title, Text: foldText}
		} else {
			dropChat = true
		}
	}
	if dropChat {
		chat = nil
	} else if layoutErr, markErr := chatmsg.Validate(*chat, chatmsg.Result); layoutErr != nil || markErr != nil {
		chat = nil
	}
	return OutMessage{Text: plain.String(), Chat: chat}
}

func clipRunes(s string, maxRunes int) string {
	if utf8.RuneCountInString(s) <= maxRunes {
		return s
	}
	var b strings.Builder
	n := 0
	for _, r := range s {
		if n >= maxRunes-1 {
			b.WriteString(fastPathEllipsis)
			return b.String()
		}
		b.WriteRune(r)
		n++
	}
	return b.String()
}

func fastPathNestedString(m map[string]any, path ...string) string {
	var cur any = m
	for _, key := range path {
		next, ok := cur.(map[string]any)
		if !ok {
			return ""
		}
		cur = next[key]
	}
	s, _ := cur.(string)
	return strings.TrimSpace(s)
}

func fastPathInferenceFields(cr map[string]any) (provider, model, effort string) {
	provider = fastPathNestedString(cr, fastPathFieldStatus, fastPathFieldInference, fastPathFieldProvider)
	if strings.EqualFold(provider, fastPathCustomProvider) {
		provider = ""
	}
	model = fastPathNestedString(cr, fastPathFieldStatus, fastPathFieldInference, fastPathFieldModel)
	effort = fastPathNestedString(cr, fastPathFieldStatus, fastPathFieldInference, fastPathFieldReasoningEffort)
	return provider, model, effort
}

func fastPathModelSummary(cr map[string]any) string {
	provider, model, effort := fastPathInferenceFields(cr)
	if model == "" {
		return ""
	}
	desc := model
	if provider != "" {
		desc = provider + fastPathProviderModelSep + model
	}
	if effort != "" {
		desc += fmt.Sprintf(" (reasoning effort: %s)", effort)
	}
	return desc
}

func fastPathReadySummary(cr map[string]any) string {
	status, _ := cr[fastPathFieldStatus].(map[string]any)
	conditions, _ := status[fastPathFieldConditions].([]any)
	for _, raw := range conditions {
		cond, _ := raw.(map[string]any)
		if cond[fastPathFieldType] == fastPathReadyCondition {
			switch cond[fastPathFieldStatus] {
			case fastPathConditionTrue:
				return fastPathReadyLabel
			case fastPathConditionFalse:
				return fastPathNotReadyLabel
			}
		}
	}
	return ""
}

// imageTagFromRef returns the tag or short digest of a container image ref
// (SelfImage), or "" when none is present.
func imageTagFromRef(ref string) string {
	ref = strings.TrimSpace(ref)
	if ref == "" {
		return ""
	}
	name, digest, hasDigest := strings.Cut(ref, fastPathImageDigestSep)
	lastSlash := strings.LastIndex(name, fastPathImagePathSep)
	if idx := strings.LastIndex(name, fastPathImageTagSep); idx > lastSlash {
		if tag := strings.TrimSpace(name[idx+1:]); tag != "" {
			return tag
		}
	}
	if hasDigest {
		d := strings.TrimPrefix(strings.TrimSpace(digest), fastPathDigestPrefix)
		if len(d) > fastPathDigestPreviewLen {
			d = d[:fastPathDigestPreviewLen]
		}
		if d != "" {
			return fastPathDigestPrefix + d
		}
	}
	return ""
}

func fastPathTimestampAge(stamp string, now time.Time) string {
	at, err := time.Parse(time.RFC3339, stamp)
	if err != nil {
		return fastPathAgeRecent
	}
	return formatRelativeAge(now.Sub(at))
}

func formatRelativeAge(d time.Duration) string {
	if d < time.Minute {
		return fastPathAgeJustNow
	}
	return formatRelativeDuration(d) + " ago"
}

func formatRelativeDuration(d time.Duration) string {
	if d < time.Minute {
		return fastPathDurationUnderMin
	}
	mins := int(d / time.Minute)
	if mins < fastPathMinutesPerHour {
		return fmt.Sprintf("%dm", mins)
	}
	hours := mins / fastPathMinutesPerHour
	if hours < fastPathHoursPerDay {
		return fmt.Sprintf("%dh", hours)
	}
	days := hours / fastPathHoursPerDay
	return fmt.Sprintf("%dd", days)
}

func pluralize(n int, singular, plural string) string {
	if n == 1 {
		return singular
	}
	return plural
}
