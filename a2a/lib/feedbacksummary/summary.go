// Package feedbacksummary renders the install's usage and feedback summary,
// the block "/feedback summary" answers with. The A2A gateway posts it in chat
// and the web console serves it from its own endpoint, so both read one copy:
// the render, the vocabularies it prints from, the identifier audit and the
// two fixed notices. It reads no bus and no cluster; the caller hands it the
// PlatformAgent resource, the server version and, when it has one, the task
// roll-up.
package feedbacksummary

import (
	"fmt"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"time"
)

// "/feedback summary" (docs/designs/chat-feedback-command.md, part 7; issue
// #3428): the gateway posts the install's usage and feedback summary itself,
// deterministically, so a person in a restricted network can paste one block
// into an email or a chat message after reading it. The same sections as
// scripts/feedback-summary.sh prints from a workstation, from what the
// gateway can see: the PlatformAgent resource (one read-only grant on its
// Role) and its own task records, one per task it started (chat turns and
// trigger runs), not the kanban cards the script's tasks line counts; the line
// is labelled for that. No model is in the loop, and the block
// names no cluster, project, namespace, task or person: the audit below
// refuses a block that does, outside the model line, the reasoning effort line,
// the proposals-by-origin line and the by-trigger line, which are printed by design.

const (
	Title = "kube-agents usage & feedback summary"
	//: The block's line cap. The script's SUMMARY_MAX_LINES differs because each cap
	//: matches its own block's shape (the script adds the live LiteLLM figures and
	//: task rows this block does not carry); nothing holds the two in step, by design.
	usageSummaryMaxLines = 58
	hoursPerDay          = 24
	//: The task roll-up's window, as the script's; the gateway clamps it to
	//: SessionTTL, past which idle records (and their tasks) are deleted.
	usageSummaryWindowDays = 14
	DefaultWindow          = usageSummaryWindowDays * hoursPerDay * time.Hour
	//: The roll-up's buckets: what the gateway's records hold is a start, a
	//: cancel and whether the task is the conversation's running one, not the
	//: outcome, so a task that is neither cancelled nor running is "ended".
	usageBucketEnded     = "ended"
	usageBucketCancelled = "cancelled"
	usageBucketActive    = "active"
	//: The characters a block token is made of; the audit's boundary is the
	//: complement, as the script's IDENTIFIER_BOUNDARY is.
	usageSummaryTokenClass = `[A-Za-z0-9_.-]` // #nosec G101 -- a character class, not a credential
	//: The window never drops below one day, so the label never reads "0 days"
	//: on an install with a sub-day SessionTTL.
	usageSummaryWindowFloor = hoursPerDay * time.Hour
	//: The performance block: the token and spend totals since install, which
	//: the operator keeps on status.usage from LiteLLM's counters across its
	//: restarts, and the latency figure the script reads in-pod, which is not
	//: the gateway's to see; that line says where it is.
	usageSummaryUsageHeader       = "usage:"
	usageSummaryPerformanceHeader = "performance:"
	usageSummaryInferenceLabel    = "  tokens (since install): " // named without the word gosec G101 reads as a credential
	usageSummarySpendLabel        = "  spend (since install): "
	usageSummaryLatencyNote       = "  latency: in scripts/feedback-summary.sh's block"
	usageSummarySpendCurrency     = "USD"
	//: status.usage's three inference totals, read in the order the script's
	//: PERFORMANCE_TOTAL_FIELDS names them, which its GatewayCopyTest holds to
	//: the render below; the spend is in micro-dollars (usageSummaryMicrosPerUSD).
	usageSummaryInputTokensField  = "inputTokensTotal"
	usageSummaryOutputTokensField = "outputTokensTotal"
	usageSummarySpendMicrosField  = "spendMicrosUSDTotal"
	usageSummaryMicrosPerUSD      = 1_000_000.0
	UnavailableNotice             = "⚠️ The usage summary is unavailable: the PlatformAgent resource could not be read. From a workstation, scripts/feedback-summary.sh prints the workstation block."
	RefusedNotice                 = "⚠️ The usage summary was not posted: the block would have named an identifier of this install. From a workstation, scripts/feedback-summary.sh prints the workstation block with the same check."
	//: What the roll-up counts. The script's line with the same window counts
	//: kanban cards; this one counts the gateway's task records, one per task
	//: it started (a chat turn or a trigger's run), so the label says so and a
	//: reader of both pastes is not misled.
	usageSummaryTasksLabel  = "gateway tasks"
	usageSummaryFence       = "```"
	usageSummaryUnavailable = "unavailable"
	//: The reasoning effort line's value when the model is known and the config
	//: states no effort, so the model thinks at its own default.
	usageSummaryUnset          = "unset"
	usageSummaryUnknown        = "unknown"
	usageSummaryNever          = "never"
	usageSummaryNone           = "none"
	usageSummaryDefaultMode    = "next"
	usageSummaryReadyCondition = "Ready"
	usageSummaryMinIdentifier  = 3
	usageSummaryDateLayout     = "2006-01-02"
	//: The model line's start: the audit runs over the block without this line.
	usageSummaryModelLinePrefix = "  model: "
	//: The reasoning effort line's start: a setting, not an identifier, printed by
	//: design like the model line, so an install named after its effort word is not
	//: refused for it.
	usageSummaryReasoningEffortLinePrefix = "  reasoning effort: "
	//: The origin line's start: the audit runs over the block without this
	//: line, which carries only fixed words and digits.
	usageSummaryOriginLinePrefix = "  proposals by origin: "
	//: What precedes the origin's name in its field.
	usageSummaryOriginFieldPrefix = "proposalsFrom"
	//: The trigger line's start: like the origin line it carries only fixed
	//: words and digits, and the audit runs over the block without it. The
	//: script's TRIGGER_LINE_PREFIX.
	usageSummaryTriggerLinePrefix = "  by trigger: "
	//: status.usage's four stockout-investigator proposal readings and the
	//: closed vocabulary of the stockoutProposals line.
	usageSummaryStockoutLinePrefix    = "  stockoutProposals: "
	usageSummaryStockoutFieldPrefix   = "stockoutProposals"
	usageSummaryStockoutAuthoredWord  = "authored"
	usageSummaryStockoutOpenWord      = "open"
	usageSummaryStockoutMergedWord    = "merged"
	usageSummaryStockoutClosedWord    = "closed"
	usageSummaryStockoutAuthoredField = "stockoutProposalsAuthored"
	usageSummaryStockoutOpenField     = "stockoutProposalsOpen"
	usageSummaryStockoutMergedField   = "stockoutProposalsMerged"
	usageSummaryStockoutClosedField   = "stockoutProposalsClosed"
	//: status.inference, the operator's reading of the install's default model and
	//: of the reasoning effort configured on it.
	inferenceStatusKey            = "inference"
	inferenceProviderField        = "provider"
	inferenceModelField           = "model"
	inferenceReasoningEffortField = "reasoningEffort"
	inferenceSeparator            = "/"
	usageNoReading                = "no reading"
	usageForgeReadingSuffix       = " (as the forge reports)"
	usageGatewayReadingSuffix     = " (as the gateway reports)"
	usageAgentReadingSuffix       = " (as the agent reports)"
	//: status.usage.topTools: the operator's reading of the broker's five
	//: most-invoked tool and subcommand pairs since the broker pod started,
	//: and the row fields it carries. The script's TOP_TOOLS_* names.
	usageTopToolsKey         = "topTools"
	usageTopToolsShown       = 5
	usageToolField           = "tool"
	usageToolSubcommandField = "subcommand"
	usageToolTotalField      = "total"
	//: A bare tool's subcommand, printed as the tool alone; the pair's
	//: separator otherwise. The broker's SUBCOMMAND_NONE and the script's NONE.
	usageToolSubcommandNone = "none"
	usageToolPairSeparator  = "/"
	//: The broker's LABEL_OTHER: the tool it refused to run, and a word
	//: outside a tool's vocabulary; the script's OTHER_BUCKET.
	usageToolOther = "other"
	//: The block's label, the script's line verbatim.
	usageTopToolsLabel = "tools (top 5, since broker start)"
)

// : The broker's outcome vocabulary in the order a row prints its breakdown:
// : the script's TOOL_STATUS_ORDER verbatim, and the status row's field names.
var usageSummaryToolStatusOrder = []string{"success", "error", "blocked", "busy", "abandoned"}

// : The broker's tool vocabulary and, per tool, its subcommand vocabulary:
// : the script's BROKER_SUBCOMMANDS verbatim (GatewayCopyTest holds the two
// : equal, and the script's to the broker's). Not a filter: the operator
// : writes the status from its own copy. It is the block's vocabulary, so
// : that an install whose spec spells one of these words (a cluster named
// : "compute") is not refused for a row the broker's counter named.
var usageSummaryBrokerSubcommands = map[string][]string{
	"kubectl": {
		"annotate", "api-resources", "api-versions", "apply", "attach", "auth",
		"autoscale", "cluster-info", "config", "cordon", "cp", "create", "debug",
		"delete", "describe", "diff", "drain", "edit", "events", "exec", "explain",
		"expose", "get", "label", "logs", "patch", "port-forward", "proxy", "replace",
		"rollout", "run", "scale", "set", "taint", "top", "uncordon", "version", "wait",
	},
	"gcloud": {
		"artifacts", "asset", "auth", "billing", "components", "compute", "config",
		"container", "iam", "info", "init", "logging", "monitoring", "projects",
		"recommender", "resource-manager", "services", "version",
	},
	"git": {
		"add", "am", "apply", "archive", "blame", "branch", "bundle", "cat-file",
		"checkout", "cherry-pick", "clean", "clone", "commit", "describe", "diff-tree",
		"fetch", "init", "log", "ls-files", "ls-remote", "ls-tree", "merge", "merge-base",
		"mv", "pull", "push", "rebase", "remote", "reset", "restore", "rev-list",
		"rev-parse", "revert", "rm", "show", "sparse-checkout", "stash", "status",
		"submodule", "switch", "symbolic-ref", "tag", "update-ref", "version", "worktree",
	},
	"gh": {
		"api", "auth", "browse", "gist", "issue", "label", "pr", "project", "release",
		"repo", "run", "search", "secret", "ssh-key", "status", "variable", "version",
		"workflow",
	},
	"feedback": {"submit"},
}

// : The words of the tools block beyond what the degraded render prints:
// : the tools (the broker's own "other" included), every subcommand, the
// : outcomes and the two fallback words. The script's TEMPLATE_EXTRA_TOKENS.
var usageSummaryToolTokens = func() []string {
	tokens := []string{usageToolOther, usageToolSubcommandNone}
	for tool, subcommands := range usageSummaryBrokerSubcommands {
		tokens = append(tokens, tool)
		tokens = append(tokens, subcommands...)
	}
	tokens = append(tokens, usageSummaryToolStatusOrder...)
	return tokens
}()

// : status.usage fields, in the order the block prints them; a missing counter
// : prints 0, a missing reading (usageSummaryReadings) prints usageNoReading.
// : The script's USAGE_COUNTERS verbatim.
var usageSummaryCounters = []string{
	"clustersRegistered", "clustersMonitored", "chatMessagesInboundTotal", "sessionsTotal",
	"chatSessionsTotal", "toolExecutionsTotal", "toolExecutionsBlockedTotal", "brokerFailuresTotal",
	"eventsIngestedTotal", "chatTurnsErroredTotal", "backgroundTasksGaveUpTotal", "negativeFeedbackTotal",
	"remediationsProposedTotal", "remediationsMergedTotal", "proposalsAuthored", "remediationsOpen",
	"remediationsClosedUnmergedTotal", "proposalHumanTouches", "proposalsMergedUntouched",
	"peopleSeen7d", "peopleSeen30d",
}

// : The fields read off a source rather than counted, each to the suffix naming
// : that source: absent means no reading yet, which is not 0. The broker reads
// : the six off the forge; the operator reads the two people readings off this
// : gateway. The script's USAGE_READINGS.
var usageSummaryReadings = map[string]string{
	"remediationsMergedTotal":         usageForgeReadingSuffix,
	"proposalsAuthored":               usageForgeReadingSuffix,
	"remediationsOpen":                usageForgeReadingSuffix,
	"remediationsClosedUnmergedTotal": usageForgeReadingSuffix,
	"proposalHumanTouches":            usageForgeReadingSuffix,
	"proposalsMergedUntouched":        usageForgeReadingSuffix,
	"peopleSeen7d":                    usageGatewayReadingSuffix,
	"peopleSeen30d":                   usageGatewayReadingSuffix,
}

// : The nine status.usage proposal-origin readings, in the origin table's order
// : (docs/designs/proposal-origin.md); the block prints them as one line. The
// : script's USAGE_ORIGIN_FIELDS verbatim.
var usageSummaryOriginFields = []string{
	"proposalsFromChat", "proposalsFromConsole", "proposalsFromApi", "proposalsFromEvent", "proposalsFromDrift",
	"proposalsFromAudit", "proposalsFromScheduled", "proposalsFromIssue", "proposalsFromOther",
}

// : The four status.usage stockout-investigator proposal readings; the block
// : prints them as one line when present and omits the line when absent. The
// : script's USAGE_STOCKOUT_FIELDS verbatim.
var usageSummaryStockoutFields = []string{
	"stockoutProposalsAuthored", "stockoutProposalsOpen", "stockoutProposalsMerged", "stockoutProposalsClosed",
}

// : The fixed vocabulary of the optional stockoutProposals line, so an install
// : whose spec spells one of these words is not refused when the line appears.
var usageSummaryStockoutTokens = []string{
	usageSummaryStockoutFieldPrefix, usageSummaryStockoutAuthoredWord,
	usageSummaryStockoutOpenWord, usageSummaryStockoutMergedWord, usageSummaryStockoutClosedWord,
}

// : The lines printed by design, each removed (its first occurrence) before the audit.
var usageSummaryFixedLinePrefixes = []string{usageSummaryModelLinePrefix, usageSummaryReasoningEffortLinePrefix, usageSummaryOriginLinePrefix, usageSummaryTriggerLinePrefix}

// : The trigger a task came from, in the order the trigger line prints them:
// : the script's TRIGGER_ORDER verbatim. TaskRollup holds one count per word.
var usageSummaryTriggerOrder = []string{"cron", "event", "chat", "unknown"}

// : The environment lines, in the order the block prints them: the script's
// : ENVIRONMENT_KEYS verbatim.
var usageSummaryEnvironmentKeys = []string{"version", "mode", "model", "reasoning effort", "kubernetes", "installed", "interfaces"}

// : Spec subtrees whose string leaves name the install and must not reach the
// : block: the script's list verbatim, so the two audits read the same (chat
// : names no field of today's CRD and yields nothing). deployment is left out
// : on purpose: its env values, annotations and sidecar args are settings, and
// : one spelled "true" would collide with the block's own "ready: true" (the
// : script makes the same choice).
var usageSummaryIdentifierSubtrees = []string{"harness", "scope", "integration", "security", "chat", "telemetry", "networkPolicy"}

// : The values the operator writes to status.usage.activeInterfaces (the
// : interfaceDashboard.. constants in k8s-operator/internal/controller/
// : manifest_helpers.go): block vocabulary, so a spec string spelled like one
// : is not refused for appearing on the interfaces line.
var usageSummaryInterfaceWords = []string{"dashboard", "googlechat", "slack", "teams"}

// : Spec strings that are settings in any subtree.
var usageSummaryStopwords = map[string]bool{"true": true, "false": true, "yes": true, "no": true, "on": true, "off": true, "none": true, "null": true}

var (
	usageSummaryNumeric  = regexp.MustCompile(`^[0-9][0-9._%:-]*$`)
	usageSummaryToken    = regexp.MustCompile(usageSummaryTokenClass + `+`)
	usageSummaryBoundary = `[^` + usageSummaryTokenClass[1:]
)

var usageSummaryFeedbackTemplate = []string{
	"feedback:",
	"  Rating: [ 👍 / 👎 / 😐 ]",
	"  What worked well:",
	"  What failed or was slow:",
}

// usageSummaryTemplateTokens is the block's own vocabulary: the words of the
// degraded render and of a full one (every bucket present, every interface the
// operator can write), so that an install whose spec spells one of them is
// not refused for a line the template prints anyway.
var usageSummaryTemplateTokens = func() map[string]bool {
	var interfaces []any
	for _, word := range usageSummaryInterfaceWords {
		interfaces = append(interfaces, word)
	}
	full := map[string]any{"status": map[string]any{"usage": map[string]any{"activeInterfaces": interfaces}}}
	tokens := map[string]bool{}
	for _, text := range []string{
		Render(time.Unix(0, 0).UTC(), map[string]any{}, "", DefaultWindow, TaskRollup{}, false),
		Render(time.Unix(0, 0).UTC(), full, "", DefaultWindow, TaskRollup{Total: 3, Ended: 1, Cancelled: 1, Active: 1}, true),
	} {
		for _, tok := range usageSummaryToken.FindAllString(text, -1) {
			tokens[tok] = true
		}
	}
	for _, tok := range usageSummaryToolTokens {
		tokens[tok] = true
	}
	for _, tok := range usageSummaryStockoutTokens {
		tokens[tok] = true
	}
	return tokens
}()

// TaskRollup is what the gateway's records say about the window: tasks that
// started, split into the record's running task (ActiveTask names at most one
// per conversation), tasks the gateway published a cancel for, and the rest,
// which ended; and split again by trigger (usageSummaryTriggerOrder): a
// schedule's run (Cron), an event trigger's run (Event), a conversation's task
// (Chat), and Unknown, which the gateway's records never need, since each
// record's key says which it is. No title, requester or text.
type TaskRollup struct {
	Total, Ended, Cancelled, Active int
	Cron, Event, Chat, Unknown      int
}

// byTrigger is the roll-up's trigger counts in usageSummaryTriggerOrder.
func (r TaskRollup) byTrigger() []int {
	return []int{r.Cron, r.Event, r.Chat, r.Unknown}
}

// Window is the roll-up's window: the script's fourteen days, or
// SessionTTL when that is shorter, since records idle past it are gone;
// never under a day, and rounded down to whole days so the label, which
// prints days, names the window the count used.
func Window(sessionTTL time.Duration) time.Duration {
	switch {
	case sessionTTL <= 0 || sessionTTL >= DefaultWindow:
		return DefaultWindow
	case sessionTTL < usageSummaryWindowFloor:
		return usageSummaryWindowFloor
	}
	return time.Duration(windowDays(sessionTTL)) * hoursPerDay * time.Hour
}

func windowDays(window time.Duration) int {
	return int(window / (hoursPerDay * time.Hour))
}

func nested(m map[string]any, path ...string) any {
	var cur any = m
	for _, key := range path {
		next, ok := cur.(map[string]any)
		if !ok {
			return nil
		}
		cur = next[key]
	}
	return cur
}

func asString(v any) string {
	s, _ := v.(string)
	return s
}

func asInt(v any) int64 {
	switch n := v.(type) {
	case int64:
		return n
	case int:
		return int64(n)
	case float64:
		return int64(n)
	case string:
		i, _ := strconv.ParseInt(n, 10, 64)
		return i
	}
	return 0
}

func installAge(cr map[string]any, now time.Time) string {
	created, err := time.Parse(time.RFC3339, asString(nested(cr, "metadata", "creationTimestamp")))
	if err != nil {
		return usageSummaryUnknown
	}
	return fmt.Sprintf("%d days", windowDays(now.Sub(created)))
}

func readyState(cr map[string]any) string {
	conditions, _ := nested(cr, "status", "conditions").([]any)
	for _, c := range conditions {
		cond, _ := c.(map[string]any)
		if asString(cond["type"]) == usageSummaryReadyCondition {
			return strings.ToLower(asString(cond["status"]))
		}
	}
	return usageSummaryUnknown
}

// inferenceModelLine is status.inference as provider/model, or unavailable when
// the key is absent or lacks either field. The gateway reads no LiteLLM config,
// so unlike the script it has nothing to fall back to.
func inferenceModelLine(cr map[string]any) string {
	inference, _ := nested(cr, "status", inferenceStatusKey).(map[string]any)
	provider, model := asString(inference[inferenceProviderField]), asString(inference[inferenceModelField])
	if provider == "" || model == "" {
		return usageSummaryUnavailable
	}
	return provider + inferenceSeparator + model
}

// inferenceReasoningEffortLine is status.inference.reasoningEffort under the model
// line: unavailable whenever the model line is, unset when the pair is present
// without an effort, the value as written otherwise.
func inferenceReasoningEffortLine(cr map[string]any) string {
	if inferenceModelLine(cr) == usageSummaryUnavailable {
		return usageSummaryUnavailable
	}
	inference, _ := nested(cr, "status", inferenceStatusKey).(map[string]any)
	if effort := asString(inference[inferenceReasoningEffortField]); effort != "" {
		return effort
	}
	return usageSummaryUnset
}

// usageSummaryOriginLine lists the origins whose reading is above zero in the
// table's order, "none" when every reading is zero, and "no reading" when the
// readings are absent. The operator writes all nine or none; a status carrying only
// some of them, which no operator writes, lists the present non-zero ones and
// ignores the rest.
func usageSummaryOriginLine(usage map[string]any) string {
	var parts []string
	present := false
	for _, field := range usageSummaryOriginFields {
		value, ok := usage[field]
		if !ok || value == nil {
			continue
		}
		present = true
		if n := asInt(value); n != 0 {
			parts = append(parts, fmt.Sprintf("%s %d", strings.ToLower(strings.TrimPrefix(field, usageSummaryOriginFieldPrefix)), n))
		}
	}
	shown := strings.Join(parts, ", ")
	switch {
	case !present:
		shown = usageNoReading
	case shown == "":
		shown = usageSummaryNone
	}
	return usageSummaryOriginLinePrefix + shown + usageAgentReadingSuffix
}

// usageSummaryStockoutLine formats the four stockout-investigator proposal
// readings into one summary line, matching the workstation script verbatim.
// Returns ("", false) when none of the four fields are present so installs on
// an older broker, operator or CRD keep identical output.
func usageSummaryStockoutLine(usage map[string]any) (string, bool) {
	present := false
	for _, field := range usageSummaryStockoutFields {
		if value, ok := usage[field]; ok && value != nil {
			present = true
			break
		}
	}
	if !present {
		return "", false
	}
	openCount := asInt(usage[usageSummaryStockoutOpenField])
	mergedCount := asInt(usage[usageSummaryStockoutMergedField])
	closedCount := asInt(usage[usageSummaryStockoutClosedField])
	authored := openCount + mergedCount + closedCount
	if value, ok := usage[usageSummaryStockoutAuthoredField]; ok && value != nil {
		authored = asInt(value)
	}
	return fmt.Sprintf(
		"%s%d %s (%d %s, %d %s, %d %s)%s",
		usageSummaryStockoutLinePrefix,
		authored, usageSummaryStockoutAuthoredWord,
		openCount, usageSummaryStockoutOpenWord,
		mergedCount, usageSummaryStockoutMergedWord,
		closedCount, usageSummaryStockoutClosedWord,
		usageForgeReadingSuffix,
	), true
}

// UsageLines is the block's usage, tools and performance lines from
// status.usage, less the latency note that points at the workstation script:
// what Render prints between its environment lines and that note, and what the
// web console's feedback modal carries.
func UsageLines(usage map[string]any) []string {
	lines := []string{usageSummaryUsageHeader}
	for _, counter := range usageSummaryCounters {
		value, present := usage[counter]
		suffix, isReading := usageSummaryReadings[counter]
		if !isReading {
			lines = append(lines, fmt.Sprintf("  %s: %d", counter, asInt(value)))
			continue
		}
		shown := usageNoReading
		if present && value != nil {
			shown = strconv.FormatInt(asInt(value), 10)
		}
		lines = append(lines, fmt.Sprintf("  %s: %s%s", counter, shown, suffix))
	}
	lines = append(lines, usageSummaryOriginLine(usage))
	if stockoutLine, ok := usageSummaryStockoutLine(usage); ok {
		lines = append(lines, stockoutLine)
	}
	last := asString(usage["lastActiveTime"])
	if last == "" {
		last = usageSummaryNever
	}
	lastHuman := asString(usage["lastHumanActiveTime"])
	if lastHuman == "" {
		lastHuman = usageSummaryNever
	}
	lines = append(lines, "  lastActive: "+last, "  lastHumanActive: "+lastHuman)
	lines = append(lines, renderTopTools(usage)...)
	lines = append(lines, usageSummaryPerformanceHeader,
		fmt.Sprintf("%sin %d / out %d", usageSummaryInferenceLabel, asInt(usage[usageSummaryInputTokensField]), asInt(usage[usageSummaryOutputTokensField])),
		fmt.Sprintf("%s%.2f %s", usageSummarySpendLabel, float64(asInt(usage[usageSummarySpendMicrosField]))/usageSummaryMicrosPerUSD, usageSummarySpendCurrency))
	return lines
}

// Render is the block: the script's shape, from what the gateway sees.
func Render(now time.Time, cr map[string]any, serverVersion string, window time.Duration, tasks TaskRollup, haveTasks bool) string {
	usage, _ := nested(cr, "status", "usage").(map[string]any)
	lines := []string{usageSummaryFence, fmt.Sprintf("%s (%s)", Title, now.UTC().Format(usageSummaryDateLayout)), "environment:"}
	tag := asString(nested(cr, "spec", "deployment", "tag"))
	if tag == "" {
		tag = usageSummaryUnknown
	}
	mode := asString(nested(cr, "spec", "mode"))
	if mode == "" {
		mode = usageSummaryDefaultMode
	}
	if serverVersion == "" {
		serverVersion = usageSummaryUnavailable
	}
	var interfaces []string
	if raw, ok := usage["activeInterfaces"].([]any); ok {
		for _, item := range raw {
			interfaces = append(interfaces, asString(item))
		}
	}
	sort.Strings(interfaces)
	joined := strings.Join(interfaces, ", ")
	if joined == "" {
		joined = usageSummaryNone
	}
	environment := map[string]string{
		"version":          tag,
		"mode":             mode,
		"model":            inferenceModelLine(cr),
		"reasoning effort": inferenceReasoningEffortLine(cr),
		"kubernetes":       serverVersion,
		"installed":        fmt.Sprintf("%s; ready: %s", installAge(cr, now), readyState(cr)),
		"interfaces":       joined,
	}
	for _, key := range usageSummaryEnvironmentKeys {
		lines = append(lines, "  "+key+": "+environment[key])
	}
	lines = append(lines, UsageLines(usage)...)
	lines = append(lines, usageSummaryLatencyNote)
	days := windowDays(window)
	if !haveTasks {
		lines = append(lines, fmt.Sprintf("%s (%d days): %s", usageSummaryTasksLabel, days, usageSummaryUnavailable))
	} else {
		var parts []string
		for _, bucket := range []struct {
			name string
			n    int
		}{{usageBucketEnded, tasks.Ended}, {usageBucketCancelled, tasks.Cancelled}, {usageBucketActive, tasks.Active}} {
			if bucket.n > 0 {
				parts = append(parts, fmt.Sprintf("%s %d", bucket.name, bucket.n))
			}
		}
		line := fmt.Sprintf("%s (%d days): %d", usageSummaryTasksLabel, days, tasks.Total)
		if len(parts) > 0 {
			line += " (" + strings.Join(parts, ", ") + ")"
		}
		lines = append(lines, line)
		var byTrigger []string
		for i, n := range tasks.byTrigger() {
			if n > 0 {
				byTrigger = append(byTrigger, fmt.Sprintf("%s %d", usageSummaryTriggerOrder[i], n))
			}
		}
		if len(byTrigger) > 0 {
			lines = append(lines, usageSummaryTriggerLinePrefix+strings.Join(byTrigger, ", "))
		}
	}
	lines = append(lines, usageSummaryFeedbackTemplate...)
	lines = append(lines, usageSummaryFence)
	return strings.Join(lines, "\n")
}

// renderTopTools is the tools block from status.usage.topTools, the script's
// lines verbatim: the label and unavailable when the status carries no list
// (the operator has no current reading of the broker, or the served CRD
// predates the field), the label and none for an empty one, else the label
// and one row per entry, in the status's order and at most usageTopToolsShown
// of them: the tool, or tool/subcommand for a subcommand other than none, its
// total, and in parentheses each outcome the row carries above zero, in
// usageSummaryToolStatusOrder. The script renders the same list the same way
// when it falls back to the status.
func renderTopTools(usage map[string]any) []string {
	raw, ok := usage[usageTopToolsKey].([]any)
	if !ok {
		return []string{usageTopToolsLabel + ": " + usageSummaryUnavailable}
	}
	var rows []string
	for _, item := range raw {
		entry, ok := item.(map[string]any)
		if !ok || len(rows) >= usageTopToolsShown {
			continue
		}
		pair := asString(entry[usageToolField])
		if subcommand := asString(entry[usageToolSubcommandField]); subcommand != usageToolSubcommandNone {
			pair += usageToolPairSeparator + subcommand
		}
		var parts []string
		for _, status := range usageSummaryToolStatusOrder {
			if n := asInt(entry[status]); n > 0 {
				parts = append(parts, fmt.Sprintf("%s %d", status, n))
			}
		}
		line := fmt.Sprintf("  %s: %d", pair, asInt(entry[usageToolTotalField]))
		if len(parts) > 0 {
			line += " (" + strings.Join(parts, ", ") + ")"
		}
		rows = append(rows, line)
	}
	if len(rows) == 0 {
		return []string{usageTopToolsLabel + ": " + usageSummaryNone}
	}
	return append([]string{usageTopToolsLabel + ":"}, rows...)
}

func stringLeaves(v any, out *[]string) {
	switch x := v.(type) {
	case string:
		*out = append(*out, x)
	case map[string]any:
		for _, item := range x {
			stringLeaves(item, out)
		}
	case []any:
		for _, item := range x {
			stringLeaves(item, out)
		}
	}
}

// usageIdentifiers is what the block must not carry: the resource's name and
// namespace plus the string leaves of the naming subtrees, less settings
// (booleans, numbers, strings shorter than the floor) and the two spec strings
// the block prints by design.
func usageIdentifiers(cr map[string]any) []string {
	spec, _ := cr["spec"].(map[string]any)
	printed := map[string]bool{asString(nested(cr, "spec", "mode")): true, asString(nested(cr, "spec", "deployment", "tag")): true}
	values := []string{asString(nested(cr, "metadata", "name")), asString(nested(cr, "metadata", "namespace"))}
	for _, subtree := range usageSummaryIdentifierSubtrees {
		stringLeaves(spec[subtree], &values)
	}
	seen := map[string]bool{}
	var ids []string
	for _, v := range values {
		if len(v) < usageSummaryMinIdentifier || printed[v] || seen[v] || usageSummaryStopwords[strings.ToLower(v)] || usageSummaryNumeric.MatchString(v) {
			continue
		}
		seen[v] = true
		ids = append(ids, v)
	}
	return ids
}

// usageSummaryWithoutFixedLines is the block less its first model line, its first
// reasoning effort line, its first origin line and its first trigger line, the
// lines printed by design: a deployment name can carry a spec identifier as a
// segment, an effort word is a setting a cluster may be named after ("high"), and
// the origin and trigger lines print words a cluster may be named ("chat",
// "drift", "event"). None of the four is the reason a block is refused; every
// other line stays audited.
func usageSummaryWithoutFixedLines(text string) string {
	lines := strings.Split(text, "\n")
	for _, prefix := range usageSummaryFixedLinePrefixes {
		for i, line := range lines {
			if strings.HasPrefix(line, prefix) {
				lines = append(lines[:i:i], lines[i+1:]...)
				break
			}
		}
	}
	return strings.Join(lines, "\n")
}

// auditUsageSummary returns the identifiers that appear in text as whole
// tokens, skipping the template's own vocabulary (a cluster named "next" is
// not told apart from the mode line, and is not refused for it).
func auditUsageSummary(text string, identifiers []string) []string {
	var leaked []string
	for _, id := range identifiers {
		if id == "" || usageSummaryTemplateTokens[id] {
			continue
		}
		pattern := regexp.MustCompile(`(?:^|` + usageSummaryBoundary + `)` + regexp.QuoteMeta(id) + `(?:` + usageSummaryBoundary + `|$)`)
		if pattern.MatchString(text) {
			leaked = append(leaked, id)
		}
	}
	return leaked
}

// Answer is what "/feedback summary" is answered with: the block, or
// RefusedNotice when the audit finds an identifier of the install in it, with
// how many it found. The count is for the caller's log; the identifiers
// themselves leave this package nowhere.
func Answer(now time.Time, cr map[string]any, serverVersion string, window time.Duration, tasks TaskRollup, haveTasks bool) (text string, leaked int) {
	text = Render(now, cr, serverVersion, window, tasks, haveTasks)
	if found := auditUsageSummary(usageSummaryWithoutFixedLines(text), usageIdentifiers(cr)); len(found) > 0 {
		return RefusedNotice, len(found)
	}
	return text, 0
}
