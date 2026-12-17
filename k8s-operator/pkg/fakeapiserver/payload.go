// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package fakeapiserver

import (
	"crypto/sha256"
	"encoding/base64"
	"fmt"
	"strings"

	corev1 "k8s.io/api/core/v1"
)

// A scale-lane profile's pod_payload_bytes pads every Pod with that many bytes
// of values, half in annotations and half in environment variables of its
// first container: the two places a real Pod grows heavy (a last-applied
// configuration, a mesh's or an operator's annotations, a long environment),
// and two the API server stores and returns as sent. No container is added,
// so kwok's pod-ready stage writes the status it writes for the generator's
// Pod, and no managedFields of its own, which the API server rewrites on
// every request. kwok-seed pads the Pods it creates with AddPodPayload; a
// fake cluster pads the Pods it serves when Sizes.PodPayloadBytes is set,
// with the same bytes for one seed.
//
// What the padding costs on the wire, in JSON, for the 49,152 bytes of the
// smoke-heavy profile: the values themselves; 320 bytes of annotations (the
// map's key and braces, and eight entries of a 32-byte key with its quotes,
// colon and comma); and 1,376 bytes of environment (32 entries of a 20-byte
// name inside {"name":"","value":""} and a comma). That is 50,848 bytes a
// Pod over the generator's, and 500 of them add 24.2 MiB to a page.
// kwok-seed's TestAddPodPayloadSize holds a marshalled Pod to these figures.
const (
	// MaxPodPayloadBytes keeps a padded Pod far under etcd's 1.5 MiB request
	// limit, and the annotation half of the padding (128 KiB with its keys)
	// under the API server's 256 KiB limit on a Pod's annotations.
	MaxPodPayloadBytes = 256 << 10

	podPayloadAnnotations      = 8
	podPayloadEnvVars          = 32
	podPayloadAnnotationFormat = "kwok-seed.example.com/payload-%02d"
	podPayloadEnvFormat        = "KWOK_SEED_PAYLOAD_%02d"
	// podPayloadAnnotationDivisor gives the annotations one part in two.
	podPayloadAnnotationDivisor = 2
	// podPayloadSourceFormat names one value: the run's seed, the Pod's
	// index and the value's own name, so no two values of a cluster match
	// and a second run with the same seed writes the same bytes.
	podPayloadSourceFormat = "%d/%d/%s"

	// MaxSecretPayloadBytes keeps a padded Secret's annotations, values and
	// keys, under the API server's 256 KiB limit on them.
	MaxSecretPayloadBytes = 128 << 10

	secretPayloadAnnotations      = 8
	secretPayloadAnnotationFormat = "kwok-fake-upstream.example.com/payload-%02d"
)

// payloadText is n bytes of text for the value named by seed, pod and name:
// the base64 of a SHA-256 chain. It is text a compressor gains little on
// (six bits of hash output a byte, so gzip keeps about three quarters), where
// a repeated character would shrink to nothing on a path that compresses and
// leave the page heavy only where it does not.
func payloadText(seed int64, pod int, name string, n int) string {
	var text strings.Builder
	text.Grow(n + base64.RawStdEncoding.EncodedLen(sha256.Size))
	block := sha256.Sum256(fmt.Appendf(nil, podPayloadSourceFormat, seed, pod, name))
	for text.Len() < n {
		text.WriteString(base64.RawStdEncoding.EncodeToString(block[:]))
		block = sha256.Sum256(block[:])
	}
	return text.String()[:n]
}

// shares splits total into parts sizes that differ by at most one and sum to
// total, the larger ones first.
func shares(total, parts int) []int {
	sizes := make([]int, parts)
	for i := range sizes {
		sizes[i] = total / parts
		if i < total%parts {
			sizes[i]++
		}
	}
	return sizes
}

// AddPodPayload pads the i-th Pod with payloadBytes bytes of values: the first half
// over podPayloadAnnotations annotations, the rest over podPayloadEnvVars
// environment variables of its first container. A share of zero bytes adds
// no entry, and a payload of zero or less leaves the Pod as it is. seed is
// the run's, so the padding is as reproducible as the Pod. Nothing here
// holds payloadBytes to MaxPodPayloadBytes: the commands that read a
// profile do.
func AddPodPayload(pod *corev1.Pod, seed int64, i, payloadBytes int) {
	if payloadBytes <= 0 {
		return
	}
	annotationBytes := payloadBytes / podPayloadAnnotationDivisor
	for slot, size := range shares(annotationBytes, podPayloadAnnotations) {
		if size == 0 {
			continue
		}
		if pod.Annotations == nil {
			pod.Annotations = map[string]string{}
		}
		key := fmt.Sprintf(podPayloadAnnotationFormat, slot)
		pod.Annotations[key] = payloadText(seed, i, key, size)
	}
	if len(pod.Spec.Containers) == 0 {
		return
	}
	container := &pod.Spec.Containers[0]
	for slot, size := range shares(payloadBytes-annotationBytes, podPayloadEnvVars) {
		if size == 0 {
			continue
		}
		name := fmt.Sprintf(podPayloadEnvFormat, slot)
		container.Env = append(container.Env, corev1.EnvVar{Name: name, Value: payloadText(seed, i, name, size)})
	}
}

// secretPayload is the padding of the i-th Secret: payloadBytes bytes of
// values over secretPayloadAnnotations annotations, and nil for a payload of
// zero or less. It is all metadata, since metadata is what a reader that
// asks for PartialObjectMetadata is sent, as k8s-api-proxy asks for a Secret:
// a Secret's data never reaches such a reader, and its annotations do. The
// padding is on purpose the kind the proxy's redaction keeps: the proxy
// buffers it, decodes it and encodes it again, so it holds three copies and
// answers with the padding in place. The heavy annotation of a real cluster,
// a last-applied configuration, is buffered and decoded the same way and
// then deleted, so a real cluster's answer is lighter than the fake's. The
// fake alone serves Secrets; kwok-seed creates none.
func secretPayload(seed int64, i, payloadBytes int) map[string]string {
	if payloadBytes <= 0 {
		return nil
	}
	annotations := map[string]string{}
	for slot, size := range shares(payloadBytes, secretPayloadAnnotations) {
		if size == 0 {
			continue
		}
		key := fmt.Sprintf(secretPayloadAnnotationFormat, slot)
		annotations[key] = payloadText(seed, i, key, size)
	}
	return annotations
}
