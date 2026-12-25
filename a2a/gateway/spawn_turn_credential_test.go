package gateway

import (
	"context"
	"log/slog"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	k8sfake "k8s.io/client-go/kubernetes/fake"
)

// A session pod with the cluster view, spawned for a turn or warm, mounts a
// memory-backed emptyDir for the per-turn credential and names the file in
// CREDENTIAL_PROXY_SESSION_TOKEN_FILE, where the worker writes a turn's
// sessionTurnCredential token (#5624). The mount is writable (the worker
// writes it) and the volume tmpfs, so the token never reaches the node's
// disk. A pod without the view has no broker, and gets neither.
func TestSessionPodsMountATmpfsForTheTurnCredential(t *testing.T) {
	for _, tc := range []struct {
		name string
		warm bool
		view bool
	}{{"no view", false, false}, {"cluster view", false, true}, {"warm with the view", true, true}, {"warm without the view", true, false}} {
		t.Run(tc.name, func(t *testing.T) {
			cs := k8sfake.NewSimpleClientset()
			cfg := &Config{Namespace: "test-ns", WorkerImage: "img", SessionServiceAccount: "agent-a2a-session",
				TaskDeadline: 15 * time.Minute, NATSURL: "nats://bus:4222", SessionReuse: tc.warm,
				SessionClusterView: tc.view, CredentialProxyURL: "http://broker:8765"}
			s := &podSpawner{cfg: cfg, client: cs, log: slog.Default()}
			const name = "chat-otter-9k8j"
			if tc.warm {
				if err := s.SpawnWarm(context.Background(), name); err != nil {
					t.Fatal(err)
				}
			} else {
				rec := &SessionRecord{Key: "discord:g1/t", ContextID: "ctx-9", BusSession: name, Addressee: name}
				if _, err := s.Spawn(context.Background(), rec, "task-9", "", 1, tc.view); err != nil {
					t.Fatal(err)
				}
			}
			pod, err := cs.CoreV1().Pods("test-ns").Get(context.Background(), name, metav1.GetOptions{})
			if err != nil {
				t.Fatal(err)
			}
			c := pod.Spec.Containers[0]
			var env []string
			for _, e := range c.Env {
				if e.Name == "CREDENTIAL_PROXY_SESSION_TOKEN_FILE" {
					env = append(env, e.Value)
					if e.ValueFrom != nil {
						t.Errorf("the variable reads from %+v, want a literal path", e.ValueFrom)
					}
				}
			}
			if !tc.view {
				for _, v := range pod.Spec.Volumes {
					if v.Name == turnCredentialVolume {
						t.Errorf("the turn credential volume is rendered with the view off: %+v", v)
					}
				}
				if len(env) != 0 {
					t.Errorf("CREDENTIAL_PROXY_SESSION_TOKEN_FILE = %q with the view off, want none", env)
				}
				return
			}
			const want = "/var/run/kube-agents/task-token/token"
			if len(env) != 1 || env[0] != want {
				t.Errorf("CREDENTIAL_PROXY_SESSION_TOKEN_FILE = %q, want exactly %q", env, want)
			}
			var mounts []corev1.VolumeMount
			for _, m := range c.VolumeMounts {
				if m.Name == turnCredentialVolume {
					mounts = append(mounts, m)
				}
			}
			if len(mounts) != 1 || mounts[0].MountPath != "/var/run/kube-agents/task-token" || mounts[0].ReadOnly {
				t.Errorf("turn credential mounts = %+v, want one writable mount at the file's directory", mounts)
			}
			var vols []corev1.Volume
			for _, v := range pod.Spec.Volumes {
				if v.Name == turnCredentialVolume {
					vols = append(vols, v)
				}
			}
			if len(vols) != 1 || vols[0].EmptyDir == nil || vols[0].EmptyDir.Medium != corev1.StorageMediumMemory ||
				vols[0].EmptyDir.SizeLimit == nil || vols[0].EmptyDir.SizeLimit.Cmp(resource.MustParse("1Mi")) != 0 {
				t.Errorf("turn credential volumes = %+v, want one emptyDir, medium Memory, sizeLimit 1Mi", vols)
			}
		})
	}
}
