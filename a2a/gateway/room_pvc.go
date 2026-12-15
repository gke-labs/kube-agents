package gateway

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"strings"

	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/utils/ptr"
)

const (
	roomMountPath    = "/room"
	roomVolumeName   = "room"
	envRoomDir       = "A2A_ROOM_DIR"
	roomPVCPrefix    = "room-"
	roomPVCHashBytes = 6
	roomPVCLabelKey  = "kubeagents.x-k8s.io/room-pvc"
	gchatThreadInfix = "/threads/"
	teamsMsgInfix    = ";messageid="
)

// roomKeyForConversation maps a thread-level conversation key (e.g.
// "slack:C01OPS001/1700000000.000100") to its room key ("slack:C01OPS001") so
// every thread in the same room shares one PersistentVolumeClaim.
func roomKeyForConversation(conv string) string {
	switch {
	case strings.HasPrefix(conv, slackDMPrefix):
		rest := strings.TrimPrefix(conv, slackDMPrefix)
		if ch, _, ok := strings.Cut(rest, "/"); ok {
			return slackDMPrefix + ch
		}
		return conv
	case strings.HasPrefix(conv, "slack:"):
		rest := strings.TrimPrefix(conv, "slack:")
		if ch, _, ok := strings.Cut(rest, "/"); ok {
			return "slack:" + ch
		}
		return conv
	case strings.HasPrefix(conv, "gchat:"):
		if space, _, ok := strings.Cut(conv, gchatThreadInfix); ok {
			return space
		}
		return conv
	case strings.HasPrefix(conv, "teams:"):
		if base, _, ok := strings.Cut(conv, teamsMsgInfix); ok {
			return base
		}
		return conv
	default:
		return conv
	}
}

// roomPVCName returns a deterministic RFC 1123 PVC name for roomKey.
func roomPVCName(roomKey string) string {
	sum := sha256.Sum256([]byte(roomKey))
	return roomPVCPrefix + hex.EncodeToString(sum[:roomPVCHashBytes])
}

// ensureRoomPVC creates the per-room ReadWriteOnce PVC if it does not already
// exist, returning its claim name.
func (s *podSpawner) ensureRoomPVC(ctx context.Context, roomKey string) (string, error) {
	qty, err := resource.ParseQuantity(s.cfg.RoomPVCSize)
	if err != nil || qty.Sign() <= 0 {
		return "", fmt.Errorf("invalid %s %q: %w", envRoomPVCSize, s.cfg.RoomPVCSize, err)
	}
	name := roomPVCName(roomKey)
	var owners []metav1.OwnerReference
	if s.owner != nil {
		owners = []metav1.OwnerReference{*s.owner}
	}
	pvc := &corev1.PersistentVolumeClaim{
		ObjectMeta: metav1.ObjectMeta{
			Name:            name,
			Namespace:       s.cfg.Namespace,
			OwnerReferences: owners,
			Labels: map[string]string{
				labelPartOf:     partOfValue,
				roomPVCLabelKey: "true",
			},
		},
		Spec: corev1.PersistentVolumeClaimSpec{
			AccessModes: []corev1.PersistentVolumeAccessMode{corev1.ReadWriteOnce},
			Resources: corev1.VolumeResourceRequirements{
				Requests: corev1.ResourceList{
					corev1.ResourceStorage: qty,
				},
			},
		},
	}
	_, err = s.client.CoreV1().PersistentVolumeClaims(s.cfg.Namespace).Create(ctx, pvc, metav1.CreateOptions{})
	if err != nil && !apierrors.IsAlreadyExists(err) {
		return "", fmt.Errorf("create room PVC %s for %q: %w", name, roomKey, err)
	}
	return name, nil
}

func (s *podSpawner) attachRoomPVC(pod *corev1.Pod, rec *SessionRecord, warm bool) {
	if s.cfg.RoomPVCSize == "" || warm || rec == nil || rec.Key == "" {
		return
	}
	claimName := roomPVCName(roomKeyForConversation(rec.Key))
	if pod.Spec.SecurityContext == nil {
		pod.Spec.SecurityContext = &corev1.PodSecurityContext{}
	}
	pod.Spec.SecurityContext.FSGroup = ptr.To(int64(workerRunAsUser))
	c := &pod.Spec.Containers[0]
	c.Env = append(c.Env, corev1.EnvVar{Name: envRoomDir, Value: roomMountPath})
	c.VolumeMounts = append(c.VolumeMounts, corev1.VolumeMount{
		Name:      roomVolumeName,
		MountPath: roomMountPath,
	})
	pod.Spec.Volumes = append(pod.Spec.Volumes, corev1.Volume{
		Name: roomVolumeName,
		VolumeSource: corev1.VolumeSource{
			PersistentVolumeClaim: &corev1.PersistentVolumeClaimVolumeSource{
				ClaimName: claimName,
			},
		},
	})
}
