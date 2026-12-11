package authcallout

import (
	"context"
	"encoding/base64"
	"errors"
	"fmt"
	"net/netip"
	"strings"
	"time"

	"github.com/nats-io/jwt/v2"
	"github.com/nats-io/nkeys"
	coordinationv1 "k8s.io/api/coordination/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/kubernetes"
)

const (
	// DefaultWorkerKeyMargin is how much later than a time read from another
	// clock a worker container must have started before the two are told
	// apart. The container's start is the node's clock; the record's write
	// time and the peers' series are this replica's or another's.
	DefaultWorkerKeyMargin = 10 * time.Second

	// profileWorkerContainerName is the worker container of a profile pod, as
	// the operator renders it.
	profileWorkerContainerName = "worker"

	// workerKeyRecordPrefix names a pod's record after the pod's UID, so a new
	// pod under an old pod's name has a record of its own.
	workerKeyRecordPrefix = "a2a-worker-key-"
	// workerKeyRecordLabel marks the records among the namespace's Leases.
	workerKeyRecordLabel      = "kubeagents.x-k8s.io/a2a-worker-key"
	workerKeyRecordLabelValue = "true"

	// workerKeyWriteAttempts bounds how often one decision reads the record
	// again after another replica's write won.
	workerKeyWriteAttempts = 3

	podAPIVersion = "v1"
	podKind       = "Pod"

	// serviceAccountUsernameParts is system:serviceaccount:<namespace>:<name>.
	serviceAccountUsernameParts     = 4
	serviceAccountUsernameNamespace = 2
)

var (
	// ErrWorkerKeyRecordExists is CreateRecord's answer when the pod has a
	// record already; ErrWorkerKeyRecordChanged is UpdateRecord's when the
	// record changed after it was read. Either way the decision reads again.
	ErrWorkerKeyRecordExists  = errors.New("the pod has a key record already")
	ErrWorkerKeyRecordChanged = errors.New("the pod's key record changed after it was read")
)

// WorkerPod is what the key check reads of a profile worker's pod.
type WorkerPod struct {
	Name string
	UID  string
	// IPs are status.podIPs.
	IPs []string
	// WorkerRunning and WorkerStartedAt describe the worker container as the
	// pod status shows it now.
	WorkerRunning   bool
	WorkerStartedAt time.Time
}

// WorkerKeyRecord is the one key the bus admits for a pod.
type WorkerKeyRecord struct {
	PublicKey string
	// WrittenAt is the writing replica's clock at the write.
	WrittenAt time.Time
	// ResourceVersion is the record's, for UpdateRecord; empty on a create.
	ResourceVersion string
}

// WorkerKeyClient reads a worker's pod and reads and writes its record. Every
// read is the API server's own answer, never a cache, so each decision uses
// the record as it is at that time.
type WorkerKeyClient interface {
	Pod(ctx context.Context, namespace, name string) (WorkerPod, error)
	Record(ctx context.Context, namespace, podUID string) (rec WorkerKeyRecord, found bool, err error)
	CreateRecord(ctx context.Context, namespace string, pod WorkerPod, rec WorkerKeyRecord) error
	UpdateRecord(ctx context.Context, namespace string, pod WorkerPod, rec WorkerKeyRecord) error
}

// WorkerKeys is the worker key check's configuration. With it set, every
// connection of a profile pod must sign the server's nonce with the one key
// recorded for its pod, from the pod's own address.
type WorkerKeys struct {
	Client WorkerKeyClient
	Peers  CalloutPeers
	// Margin defaults to DefaultWorkerKeyMargin.
	Margin time.Duration
}

// admitWorkerKey is the key check for one connection of a profile pod. A nil
// error admits; every error refuses, and the worker tries again.
//
// A key is set or changed only for the first connection of a new worker
// container. The worker is that container's first process, and it connects
// before it takes a task. The pod status says which container that is. Three
// conditions hold the key to that first connection: the connection's address
// is the pod's; the container started after the record's last write; and it
// started after every replica of the callout ran this check, as the peers
// report it.
func (s *Service) admitWorkerKey(ctx context.Context, req *jwt.AuthorizationRequestClaims, att Attested) error {
	wk := s.workerKeys
	key, err := verifiedWorkerKey(req)
	if err != nil {
		return err
	}
	namespace, err := serviceAccountNamespace(att.ServiceAccount)
	if err != nil {
		return err
	}

	pod, err := wk.Client.Pod(ctx, namespace, att.PodName)
	if err != nil {
		return fmt.Errorf("read the pod: %w", err)
	}
	if pod.UID != att.PodUID {
		return fmt.Errorf("the pod read back is not the pod the token is bound to")
	}
	if !podHasAddress(pod, req.ClientInformation.Host) {
		return fmt.Errorf("the connection does not come from an address of the pod")
	}
	if !pod.WorkerRunning {
		return fmt.Errorf("the pod status shows no running worker container")
	}

	for attempt := 0; attempt < workerKeyWriteAttempts; attempt++ {
		rec, found, err := wk.Client.Record(ctx, namespace, pod.UID)
		if err != nil {
			return fmt.Errorf("read the pod's key record: %w", err)
		}
		if found && rec.PublicKey == key {
			return nil
		}
		if found && !pod.WorkerStartedAt.After(rec.WrittenAt.Add(s.workerKeyMargin)) {
			return fmt.Errorf("the key of this connection is not the key of the pod")
		}
		if err := s.workerContainerIsNew(ctx, pod); err != nil {
			return err
		}
		next := WorkerKeyRecord{PublicKey: key, WrittenAt: s.now(), ResourceVersion: rec.ResourceVersion}
		if found {
			err = wk.Client.UpdateRecord(ctx, namespace, pod, next)
		} else {
			err = wk.Client.CreateRecord(ctx, namespace, pod, next)
		}
		switch {
		case err == nil:
			// The public key alone identifies no worker: the pod does.
			s.log.Info("a profile worker pod's key is set", "namespace", namespace, "pod", att.PodName, "podUID", pod.UID, "replacesAKey", found)
			return nil
		case errors.Is(err, ErrWorkerKeyRecordExists), errors.Is(err, ErrWorkerKeyRecordChanged):
			// Another replica wrote first. Read what it wrote and decide again.
			continue
		default:
			return fmt.Errorf("write the pod's key record: %w", err)
		}
	}
	return fmt.Errorf("the pod's key record kept changing; try again")
}

// workerContainerIsNew says whether the pod's worker container started after
// every replica of the callout ran this check. Only for such a container does
// this check decide the first connection.
//
// The series of lists is read before and after the decision's own list, and
// the two reads must give the same start: a series that ended in between, and
// a new one that the decision's own list started, set no key.
func (s *Service) workerContainerIsNew(ctx context.Context, pod WorkerPod) error {
	since, ok := s.workerKeys.Peers.CurrentSince()
	if !ok {
		return fmt.Errorf("no key is set now: this replica does not know yet since when every replica of this service is of this version")
	}
	if !pod.WorkerStartedAt.After(since.Add(s.workerKeyMargin)) {
		return fmt.Errorf("the worker container started before every replica of this service was of this version; a new container gets a key")
	}
	current, err := s.workerKeys.Peers.CurrentNow(ctx)
	if err != nil {
		return fmt.Errorf("list this service's replicas: %w", err)
	}
	if !current {
		return fmt.Errorf("no key is set now: not every replica of this service is of this version")
	}
	if again, ok := s.workerKeys.Peers.CurrentSince(); !ok || !again.Equal(since) {
		return fmt.Errorf("no key is set now: the replicas of this service changed during this decision")
	}
	return nil
}

// verifiedWorkerKey returns the public key the connection signed the server's
// nonce with. The signature check of a worker's key is done here.
func verifiedWorkerKey(req *jwt.AuthorizationRequestClaims) (string, error) {
	key, sig, nonce := req.ConnectOptions.Nkey, req.ConnectOptions.SignedNonce, req.ClientInformation.Nonce
	if key == "" || sig == "" || nonce == "" {
		return "", fmt.Errorf("the connection presents no signed key")
	}
	if !nkeys.IsValidPublicUserKey(key) {
		return "", fmt.Errorf("the connection's key is not a user key")
	}
	raw, err := base64.RawURLEncoding.DecodeString(sig)
	if err != nil {
		// nats.go pads nothing, but a client may: accept the padded form too.
		if raw, err = base64.URLEncoding.DecodeString(sig); err != nil {
			return "", fmt.Errorf("the connection's signature does not decode")
		}
	}
	kp, err := nkeys.FromPublicKey(key)
	if err != nil {
		return "", fmt.Errorf("the connection's key does not parse")
	}
	if err := kp.Verify([]byte(nonce), raw); err != nil {
		return "", fmt.Errorf("the connection's signature is not its key's")
	}
	return key, nil
}

// podHasAddress says whether host is one of the pod's addresses, compared as
// addresses and not as text.
func podHasAddress(pod WorkerPod, host string) bool {
	h, err := netip.ParseAddr(host)
	if err != nil {
		return false
	}
	for _, ip := range pod.IPs {
		if a, err := netip.ParseAddr(ip); err == nil && a.Unmap() == h.Unmap() {
			return true
		}
	}
	return false
}

// serviceAccountNamespace returns the namespace of a TokenReview username.
func serviceAccountNamespace(username string) (string, error) {
	parts := strings.Split(username, ":")
	if len(parts) != serviceAccountUsernameParts || parts[serviceAccountUsernameNamespace] == "" {
		return "", fmt.Errorf("%q is not a ServiceAccount username", username)
	}
	return parts[serviceAccountUsernameNamespace], nil
}

// kubeWorkerKeyClient is the WorkerKeyClient of a running replica: the pod
// from the API server, the record a Lease in the pod's namespace that the pod
// owns, so the record goes when the pod does.
type kubeWorkerKeyClient struct {
	client kubernetes.Interface
}

// NewKubeWorkerKeyClient builds the client.
func NewKubeWorkerKeyClient(client kubernetes.Interface) (WorkerKeyClient, error) {
	if client == nil {
		return nil, fmt.Errorf("the worker key client needs a Kubernetes client")
	}
	return &kubeWorkerKeyClient{client: client}, nil
}

func (c *kubeWorkerKeyClient) Pod(ctx context.Context, namespace, name string) (WorkerPod, error) {
	pod, err := c.client.CoreV1().Pods(namespace).Get(ctx, name, metav1.GetOptions{})
	if err != nil {
		return WorkerPod{}, err
	}
	return workerPodOf(pod), nil
}

func workerPodOf(pod *corev1.Pod) WorkerPod {
	p := WorkerPod{Name: pod.Name, UID: string(pod.UID)}
	for _, ip := range pod.Status.PodIPs {
		p.IPs = append(p.IPs, ip.IP)
	}
	for i := range pod.Status.ContainerStatuses {
		cs := &pod.Status.ContainerStatuses[i]
		if cs.Name != profileWorkerContainerName {
			continue
		}
		if cs.State.Running != nil {
			p.WorkerRunning = true
			p.WorkerStartedAt = cs.State.Running.StartedAt.Time
		}
		break
	}
	return p
}

func workerKeyRecordName(podUID string) string {
	return workerKeyRecordPrefix + podUID
}

func (c *kubeWorkerKeyClient) Record(ctx context.Context, namespace, podUID string) (WorkerKeyRecord, bool, error) {
	lease, err := c.client.CoordinationV1().Leases(namespace).Get(ctx, workerKeyRecordName(podUID), metav1.GetOptions{})
	if apierrors.IsNotFound(err) {
		return WorkerKeyRecord{}, false, nil
	}
	if err != nil {
		return WorkerKeyRecord{}, false, err
	}
	rec := WorkerKeyRecord{ResourceVersion: lease.ResourceVersion}
	if lease.Spec.HolderIdentity != nil {
		rec.PublicKey = *lease.Spec.HolderIdentity
	}
	if lease.Spec.RenewTime != nil {
		rec.WrittenAt = lease.Spec.RenewTime.Time
	}
	if rec.PublicKey == "" || rec.WrittenAt.IsZero() {
		// A record with no key or no write time is incomplete. It is an error,
		// and it is not the same as no record.
		return WorkerKeyRecord{}, false, fmt.Errorf("the pod's key record is incomplete")
	}
	return rec, true, nil
}

func workerKeyLease(namespace string, pod WorkerPod, rec WorkerKeyRecord) *coordinationv1.Lease {
	written := metav1.NewMicroTime(rec.WrittenAt)
	key := rec.PublicKey
	return &coordinationv1.Lease{
		ObjectMeta: metav1.ObjectMeta{
			Name:            workerKeyRecordName(pod.UID),
			Namespace:       namespace,
			Labels:          map[string]string{workerKeyRecordLabel: workerKeyRecordLabelValue},
			ResourceVersion: rec.ResourceVersion,
			OwnerReferences: []metav1.OwnerReference{{
				APIVersion: podAPIVersion, Kind: podKind, Name: pod.Name, UID: types.UID(pod.UID),
			}},
		},
		Spec: coordinationv1.LeaseSpec{HolderIdentity: &key, RenewTime: &written},
	}
}

func (c *kubeWorkerKeyClient) CreateRecord(ctx context.Context, namespace string, pod WorkerPod, rec WorkerKeyRecord) error {
	rec.ResourceVersion = ""
	_, err := c.client.CoordinationV1().Leases(namespace).Create(ctx, workerKeyLease(namespace, pod, rec), metav1.CreateOptions{})
	if apierrors.IsAlreadyExists(err) {
		return ErrWorkerKeyRecordExists
	}
	return err
}

func (c *kubeWorkerKeyClient) UpdateRecord(ctx context.Context, namespace string, pod WorkerPod, rec WorkerKeyRecord) error {
	if rec.ResourceVersion == "" {
		return fmt.Errorf("an update of a key record needs the version it was read at")
	}
	_, err := c.client.CoordinationV1().Leases(namespace).Update(ctx, workerKeyLease(namespace, pod, rec), metav1.UpdateOptions{})
	if apierrors.IsConflict(err) || apierrors.IsNotFound(err) {
		return ErrWorkerKeyRecordChanged
	}
	return err
}
