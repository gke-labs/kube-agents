package controller

import (
	"context"
	"fmt"
	"regexp"
	"slices"
	"strings"
	"time"

	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"
	logf "sigs.k8s.io/controller-runtime/pkg/log"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// ChatDeliveryHealthy says whether the agent's scheduled reports are reaching
// chat (#5622). It replaces the Hermes chat-delivery-watch job for schedules
// that run on profiles, whose reports the A2A gateway posts: the gateway
// records each run's final delivery, and the AgentSchedule controller copies
// it into the schedule's status.recentRuns. This reads that record, which is
// persisted, survives a gateway failover and resets with no replica; nothing
// here goes through chat, the leg it watches.
const (
	chatDeliveryConditionType = "ChatDeliveryHealthy"
	// chatDeliveryReasonDelivered: every chat schedule's latest evidence is a
	// post (or it has none yet).
	chatDeliveryReasonDelivered = "ReportsDelivered"
	// chatDeliveryReasonNotDelivered: a chat schedule's last
	// chatDeliveryFailureStreak posts all failed.
	chatDeliveryReasonNotDelivered = "ReportsNotDelivered"
	// chatDeliveryReasonUnconfirmed: no schedule is failing, but one's last
	// chatDeliveryUnconfirmedStreak final deliveries all have no known
	// outcome, so it can't look healthy forever. Still True.
	chatDeliveryReasonUnconfirmed = "ReportsUnconfirmed"
	// chatDeliveryReasonNoChatSchedules is the Normal Event when the
	// condition goes while False because no schedule posts to chat any more.
	chatDeliveryReasonNoChatSchedules = "NoChatSchedules"

	// chatDeliveryModeChat is a schedule's delivery mode that posts; the
	// CRD defaults an empty mode to it.
	chatDeliveryModeChat = agentv1alpha1.AgentScheduleDeliveryChat
	// chatDeliveryFailureStreak is how many failed posts in a row, with no
	// post between them, turn the condition False: the Hermes job's default
	// threshold (CHAT_DELIVERY_ALERT_THRESHOLD).
	chatDeliveryFailureStreak = 2
	// chatDeliveryUnconfirmedStreak is how many final deliveries in a row
	// with no known outcome make a schedule unconfirmed.
	chatDeliveryUnconfirmedStreak = 5
	// chatDeliveryMaxNamed bounds the schedules a message names.
	chatDeliveryMaxNamed = 5

	// chatDeliveryPollInterval and chatDeliveryFirstPollDelay are the
	// usage poller's: the Hermes job ran every 30 minutes, and a scheduled
	// report runs at most hourly.
	chatDeliveryPollInterval   = usageCountersPollInterval
	chatDeliveryFirstPollDelay = usageCountersFirstPollDelay
	chatDeliveryLogName        = "chat-delivery"
)

// chatDeliveryEvidence is a run's final delivery as evidence: true for a
// post, false for a failed post, and not ok for anything that says nothing
// about the chat leg (silent, kept local, no report, stored for want of a
// home channel, an outcome the gateway doesn't know, or not yet final).
func chatDeliveryEvidence(delivery string) (posted, ok bool) {
	switch delivery {
	case agentv1alpha1.AgentScheduleReportPosted:
		return true, true
	case agentv1alpha1.AgentScheduleReportPostFailed:
		return false, true
	}
	return false, false
}

// chatScheduleFailing reports whether s is failing, and the newest failure's
// reason. A schedule starts failing when its last chatDeliveryFailureStreak
// pieces of evidence are all failed posts. One that was failing (wasFailing)
// stays failing until its newest evidence is a post: the ten runs a schedule
// keeps can age the failures out under silent or unconfirmed runs, and that
// is no recovery.
func chatScheduleFailing(s *agentv1alpha1.AgentSchedule, wasFailing bool) (bool, string) {
	streak, reason := 0, ""
	for _, run := range s.Status.RecentRuns { // newest first
		posted, ok := chatDeliveryEvidence(run.Delivery)
		if !ok {
			continue
		}
		if posted {
			return false, ""
		}
		if streak == 0 {
			reason = run.DeliveryReason
		}
		streak++
		if streak >= chatDeliveryFailureStreak {
			return true, reason
		}
	}
	return wasFailing, reason
}

// chatScheduleRuns reports whether s is one whose runs bear on the
// condition: it posts to chat, isn't suspended, and isn't refused. A
// schedule that runs no more could never record the post that clears it.
func chatScheduleRuns(s *agentv1alpha1.AgentSchedule) bool {
	if mode := s.Spec.Delivery.Mode; mode != "" && mode != chatDeliveryModeChat {
		return false
	}
	if s.Spec.Suspend {
		return false
	}
	if c := meta.FindStatusCondition(s.Status.Conditions, agentv1alpha1.AgentScheduleConditionAccepted); c != nil && c.Status == metav1.ConditionFalse {
		return false
	}
	return true
}

// chatScheduleUnconfirmed reports whether s's last
// chatDeliveryUnconfirmedStreak final deliveries that bear on the chat leg
// (posted, failed or unknown) are all post_unknown.
func chatScheduleUnconfirmed(s *agentv1alpha1.AgentSchedule) bool {
	n := 0
	for _, run := range s.Status.RecentRuns {
		switch run.Delivery {
		case agentv1alpha1.AgentScheduleReportPostUnknown:
			n++
			if n >= chatDeliveryUnconfirmedStreak {
				return true
			}
		case agentv1alpha1.AgentScheduleReportPosted, agentv1alpha1.AgentScheduleReportPostFailed:
			return false
		}
	}
	return false
}

// chatDeliveryNames is names, sorted, at most chatDeliveryMaxNamed of them,
// with a count of the rest.
func chatDeliveryNames(names []string) string {
	slices.Sort(names)
	if len(names) <= chatDeliveryMaxNamed {
		return strings.Join(names, ", ")
	}
	return fmt.Sprintf("%s and %d more", strings.Join(names[:chatDeliveryMaxNamed], ", "), len(names)-chatDeliveryMaxNamed)
}

// chatDeliveryCondition is the ChatDeliveryHealthy condition for an agent
// whose namespace holds schedules, or nil when none of them posts to chat,
// and the names of the schedules failing now. wasFailing names those that
// were failing on the last poll. A message names schedules and the gateway's
// fixed reason tokens only, never a chat platform's error text.
func chatDeliveryCondition(schedules []agentv1alpha1.AgentSchedule, wasFailing map[string]bool) (*metav1.Condition, map[string]bool) {
	var chat, failing, unconfirmed []string
	failingNow := map[string]bool{}
	for i := range schedules {
		s := &schedules[i]
		if !chatScheduleRuns(s) {
			continue
		}
		chat = append(chat, s.Name)
		if bad, reason := chatScheduleFailing(s, wasFailing[s.Name]); bad {
			if reason == "" {
				reason = "no reason recorded"
			}
			failing = append(failing, fmt.Sprintf("%s (%s)", s.Name, reason))
			failingNow[s.Name] = true
			continue
		}
		if chatScheduleUnconfirmed(s) {
			unconfirmed = append(unconfirmed, s.Name)
		}
	}
	switch {
	case len(chat) == 0:
		return nil, failingNow
	case len(failing) > 0:
		return &metav1.Condition{
			Type:   chatDeliveryConditionType,
			Status: metav1.ConditionFalse,
			Reason: chatDeliveryReasonNotDelivered,
			Message: fmt.Sprintf("Scheduled reports are not reaching chat: %s %s with no post since. "+
				"The A2A gateway's log has the chat platform's answer; `kubectl get agentschedule -o yaml` shows each run's delivery.",
				chatDeliveryFailedPrefix, chatDeliveryNames(failing)),
		}, failingNow
	case len(unconfirmed) > 0:
		return &metav1.Condition{
			Type:   chatDeliveryConditionType,
			Status: metav1.ConditionTrue,
			Reason: chatDeliveryReasonUnconfirmed,
			Message: fmt.Sprintf("No scheduled report is failing, but the last %d posts of %s have no known outcome; they may or may not be in the channel.",
				chatDeliveryUnconfirmedStreak, chatDeliveryNames(unconfirmed)),
		}, failingNow
	}
	return &metav1.Condition{
		Type:    chatDeliveryConditionType,
		Status:  metav1.ConditionTrue,
		Reason:  chatDeliveryReasonDelivered,
		Message: "Scheduled reports are reaching chat.",
	}, failingNow
}

// chatDeliveryFailedPrefix opens the list of failing schedules in a False
// condition's message, which chatDeliveryFailingFrom reads back.
const chatDeliveryFailedPrefix = "posts failed for"

// chatDeliveryNamed matches one "<name> (<reason>)" entry of that list: a
// schedule's name is a DNS subdomain, so it holds no space or parenthesis.
var chatDeliveryNamed = regexp.MustCompile(`([a-z0-9][-a-z0-9.]*) \([a-z_ ]+\)`)

// chatDeliveryFailingFrom is the schedules a False condition names as
// failing, for a poller that has no memory of its own yet (an operator
// restart, a leader change). A message names at most chatDeliveryMaxNamed,
// so a longer list is recovered in part.
func chatDeliveryFailingFrom(cond *metav1.Condition) map[string]bool {
	out := map[string]bool{}
	if cond == nil || cond.Status != metav1.ConditionFalse {
		return out
	}
	_, list, ok := strings.Cut(cond.Message, chatDeliveryFailedPrefix)
	if !ok {
		return out
	}
	for _, m := range chatDeliveryNamed.FindAllStringSubmatch(list, -1) {
		out[m[1]] = true
	}
	return out
}

// ChatDeliveryPoller writes each PlatformAgent's ChatDeliveryHealthy
// condition from its namespace's AgentSchedules, on the usage poller's
// cadence, on the leader only. It emits a Warning when the condition turns
// False and a Normal when it recovers from False.
type ChatDeliveryPoller struct {
	r              *PlatformAgentReconciler
	firstPollDelay time.Duration
	pollInterval   time.Duration
	// failing is, per agent, the schedules failing on the last poll; an
	// agent with no entry is seeded from its condition.
	failing map[types.NamespacedName]map[string]bool
}

// NewChatDeliveryPoller is the poller main.go adds to the manager.
func NewChatDeliveryPoller(r *PlatformAgentReconciler) *ChatDeliveryPoller {
	return &ChatDeliveryPoller{r: r, firstPollDelay: chatDeliveryFirstPollDelay, pollInterval: chatDeliveryPollInterval,
		failing: map[types.NamespacedName]map[string]bool{}}
}

// Start polls once after firstPollDelay and then every pollInterval until ctx
// is cancelled. It satisfies manager.Runnable, which elects it.
func (p *ChatDeliveryPoller) Start(ctx context.Context) error {
	first := time.NewTimer(p.firstPollDelay)
	defer first.Stop()
	select {
	case <-ctx.Done():
		return nil
	case <-first.C:
		p.pollOnce(ctx)
	}
	ticker := time.NewTicker(p.pollInterval)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return nil
		case <-ticker.C:
			p.pollOnce(ctx)
		}
	}
}

// NeedLeaderElection reports true: one writer of the condition per cluster,
// as the usage poller.
func (p *ChatDeliveryPoller) NeedLeaderElection() bool { return true }

// pollOnce writes every agent's condition. An agent whose schedules can't be
// listed, or whose write conflicts, is left for the next poll.
// A parked agent is never written, as with the other pollers
// (activeAgentKeys). With AgentSchedules unreadable, the condition is removed
// rather than left stale.
func (p *ChatDeliveryPoller) pollOnce(ctx context.Context) {
	log := logf.FromContext(ctx).WithName(chatDeliveryLogName)
	var agents agentv1alpha1.PlatformAgentList
	if err := p.r.List(ctx, &agents); err != nil {
		log.Error(err, "listing PlatformAgents")
		return
	}
	active := activeAgentKeys(agents.Items)
	for i := range agents.Items {
		if !active[client.ObjectKeyFromObject(&agents.Items[i])] {
			continue
		}
		if err := p.pollAgent(ctx, &agents.Items[i]); err != nil {
			log.Error(err, "writing the ChatDeliveryHealthy condition", "platformagent", client.ObjectKeyFromObject(&agents.Items[i]).String())
		}
	}
}

func (p *ChatDeliveryPoller) pollAgent(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	key := client.ObjectKeyFromObject(agent)
	existing := meta.FindStatusCondition(agent.Status.Conditions, chatDeliveryConditionType)
	wasFalse := existing != nil && existing.Status == metav1.ConditionFalse
	var want *metav1.Condition
	if !p.r.schedulesUnreadable {
		var schedules agentv1alpha1.AgentScheduleList
		if err := p.r.List(ctx, &schedules, client.InNamespace(agent.Namespace)); err != nil {
			return fmt.Errorf("listing AgentSchedules: %w", err)
		}
		was, known := p.failing[key]
		if !known {
			was = chatDeliveryFailingFrom(existing)
		}
		var now map[string]bool
		want, now = chatDeliveryCondition(schedules.Items, was)
		p.failing[key] = now
	}
	base := agent.DeepCopy()
	switch {
	case want == nil:
		if !meta.RemoveStatusCondition(&agent.Status.Conditions, chatDeliveryConditionType) {
			return nil
		}
	case existing == nil || existing.Status != want.Status || existing.Reason != want.Reason || existing.Message != want.Message:
		meta.SetStatusCondition(&agent.Status.Conditions, *want)
	default:
		return nil
	}
	if err := p.r.Status().Patch(ctx, agent, client.MergeFromWithOptions(base, client.MergeFromWithOptimisticLock{})); err != nil {
		if apierrors.IsConflict(err) {
			logf.FromContext(ctx).WithName(chatDeliveryLogName).Info("the CR changed under the ChatDeliveryHealthy write; it is retried next poll",
				"platformagent", client.ObjectKeyFromObject(agent).String())
			return nil
		}
		return fmt.Errorf("patching the %s condition: %w", chatDeliveryConditionType, err)
	}
	if p.r.Recorder != nil {
		switch {
		case want == nil:
			if wasFalse && !p.r.schedulesUnreadable {
				p.r.Recorder.Event(agent, corev1.EventTypeNormal, chatDeliveryReasonNoChatSchedules,
					"No running schedule posts to chat any more, so ChatDeliveryHealthy is removed.")
			}
		case want.Status == metav1.ConditionFalse && !wasFalse:
			p.r.Recorder.Event(agent, corev1.EventTypeWarning, chatDeliveryReasonNotDelivered, want.Message)
		case want.Status == metav1.ConditionTrue && wasFalse:
			p.r.Recorder.Event(agent, corev1.EventTypeNormal, chatDeliveryReasonDelivered, "Scheduled reports are reaching chat again.")
		}
	}
	return nil
}
