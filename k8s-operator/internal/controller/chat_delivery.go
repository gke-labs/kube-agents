package controller

import (
	"context"
	"fmt"
	"slices"
	"strings"
	"time"

	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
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

// chatScheduleFailing reports whether s is failing, and why. The
// AgentSchedule controller keeps status.deliveryFailing from every final
// delivery: set at the second failed post in a row, cleared at the next
// post, and kept while silent or unconfirmed runs push the failures out of
// the ten runs a schedule keeps. A status written before that field
// existed is read from its runs.
func chatScheduleFailing(s *agentv1alpha1.AgentSchedule) (bool, string) {
	if s.Status.DeliveryFailing {
		return true, s.Status.DeliveryFailingReason
	}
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
	return false, ""
}

// chatScheduleRuns reports whether s is one whose runs bear on the
// condition: it posts to chat, isn't suspended, and the AgentSchedule
// controller has accepted it. A schedule that runs no more, or that no
// controller has seen, could never record the post that clears it.
func chatScheduleRuns(s *agentv1alpha1.AgentSchedule) bool {
	if mode := s.Spec.Delivery.Mode; mode != "" && mode != chatDeliveryModeChat {
		return false
	}
	if s.Spec.Suspend {
		return false
	}
	c := meta.FindStatusCondition(s.Status.Conditions, agentv1alpha1.AgentScheduleConditionAccepted)
	return c != nil && c.Status == metav1.ConditionTrue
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
// whose namespace holds schedules, or nil when none of them posts to chat.
// A message names schedules and the gateway's fixed reason tokens only,
// never a chat platform's error text.
func chatDeliveryCondition(schedules []agentv1alpha1.AgentSchedule) *metav1.Condition {
	var chat, failing, unconfirmed []string
	for i := range schedules {
		s := &schedules[i]
		if !chatScheduleRuns(s) {
			continue
		}
		chat = append(chat, s.Name)
		if bad, reason := chatScheduleFailing(s); bad {
			if reason == "" {
				reason = "no reason recorded"
			}
			failing = append(failing, fmt.Sprintf("%s (%s)", s.Name, reason))
			continue
		}
		if chatScheduleUnconfirmed(s) {
			unconfirmed = append(unconfirmed, s.Name)
		}
	}
	switch {
	case len(chat) == 0:
		return nil
	case len(failing) > 0:
		return &metav1.Condition{
			Type:   chatDeliveryConditionType,
			Status: metav1.ConditionFalse,
			Reason: chatDeliveryReasonNotDelivered,
			Message: fmt.Sprintf("Scheduled reports are not reaching chat: posts failed for %s with no post since. "+
				"The A2A gateway's log has the chat platform's answer; `kubectl get agentschedule -o yaml` shows each run's delivery.",
				chatDeliveryNames(failing)),
		}
	case len(unconfirmed) > 0:
		return &metav1.Condition{
			Type:   chatDeliveryConditionType,
			Status: metav1.ConditionTrue,
			Reason: chatDeliveryReasonUnconfirmed,
			Message: fmt.Sprintf("No scheduled report is failing, but the last %d posts of %s have no known outcome; they may or may not be in the channel.",
				chatDeliveryUnconfirmedStreak, chatDeliveryNames(unconfirmed)),
		}
	}
	return &metav1.Condition{
		Type:    chatDeliveryConditionType,
		Status:  metav1.ConditionTrue,
		Reason:  chatDeliveryReasonDelivered,
		Message: "Scheduled reports are reaching chat.",
	}
}

// ChatDeliveryPoller writes the cluster's active PlatformAgent's ChatDeliveryHealthy
// condition from its namespace's AgentSchedules, on the usage poller's
// cadence, on the leader only. It emits a Warning when the condition turns
// False and a Normal when it recovers from False.
type ChatDeliveryPoller struct {
	r              *PlatformAgentReconciler
	firstPollDelay time.Duration
	pollInterval   time.Duration
	// scheduleReconciler is set by cmd/main.go when it registers the
	// AgentSchedule reconciler, the only writer of the deliveries this reads.
	scheduleReconciler bool
}

// NewChatDeliveryPoller is the poller main.go adds to the manager.
func NewChatDeliveryPoller(r *PlatformAgentReconciler) *ChatDeliveryPoller {
	return &ChatDeliveryPoller{r: r, firstPollDelay: chatDeliveryFirstPollDelay, pollInterval: chatDeliveryPollInterval}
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
// (activeAgentKeys). When no AgentSchedule reconciler runs (schedules off,
// AgentSchedules or AgentProfiles unreadable), nothing records a delivery,
// so the condition is removed rather than left stale.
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

// ScheduleReconcilerRegistered tells the poller that cmd/main.go registered
// the AgentSchedule reconciler. Call it before the manager starts. Until it
// is called the poller removes the condition, since main.go skips that
// reconciler on gates the poller can't all see (a missing AgentProfile CRD).
func (p *ChatDeliveryPoller) ScheduleReconcilerRegistered() { p.scheduleReconciler = true }

// schedulesRun reports whether an AgentSchedule reconciler runs to record
// deliveries: main.go registered it, schedules weren't switched off since,
// and the operator can still read schedules and profiles.
func (p *ChatDeliveryPoller) schedulesRun() bool {
	return p.scheduleReconciler && AgentSchedulesEnabled() && !p.r.schedulesUnreadable && !p.r.agentProfilesUnreadable
}

func (p *ChatDeliveryPoller) pollAgent(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	existing := meta.FindStatusCondition(agent.Status.Conditions, chatDeliveryConditionType)
	wasFalse := existing != nil && existing.Status == metav1.ConditionFalse
	var want *metav1.Condition
	if p.schedulesRun() {
		var schedules agentv1alpha1.AgentScheduleList
		if err := p.r.List(ctx, &schedules, client.InNamespace(agent.Namespace)); err != nil {
			return fmt.Errorf("listing AgentSchedules: %w", err)
		}
		want = chatDeliveryCondition(schedules.Items)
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
			if wasFalse && p.schedulesRun() {
				p.r.Recorder.Event(agent, corev1.EventTypeNormal, chatDeliveryReasonNoChatSchedules,
					"No running schedule posts to chat any more, so ChatDeliveryHealthy is removed.")
			}
		case want.Status == metav1.ConditionFalse && !wasFalse:
			p.r.Recorder.Event(agent, corev1.EventTypeWarning, chatDeliveryReasonNotDelivered, want.Message)
		case want.Status == metav1.ConditionTrue && wasFalse && want.Reason == chatDeliveryReasonUnconfirmed:
			// No schedule is failing, but none is confirmed either: say that,
			// not that reports are reaching chat again.
			p.r.Recorder.Event(agent, corev1.EventTypeNormal, chatDeliveryReasonUnconfirmed, want.Message)
		case want.Status == metav1.ConditionTrue && wasFalse:
			p.r.Recorder.Event(agent, corev1.EventTypeNormal, chatDeliveryReasonDelivered, "Scheduled reports are reaching chat again.")
		}
	}
	return nil
}
