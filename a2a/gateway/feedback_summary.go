package gateway

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"strings"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/feedbacksummary"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/apimachinery/pkg/version"
	"k8s.io/client-go/discovery"
	"k8s.io/client-go/dynamic"
)

// "/feedback summary" (docs/designs/chat-feedback-command.md, part 7; issue
// #3428): the gateway posts the install's usage and feedback summary itself,
// deterministically. The block, its audit and the two fixed notices are
// lib/feedbacksummary's, which the web console serves the same block from;
// what is here is the gateway's side: the PlatformAgent and /version reads
// (one read-only grant on its Role) and the roll-up of its own task records,
// one per task it started: a conversation's turn or a trigger's run.

const (
	//: Shared with the refused-notification digest's retention arithmetic.
	hoursPerDay = 24
	//: The record scan runs inside the conversation's turn; it gets this much
	//: of the turn budget, after which the block says the tasks are unavailable.
	usageSummaryScanTimeout = 10 * time.Second
	//: One clock on every API call the summary makes: the PlatformAgent get and
	//: the /version read both run under the turn's context and this client
	//: timeout, so a server that accepts and never answers cannot hold the
	//: conversation's worker.
	usageSummaryAPITimeout = 10 * time.Second
	serverVersionPath      = "/version"
	platformAgentGroup     = "kubeagents.x-k8s.io"
	platformAgentVersion   = "v1alpha1"
	platformAgentResource  = "platformagents"
	//: The gateway's Deployment is <agent>-a2a-gateway (the operator's
	//: a2aGatewayName); the resource name is what precedes the suffix.
	a2aGatewayNameSuffix = "-a2a-gateway"
	platformAgentNameEnv = "PLATFORM_AGENT_NAME"
)

// usageSource is what the summary reads from the cluster: the PlatformAgent
// resource as unstructured content, and the server version.
type usageSource interface {
	PlatformAgent(ctx context.Context) (map[string]any, error)
	ServerVersion(ctx context.Context) (string, error)
}

// k8sUsageSource reads through the gateway's own ServiceAccount: the Role
// grants get on the one named PlatformAgent, and /version needs no grant.
type k8sUsageSource struct {
	dyn       dynamic.Interface
	disc      discovery.DiscoveryInterface
	namespace string
	name      string
}

// newK8sUsageSource builds the in-cluster reader. The resource name is
// PLATFORM_AGENT_NAME when set, else the gateway's own Deployment name less
// its suffix.
func newK8sUsageSource(cfg *Config) (*k8sUsageSource, error) {
	name := strings.TrimSpace(os.Getenv(platformAgentNameEnv))
	if name == "" {
		name = strings.TrimSuffix(cfg.OwnerDeployment, a2aGatewayNameSuffix)
	}
	if name == "" {
		return nil, fmt.Errorf("the PlatformAgent name is unknown: set %s or A2A_OWNER_DEPLOYMENT", platformAgentNameEnv)
	}
	rc, err := InClusterRESTConfig()
	if err != nil {
		return nil, err
	}
	rc.Timeout = usageSummaryAPITimeout
	dyn, err := dynamic.NewForConfig(rc)
	if err != nil {
		return nil, err
	}
	disc, err := discovery.NewDiscoveryClientForConfig(rc)
	if err != nil {
		return nil, err
	}
	return &k8sUsageSource{dyn: dyn, disc: disc, namespace: cfg.Namespace, name: name}, nil
}

func (s *k8sUsageSource) PlatformAgent(ctx context.Context) (map[string]any, error) {
	gvr := schema.GroupVersionResource{Group: platformAgentGroup, Version: platformAgentVersion, Resource: platformAgentResource}
	obj, err := s.dyn.Resource(gvr).Namespace(s.namespace).Get(ctx, s.name, metav1.GetOptions{})
	if err != nil {
		return nil, err
	}
	return obj.UnstructuredContent(), nil
}

// ServerVersion reads /version under ctx. discovery's ServerVersion() takes
// no context, and a stalled server would otherwise hold the turn past its
// deadline.
func (s *k8sUsageSource) ServerVersion(ctx context.Context) (string, error) {
	raw, err := s.disc.RESTClient().Get().AbsPath(serverVersionPath).Do(ctx).Raw()
	if err != nil {
		return "", err
	}
	var info version.Info
	if err := json.Unmarshal(raw, &info); err != nil {
		return "", err
	}
	return info.GitVersion, nil
}

// addToRollup counts one record's tasks that started inside the window, by
// outcome and by trigger. The record's key says the trigger: a schedule's
// runs share the record triggerConversationKey names, an event trigger's run
// has a trigger: record of its own, and every other record is a
// conversation's, whose tasks (and the children they started) are chat.
func addToRollup(r *feedbacksummary.TaskRollup, rec *SessionRecord, cutoff time.Time) {
	for _, task := range rec.Tasks {
		if task.StartedAt.IsZero() || task.StartedAt.Before(cutoff) {
			continue
		}
		r.Total++
		switch {
		case strings.HasPrefix(rec.Key, triggerConversationPrefix+lib.TriggerSourceSchedule+"/"):
			r.Cron++
		case strings.HasPrefix(rec.Key, triggerConversationPrefix):
			r.Event++
		default:
			r.Chat++
		}
		switch {
		// Running is spelled as every other reader spells it: a detached
		// ActiveTask is a stop already sent, and its TaskRef carries Canceled.
		case rec.ActiveTask != nil && !rec.ActiveTask.Detached && rec.ActiveTask.TaskID == task.ID:
			r.Active++
		case task.Canceled:
			r.Cancelled++
		default:
			r.Ended++
		}
	}
}

// rollupRecords folds every record that each yields into the roll-up; the
// gateway streams the bucket through it, a test hands it a slice.
func rollupRecords(each func(func(*SessionRecord)) error, now time.Time, window time.Duration) (feedbacksummary.TaskRollup, error) {
	cutoff := now.Add(-window)
	var r feedbacksummary.TaskRollup
	if err := each(func(rec *SessionRecord) { addToRollup(&r, rec, cutoff) }); err != nil {
		return feedbacksummary.TaskRollup{}, err
	}
	return r, nil
}

// feedbackSummary answers "/feedback summary" in place: the block, or one of
// the two fixed notices. Nothing about the conversation's task state changes,
// and no error text reaches chat.
func (g *Gateway) feedbackSummary(ctx context.Context, rec *SessionRecord) {
	if g.usage == nil {
		g.log.Warn("feedback summary unavailable: no usage source", "conversation", rec.Key)
		g.post(rec.Key, feedbacksummary.UnavailableNotice)
		return
	}
	cr, err := g.usage.PlatformAgent(ctx)
	if err != nil {
		g.log.Warn("feedback summary unavailable", "conversation", rec.Key, "err", err)
		g.post(rec.Key, feedbacksummary.UnavailableNotice)
		return
	}
	version, err := g.usage.ServerVersion(ctx)
	if err != nil {
		g.log.Warn("feedback summary: server version unavailable", "err", err)
		version = ""
	}
	now := time.Now()
	window := feedbacksummary.Window(g.cfg.SessionTTL)
	tasks, err := g.scanTaskRollup(ctx, now, window)
	haveTasks := err == nil
	if err != nil {
		g.log.Warn("feedback summary: task records unavailable", "err", err)
	}
	text, leaked := feedbacksummary.Answer(now, cr, version, window, tasks, haveTasks)
	if leaked > 0 {
		g.log.Warn("feedback summary refused: the block named identifiers of the install", "conversation", rec.Key, "count", leaked)
		g.post(rec.Key, text)
		return
	}
	g.log.Info("feedback summary", "conversation", rec.Key)
	g.post(rec.Key, text)
}

// scanTaskRollup reads the bucket as the busy count does, through one KV
// watch stream (eachSessionRecord) rather than a Get per record, under its
// own budget: a large bucket costs this conversation at most
// usageSummaryScanTimeout of its turn and then reads "unavailable".
func (g *Gateway) scanTaskRollup(ctx context.Context, now time.Time, window time.Duration) (feedbacksummary.TaskRollup, error) {
	ctx, cancel := context.WithTimeout(ctx, usageSummaryScanTimeout)
	defer cancel()
	return rollupRecords(func(fn func(*SessionRecord)) error { return g.reg.eachSessionRecord(ctx, fn) }, now, window)
}
