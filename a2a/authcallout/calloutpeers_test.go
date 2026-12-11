package authcallout

import (
	"context"
	"errors"
	"log/slog"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/kubernetes/fake"
)

const (
	peerSelf      = "agent-a2a-callout-7d9c-abcde"
	peerOther     = "agent-a2a-callout-7d9c-fghij"
	peerNamespace = "kubeagents-system"
	peerSelector  = "app=agent-a2a-callout"
	peerImage     = "registry.example/a2a-authcallout:1.2.0"
	peerOldImage  = "registry.example/a2a-authcallout:1.1.0"
	peerPeriod    = 2 * time.Second
)

type fakePeerLister struct {
	peers []CalloutPeer
	err   error
}

func (l *fakePeerLister) ListCalloutPeers(context.Context) ([]CalloutPeer, error) {
	return l.peers, l.err
}

func currentPeers() []CalloutPeer {
	return []CalloutPeer{
		{Name: peerSelf, HasLabel: true, Image: peerImage},
		{Name: peerOther, HasLabel: true, Image: peerImage},
	}
}

type peerClock struct{ at time.Time }

func (c *peerClock) now() time.Time { return c.at }

func newPeerWatch(t *testing.T, l CalloutPeerLister, c *peerClock) *CalloutPeerWatch {
	t.Helper()
	w, err := NewCalloutPeerWatch(l, peerSelf, peerPeriod, c.now)
	if err != nil {
		t.Fatalf("NewCalloutPeerWatch: %v", err)
	}
	return w
}

func list(t *testing.T, w *CalloutPeerWatch) bool {
	t.Helper()
	current, _ := w.CurrentNow(context.Background())
	return current
}

func TestCalloutPeers_ANewReplicaKnowsNothing(t *testing.T) {
	c := &peerClock{at: workerKeyT0}
	w := newPeerWatch(t, &fakePeerLister{peers: currentPeers()}, c)
	if _, ok := w.CurrentSince(); ok {
		t.Fatalf("a replica that has made no list reports a series")
	}
	if !list(t, w) {
		t.Fatalf("a list of current replicas is not current")
	}
	since, ok := w.CurrentSince()
	if !ok || !since.Equal(workerKeyT0) {
		t.Fatalf("CurrentSince = %v, %v; want the time of the first list", since, ok)
	}
}

// The series keeps its start while every list is current and no gap is
// longer than two periods.
func TestCalloutPeers_TheSeriesKeepsItsStart(t *testing.T) {
	c := &peerClock{at: workerKeyT0}
	w := newPeerWatch(t, &fakePeerLister{peers: currentPeers()}, c)
	for i := 0; i < 5; i++ {
		list(t, w)
		c.at = c.at.Add(peerPeriod)
	}
	since, ok := w.CurrentSince()
	if !ok || !since.Equal(workerKeyT0) {
		t.Fatalf("CurrentSince = %v, %v; want the start of the series", since, ok)
	}
}

func TestCalloutPeers_ListsThatAreNotCurrent(t *testing.T) {
	for name, peers := range map[string][]CalloutPeer{
		"a pod with no label": {
			{Name: peerSelf, HasLabel: true, Image: peerImage},
			{Name: peerOther, HasLabel: false, Image: peerImage},
		},
		"a pod with another image string": {
			{Name: peerSelf, HasLabel: true, Image: peerImage},
			{Name: peerOther, HasLabel: true, Image: peerOldImage},
		},
		"this replica is not in the list": {
			{Name: peerOther, HasLabel: true, Image: peerImage},
		},
		"this replica has no label": {
			{Name: peerSelf, HasLabel: false, Image: peerImage},
		},
		"this replica's image is not known": {
			{Name: peerSelf, HasLabel: true},
			{Name: peerOther, HasLabel: true},
		},
		"no pod at all": nil,
	} {
		t.Run(name, func(t *testing.T) {
			c := &peerClock{at: workerKeyT0}
			l := &fakePeerLister{peers: currentPeers()}
			w := newPeerWatch(t, l, c)
			list(t, w)

			l.peers = peers
			c.at = c.at.Add(peerPeriod)
			if list(t, w) {
				t.Fatalf("the list is current")
			}
			if _, ok := w.CurrentSince(); ok {
				t.Fatalf("the series survived a list that is not current")
			}

			// The next current list starts a new series, at its own time.
			l.peers = currentPeers()
			c.at = c.at.Add(peerPeriod)
			list(t, w)
			since, ok := w.CurrentSince()
			if !ok || !since.Equal(c.at) {
				t.Fatalf("CurrentSince = %v, %v; want a new series at %v", since, ok, c.at)
			}
		})
	}
}

func TestCalloutPeers_AFailedOrLateListBreaksTheSeries(t *testing.T) {
	c := &peerClock{at: workerKeyT0}
	l := &fakePeerLister{peers: currentPeers()}
	w := newPeerWatch(t, l, c)
	list(t, w)

	l.err = errors.New("the API server did not answer")
	c.at = c.at.Add(peerPeriod)
	if list(t, w) {
		t.Fatalf("a failed list is current")
	}
	if _, ok := w.CurrentSince(); ok {
		t.Fatalf("the series survived a failed list")
	}

	// A late list: the lists stopped for longer than two periods. The series
	// is not known in the gap, and the next list starts a new one.
	l.err = nil
	c.at = c.at.Add(peerPeriod)
	list(t, w)
	start := c.at
	c.at = c.at.Add(2*peerPeriod + time.Second)
	if _, ok := w.CurrentSince(); ok {
		t.Fatalf("the series is known %v after its newest list", c.at.Sub(start))
	}
	list(t, w)
	since, ok := w.CurrentSince()
	if !ok || !since.Equal(c.at) {
		t.Fatalf("CurrentSince = %v, %v; want a new series at %v, after the gap", since, ok, c.at)
	}
}

func TestCalloutPeers_ANewSeriesStartsAtTheNextCleanList(t *testing.T) {
	c := &peerClock{at: workerKeyT0}
	l := &fakePeerLister{peers: currentPeers()}
	w := newPeerWatch(t, l, c)
	list(t, w)

	// The lists failed for 15 periods, so the replica does not know which pods
	// ran in that time.
	l.err = errors.New("the API server did not answer")
	for i := 0; i < 15; i++ {
		c.at = c.at.Add(peerPeriod)
		list(t, w)
	}
	l.err = nil
	c.at = c.at.Add(peerPeriod)
	list(t, w)
	since, ok := w.CurrentSince()
	if !ok || !since.Equal(c.at) {
		t.Fatalf("CurrentSince = %v, %v; want %v, the first list after the gap", since, ok, c.at)
	}
}

func calloutPod(name string, labelled bool, image string, edit func(*corev1.Pod)) *corev1.Pod {
	p := &corev1.Pod{
		ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: peerNamespace, Labels: map[string]string{"app": "agent-a2a-callout"}},
		Spec:       corev1.PodSpec{Containers: []corev1.Container{{Name: calloutContainerName, Image: image}}},
	}
	if labelled {
		p.Labels[CalloutWorkerKeyLabel] = CalloutWorkerKeyLabelValue
	}
	if edit != nil {
		edit(p)
	}
	return p
}

// The lister returns every pod the selector matches: one that is ending and
// one that is pending count like any other.
func TestCalloutPeers_APodWithADeletionTimeCounts(t *testing.T) {
	ending := metav1.NewTime(workerKeyT0)
	client := fake.NewSimpleClientset(
		calloutPod(peerSelf, true, peerImage, nil),
		calloutPod(peerOther, false, peerOldImage, func(p *corev1.Pod) {
			p.DeletionTimestamp = &ending
			p.Finalizers = []string{"example.com/keep"}
		}),
		calloutPod("agent-a2a-callout-7d9c-pend1", true, peerImage, func(p *corev1.Pod) { p.Status.Phase = corev1.PodPending }),
		// Another workload in the namespace is not the callout's.
		&corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: "gateway-1", Namespace: peerNamespace, Labels: map[string]string{"app": "agent-a2a-gateway"}}},
	)
	l, err := NewKubeCalloutPeerLister(client, peerNamespace, peerSelector)
	if err != nil {
		t.Fatalf("NewKubeCalloutPeerLister: %v", err)
	}
	peers, err := l.ListCalloutPeers(context.Background())
	if err != nil {
		t.Fatalf("ListCalloutPeers: %v", err)
	}
	if len(peers) != 3 {
		t.Fatalf("%d peers, want the callout's three pods: %+v", len(peers), peers)
	}
	if calloutPeersCurrent(peers, peerSelf) {
		t.Fatalf("a list with an ending pod of another version is current")
	}
	for _, p := range peers {
		if p.Name == peerOther && (p.HasLabel || p.Image != peerOldImage) {
			t.Fatalf("the ending pod was read as %+v", p)
		}
	}
}

func TestCalloutPeers_AnotherImageStringIsNotCurrent(t *testing.T) {
	client := fake.NewSimpleClientset(
		calloutPod(peerSelf, true, peerImage, nil),
		calloutPod(peerOther, true, peerOldImage, nil),
	)
	l, _ := NewKubeCalloutPeerLister(client, peerNamespace, peerSelector)
	c := &peerClock{at: workerKeyT0}
	w := newPeerWatch(t, l, c)
	if list(t, w) {
		t.Fatalf("a labelled pod with another image string is current")
	}

	// The label value is part of the mark.
	client = fake.NewSimpleClientset(
		calloutPod(peerSelf, true, peerImage, nil),
		calloutPod(peerOther, true, peerImage, func(p *corev1.Pod) { p.Labels[CalloutWorkerKeyLabel] = "v0" }),
	)
	l, _ = NewKubeCalloutPeerLister(client, peerNamespace, peerSelector)
	if list(t, newPeerWatch(t, l, c)) {
		t.Fatalf("a pod with another value of the label is current")
	}

	client = fake.NewSimpleClientset(calloutPod(peerSelf, true, peerImage, nil), calloutPod(peerOther, true, peerImage, nil))
	l, _ = NewKubeCalloutPeerLister(client, peerNamespace, peerSelector)
	if !list(t, newPeerWatch(t, l, c)) {
		t.Fatalf("two labelled pods of one image are not current")
	}
}

// The image of a callout pod is the image of its container `callout`. Another
// container of the pod does not give it, whatever its place in the pod spec.
func TestCalloutPeers_TheImageIsTheCalloutContainers(t *testing.T) {
	withSidecarFirst := func(sidecarImage, calloutImage string) func(*corev1.Pod) {
		return func(p *corev1.Pod) {
			p.Spec.Containers = []corev1.Container{
				{Name: "sidecar", Image: sidecarImage},
				{Name: calloutContainerName, Image: calloutImage},
			}
		}
	}
	c := &peerClock{at: workerKeyT0}

	client := fake.NewSimpleClientset(
		calloutPod(peerSelf, true, peerImage, nil),
		calloutPod(peerOther, true, "", withSidecarFirst(peerOldImage, peerImage)),
	)
	l, _ := NewKubeCalloutPeerLister(client, peerNamespace, peerSelector)
	if !list(t, newPeerWatch(t, l, c)) {
		t.Fatalf("a pod whose callout container has the image of this replica is not current")
	}

	client = fake.NewSimpleClientset(
		calloutPod(peerSelf, true, peerImage, nil),
		calloutPod(peerOther, true, "", withSidecarFirst(peerImage, peerOldImage)),
	)
	l, _ = NewKubeCalloutPeerLister(client, peerNamespace, peerSelector)
	if list(t, newPeerWatch(t, l, c)) {
		t.Fatalf("a pod whose callout container has another image is current")
	}
}

// blockingPeerLister gives its first list no answer until the list's own
// context ends, and answers each later list.
type blockingPeerLister struct {
	calls  atomic.Int32
	second chan struct{}
}

func (l *blockingPeerLister) ListCalloutPeers(ctx context.Context) ([]CalloutPeer, error) {
	switch l.calls.Add(1) {
	case 1:
		<-ctx.Done()
		return nil, ctx.Err()
	case 2:
		close(l.second)
	}
	return currentPeers(), nil
}

// Run gives each list one period: a list that gets no answer ends with its
// own time limit, and the next list comes.
func TestCalloutPeers_RunGivesEachListOnePeriod(t *testing.T) {
	l := &blockingPeerLister{second: make(chan struct{})}
	w, err := NewCalloutPeerWatch(l, peerSelf, 10*time.Millisecond, nil)
	if err != nil {
		t.Fatalf("NewCalloutPeerWatch: %v", err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go w.Run(ctx)
	select {
	case <-l.second:
	case <-time.After(time.Minute):
		// A far backstop: a list with no time limit holds the loop for good.
		t.Fatal("no second list came: the first list held the loop")
	}
	if _, ok := w.CurrentSince(); ok && l.calls.Load() < 2 {
		t.Fatal("a series started with no clean list")
	}
}

// The watch's log names the pod that is not of this version, one time for
// each reason, and says the step; a list that failed and the first clean list
// each get their line too.
func TestCalloutPeers_TheLogNamesThePodThatIsNotOfThisVersion(t *testing.T) {
	var out strings.Builder
	l := &fakePeerLister{peers: []CalloutPeer{
		{Name: peerSelf, HasLabel: true, Image: peerImage},
		{Name: peerOther, HasLabel: false, Image: peerOldImage},
	}}
	c := &peerClock{at: workerKeyT0}
	w := newPeerWatch(t, l, c)
	w.Log = slog.New(slog.NewTextHandler(&out, nil))

	for i := 0; i < 3; i++ {
		if list(t, w) {
			t.Fatalf("a list with a pod that has no label is current")
		}
	}
	if got := strings.Count(out.String(), peerOther); got != 1 {
		t.Fatalf("the log names the pod with no label %d times in three equal lists, want 1: %s", got, out.String())
	}
	if !strings.Contains(out.String(), "delete it") {
		t.Errorf("the log does not say the step: %s", out.String())
	}

	out.Reset()
	l.peers[1] = CalloutPeer{Name: peerOther, HasLabel: true, Image: peerOldImage}
	list(t, w)
	if !strings.Contains(out.String(), peerOther) || !strings.Contains(out.String(), peerOldImage) {
		t.Errorf("the log does not name the pod with another image and that image: %s", out.String())
	}

	out.Reset()
	l.peers, l.err = nil, errors.New("the API server did not answer")
	list(t, w)
	if !strings.Contains(out.String(), "the API server did not answer") {
		t.Errorf("the log does not have the error of a failed list: %s", out.String())
	}

	out.Reset()
	l.peers, l.err = currentPeers(), nil
	list(t, w)
	list(t, w)
	if got := strings.Count(out.String(), "level=INFO"); got != 1 {
		t.Errorf("two clean lists gave %d lines, want one line for the first: %s", got, out.String())
	}
}

func TestCalloutPeers_TheWatchNeedsItsParts(t *testing.T) {
	if _, err := NewCalloutPeerWatch(nil, peerSelf, peerPeriod, nil); err == nil {
		t.Errorf("a watch with no lister was built")
	}
	if _, err := NewCalloutPeerWatch(&fakePeerLister{}, "", peerPeriod, nil); err == nil {
		t.Errorf("a watch with no pod name was built")
	}
	if _, err := NewKubeCalloutPeerLister(fake.NewSimpleClientset(), peerNamespace, ""); err == nil {
		t.Errorf("a lister with no selector was built")
	}
}
