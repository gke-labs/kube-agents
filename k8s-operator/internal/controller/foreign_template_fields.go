/*
Copyright 2026.

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/

package controller

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"slices"
	"sort"
	"strconv"
	"strings"
	"sync"
	"unicode/utf8"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"
	logf "sigs.k8s.io/controller-runtime/pkg/log"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// Foreign pod-template fields (#9391), reported.
//
// Every Deployment this controller renders goes out as a server-side apply
// with ForceOwnership (applyManaged). That takes back each field the render
// sets, but it never removes a field the render does not set: an env var, a
// volume and its mount, or a whole sidecar that another field manager added to
// the pod template survives every reconcile. On the Deployments that hold or
// broker credentials that is a way around the CR. After each apply the live
// object's managedFields are read, and every in-scope field owned only by
// another manager is reported: one Warning Event per Deployment when its
// findings gain a field, and the ForeignPodTemplateFields condition on the
// PlatformAgent. Nothing is
// patched or removed, and Ready and the phase are untouched; a person removes
// the field. A field the operator's apply also owns is the operator's.
const (
	// foreignTemplateFieldsConditionType is the PlatformAgent condition that
	// names the foreign fields a pass found. True while any is present;
	// removed by a full pass that found none, and left as it stands by a park
	// that found none, on the ProfileNamespaceReady terms.
	foreignTemplateFieldsConditionType = "ForeignPodTemplateFields"

	// reasonForeignFieldFound is the condition's reason and the reason of the
	// Event a Deployment writes when its findings gain a field.
	reasonForeignFieldFound = "ForeignFieldFound"

	// foreignFieldMessageMax bounds the condition's and the Event's message,
	// as profileNamespaceMessageMax does, and foreignFieldEntryMax each field
	// named in them.
	foreignFieldMessageMax = 1024
	foreignFieldEntryMax   = 200
	foreignManagerNameMax  = 64
	truncationMark         = "..."

	// The fieldsV1 element prefixes this file reads: a struct field, a list
	// entry by its key fields, a set member by value, a list entry by index,
	// and the node's own marker.
	fieldsV1FieldPrefix = "f:"
	fieldsV1KeyPrefix   = "k:"
	fieldsV1ValuePrefix = "v:"
	fieldsV1IndexPrefix = "i:"
	fieldsV1SelfMarker  = "."

	// foreignFieldsDocsSection is where an Event sends its reader.
	foreignFieldsDocsSection = "operator docs: Fields another writer adds to a Deployment"
)

// What is in scope. Everything under the pod spec: any node another manager
// owns and the operator's apply does not is foreign, whatever the field, at
// any depth, in any container or list entry. spec.paused, the one
// Deployment-level field that changes what runs: a paused Deployment keeps
// its old pods. On the credential-holding Deployments, also the pod
// template's labels and annotations, key by key: a foreign label can match a
// permissive NetworkPolicy, and an annotation can change what runs (sidecar
// injection, an AppArmor profile). Replicas, the strategy and status are out.
// kube-controller-manager owns status (a subresource entry, skipped) and the
// Deployment's own revision annotation, never the template, and a field the
// API server defaulted has no manager at all, so neither reads as foreign.
var (
	fieldsV1PodSpecPath          = []string{"f:spec", "f:template", "f:spec"}
	fieldsV1TemplateMetadataPath = []string{"f:spec", "f:template", "f:metadata"}
	fieldsV1TemplateMetadataMaps = []string{"f:labels", fieldsV1TemplateAnnotationsField}
	fieldsV1PausedPath           = []string{"f:spec", "f:paused"}
	// fieldsV1TemplateAnnotationsField ranks apart from the labels.
	fieldsV1TemplateAnnotationsField = "f:annotations"
	fieldsV1TemplateLabelsPath       = []string{"f:spec", "f:template", "f:metadata", "f:labels"}
)

// foreignFieldExclusions are the paths (fieldsV1 elements from the object
// root, joined by "/") never treated as foreign, each with the need that puts
// it here. An entry excludes the node and everything below it. (Labels the
// Deployment's selector matches are guarded separately: selectorLabelKeys.)
var foreignFieldExclusions = map[string]string{
	// `kubectl rollout restart` writes this annotation under the
	// kubectl-rollout manager; a documented restart is not a finding.
	"f:spec/f:template/f:metadata/f:annotations/f:" + kubectlRestartedAtAnnotation: "rollout restart",
}

// fieldsTree is a parsed fieldsV1 set: each key is a path element and its
// value the set below it. A leaf maps to an empty tree.
type fieldsTree map[string]fieldsTree

// parseFieldsV1 parses a managedFields entry's fieldsV1 bytes.
func parseFieldsV1(raw []byte) (fieldsTree, error) {
	var m map[string]any
	if err := json.Unmarshal(raw, &m); err != nil {
		return nil, err
	}
	return toFieldsTree(m), nil
}

func toFieldsTree(m map[string]any) fieldsTree {
	t := fieldsTree{}
	for k, v := range m {
		child, _ := v.(map[string]any)
		t[k] = toFieldsTree(child)
	}
	return t
}

// merge adds src's paths to t.
func (t fieldsTree) merge(src fieldsTree) {
	for k, v := range src {
		if t[k] == nil {
			t[k] = fieldsTree{}
		}
		t[k].merge(v)
	}
}

// at is the subtree at path, or nil when the path is absent.
func (t fieldsTree) at(path ...string) fieldsTree {
	cur := t
	for _, p := range path {
		next, ok := cur[p]
		if !ok {
			return nil
		}
		cur = next
	}
	return cur
}

// isOperatorFieldEntry reports whether a managedFields entry is the
// operator's own render: the Apply applyManaged sends under fieldOwner. Only
// the Apply counts. A manager name is whatever the writer says it is, so an
// Update that calls itself platformagent-controller is read as foreign; the
// operator never writes a Deployment's pod template any other way. An Apply
// under the same name replaces the operator's applied set, and the operator's
// next apply removes whatever it added.
func isOperatorFieldEntry(e metav1.ManagedFieldsEntry) bool {
	return e.Manager == fieldOwner && e.Operation == metav1.ManagedFieldsOperationApply && e.Subresource == ""
}

// foreignField is one in-scope node that only other managers own.
type foreignField struct {
	// path is the fieldsV1 elements from the object root.
	path []string
	// managers are the other managers that own it, sorted.
	managers []string
}

// display is path in a form an Event can carry:
// spec.template.spec.containers[name=sidecar].env[name=TOKEN].
func (f foreignField) display() string {
	return displayFieldsV1Path(f.path)
}

func displayFieldsV1Path(path []string) string {
	var b strings.Builder
	for _, p := range path {
		switch {
		case strings.HasPrefix(p, fieldsV1FieldPrefix):
			if b.Len() > 0 {
				b.WriteByte('.')
			}
			b.WriteString(strings.TrimPrefix(p, fieldsV1FieldPrefix))
		case strings.HasPrefix(p, fieldsV1KeyPrefix):
			keys, err := parseFieldsV1Key(p)
			if err != nil {
				b.WriteString("[" + p + "]")
				continue
			}
			names := make([]string, 0, len(keys))
			for k := range keys {
				names = append(names, k)
			}
			sort.Strings(names)
			parts := make([]string, 0, len(names))
			for _, k := range names {
				parts = append(parts, k+"="+displayKeyValue(keys[k]))
			}
			b.WriteString("[" + strings.Join(parts, ",") + "]")
		default:
			b.WriteString("[" + p + "]")
		}
	}
	return b.String()
}

// displayKeyValue prints a list key's value for display: a string quoted, so
// a name holding "; ..." cannot pass for another entry in a joined list.
func displayKeyValue(v any) string {
	if s, ok := v.(string); ok {
		return strconv.Quote(s)
	}
	// Anything else as JSON, whose strings are quoted and escaped too: a key
	// that is a list (a command) must not forge an entry either.
	j, err := json.Marshal(v)
	if err != nil {
		return strconv.Quote(fmt.Sprint(v))
	}
	return string(j)
}

// boundedDisplay is display cut to foreignFieldEntryMax bytes on a rune
// boundary: a list key can be as long as its writer likes, and one long
// entry must not fill the Event or the condition.
func (f foreignField) boundedDisplay() string {
	return truncateOnRune(f.display(), foreignFieldEntryMax)
}

// truncateOnRune cuts s to at most max bytes on a rune boundary, marking a
// cut with an ellipsis.
func truncateOnRune(s string, max int) string {
	if len(s) <= max {
		return s
	}
	if max < len(truncationMark) {
		return ""
	}
	cut := max - len(truncationMark)
	for cut > 0 && !utf8.RuneStart(s[cut]) {
		cut--
	}
	return s[:cut] + truncationMark
}

// parseFieldsV1Key decodes a k:{...} element into its key fields.
func parseFieldsV1Key(element string) (map[string]any, error) {
	var keys map[string]any
	if err := json.Unmarshal([]byte(strings.TrimPrefix(element, fieldsV1KeyPrefix)), &keys); err != nil {
		return nil, err
	}
	if len(keys) == 0 {
		return nil, fmt.Errorf("list key %q names no field", element)
	}
	return keys, nil
}

// foreignFieldScope is what a Deployment puts in scope beyond the pod spec
// and spec.paused.
type foreignFieldScope struct {
	// templateMetadata: the pod template's labels and annotations (on the
	// credential-holding Deployments only).
	templateMetadata bool
	// selectorLabels are label keys the Deployment's selector uses: never
	// reported, whoever owns them.
	selectorLabels map[string]bool
}

// selectorLabelKeys is every label key dep's selector names, by matchLabels
// or matchExpressions.
func selectorLabelKeys(dep *appsv1.Deployment) map[string]bool {
	keys := map[string]bool{}
	if dep.Spec.Selector == nil {
		return keys
	}
	for k := range dep.Spec.Selector.MatchLabels {
		keys[k] = true
	}
	for _, e := range dep.Spec.Selector.MatchExpressions {
		keys[e.Key] = true
	}
	return keys
}

// findForeignTemplateFields reads managedFields and returns every in-scope
// node owned by another manager and not by the operator's apply, sorted by
// path. It sees only what an entry names: a field no entry names (an
// admission mutation of the operator's own apply, or an entry its writer
// removed before any pass saw it) is not found.
func findForeignTemplateFields(managed []metav1.ManagedFieldsEntry, scope foreignFieldScope) ([]foreignField, error) {
	ours := fieldsTree{}
	type managerSet struct {
		manager string
		tree    fieldsTree
	}
	var foreign []managerSet
	for _, e := range managed {
		// An entry for a subresource is read like any other: the status
		// entries the API server writes never name the template, and any
		// writer can mark its own entry as one.
		if e.FieldsV1 == nil {
			continue
		}
		tree, err := parseFieldsV1(e.FieldsV1.GetRawBytes())
		if err != nil {
			return nil, fmt.Errorf("parsing the fields of manager %q: %w", e.Manager, err)
		}
		if isOperatorFieldEntry(e) {
			ours.merge(tree)
			continue
		}
		foreign = append(foreign, managerSet{manager: e.Manager, tree: tree})
	}

	byPath := map[string]*foreignField{}
	for _, fm := range foreign {
		emit := func(full []string) {
			if isSelectorLabelPath(full, scope.selectorLabels) {
				return
			}
			key := strings.Join(full, "\x00")
			f := byPath[key]
			if f == nil {
				f = &foreignField{path: slices.Clone(full)}
				byPath[key] = f
			}
			if !slices.Contains(f.managers, fm.manager) {
				f.managers = append(f.managers, fm.manager)
			}
		}
		if pod := fm.tree.at(fieldsV1PodSpecPath...); pod != nil {
			walkForeignSubtree(pod, ours.at(fieldsV1PodSpecPath...), fieldsV1PodSpecPath, emit)
		}
		if _, ok := fm.tree.at(fieldsV1PausedPath[:1]...)[fieldsV1PausedPath[1]]; ok && ours.at(fieldsV1PausedPath...) == nil {
			emit(fieldsV1PausedPath)
		}
		if scope.templateMetadata {
			for _, m := range fieldsV1TemplateMetadataMaps {
				path := append(slices.Clone(fieldsV1TemplateMetadataPath), m)
				for key := range fm.tree.at(path...) {
					full := append(slices.Clone(path), key)
					if key == fieldsV1SelfMarker || isExcludedPath(full) || ours.at(full...) != nil {
						continue
					}
					emit(full)
				}
			}
		}
	}

	out := make([]foreignField, 0, len(byPath))
	for _, f := range byPath {
		sort.Strings(f.managers)
		out = append(out, *f)
	}
	sort.Slice(out, func(i, j int) bool {
		return strings.Join(out[i].path, "\x00") < strings.Join(out[j].path, "\x00")
	})
	return out, nil
}

// operatorOwnedTree is the union of the operator's Apply entries.
func operatorOwnedTree(managed []metav1.ManagedFieldsEntry) fieldsTree {
	ours := fieldsTree{}
	for _, e := range managed {
		if e.FieldsV1 == nil || !isOperatorFieldEntry(e) {
			continue
		}
		if tree, err := parseFieldsV1(e.FieldsV1.GetRawBytes()); err == nil {
			ours.merge(tree)
		}
	}
	return ours
}

// isSelectorLabelPath reports whether full is a template label the selector
// uses (selectorLabels), which is never reported.
func isSelectorLabelPath(full []string, selectorLabels map[string]bool) bool {
	n := len(fieldsV1TemplateLabelsPath)
	if len(full) != n+1 || !slices.Equal(full[:n], fieldsV1TemplateLabelsPath) {
		return false
	}
	return selectorLabels[strings.TrimPrefix(full[n], fieldsV1FieldPrefix)]
}

func isExcludedPath(full []string) bool {
	_, excluded := foreignFieldExclusions[strings.Join(full, "/")]
	return excluded
}

// walkForeignSubtree emits, below prefix (a path from the object root), each
// node of foreign that ours lacks, descending into the nodes both hold. A
// foreign node that is a keyed list (every child a k: entry) is emitted
// entry by entry, so an Event names each one; any other foreign node, a
// scalar, a struct, an atomic list or a set, is emitted whole.
func walkForeignSubtree(foreign, ours fieldsTree, prefix []string, emit func([]string)) {
	for k, child := range foreign {
		if k == fieldsV1SelfMarker {
			continue
		}
		path := append(slices.Clone(prefix), k)
		if isExcludedPath(path) {
			continue
		}
		oursChild, ok := ours[k]
		if ok {
			walkForeignSubtree(child, oursChild, path, emit)
			continue
		}
		if isKeyedListNode(child) {
			for entry := range child {
				if entry != fieldsV1SelfMarker {
					emit(append(slices.Clone(path), entry))
				}
			}
			continue
		}
		emit(path)
	}
}

// isKeyedListNode reports whether every child of t is a k: list entry.
// isKeyedListNode reports whether t is a keyed list: at least one k: entry
// and nothing else but the node's own "." marker, which an Update-operation
// manager (kubectl edit, set env, a client Update) writes on a list it
// created.
func isKeyedListNode(t fieldsTree) bool {
	keyed := false
	for k := range t {
		switch {
		case k == fieldsV1SelfMarker:
		case strings.HasPrefix(k, fieldsV1KeyPrefix):
			keyed = true
		default:
			return false
		}
	}
	return keyed
}

// liveForeignValue is a finding's value in the live object (as unstructured
// content), or false when the object no longer carries it or it is empty (a
// struct the API server defaulted and nobody set): nothing to report.
func liveForeignValue(live map[string]any, path []string) (any, bool) {
	var cur any = live
	for _, p := range path {
		switch {
		case strings.HasPrefix(p, fieldsV1FieldPrefix):
			m, ok := cur.(map[string]any)
			if !ok {
				return nil, false
			}
			next, ok := m[strings.TrimPrefix(p, fieldsV1FieldPrefix)]
			if !ok {
				return nil, false
			}
			cur = next
		case strings.HasPrefix(p, fieldsV1KeyPrefix):
			list, ok := cur.([]any)
			keys, err := parseFieldsV1Key(p)
			if !ok || err != nil {
				return nil, false
			}
			idx := indexOfKeyedEntry(list, keys)
			if idx < 0 {
				return nil, false
			}
			cur = list[idx]
		case strings.HasPrefix(p, fieldsV1ValuePrefix), strings.HasPrefix(p, fieldsV1IndexPrefix):
			list, ok := cur.([]any)
			if !ok {
				return nil, false
			}
			idx := -1
			if strings.HasPrefix(p, fieldsV1IndexPrefix) {
				n, err := strconv.Atoi(strings.TrimPrefix(p, fieldsV1IndexPrefix))
				if err == nil && n >= 0 && n < len(list) {
					idx = n
				}
			} else {
				var want any
				if err := json.Unmarshal([]byte(strings.TrimPrefix(p, fieldsV1ValuePrefix)), &want); err == nil {
					for i, item := range list {
						if jsonEqual(item, want) {
							idx = i
							break
						}
					}
				}
			}
			if idx < 0 {
				return nil, false
			}
			cur = list[idx]
		default:
			return nil, false
		}
	}
	if isEmptyJSONValue(cur) {
		return nil, false
	}
	return cur, true
}

// indexOfKeyedEntry is the index of the first list entry whose fields match
// every key, or -1. Values are compared as JSON so a key decoded as float64
// matches the same number held as int64.
func indexOfKeyedEntry(list []any, keys map[string]any) int {
	for i, item := range list {
		entry, ok := item.(map[string]any)
		if !ok {
			continue
		}
		match := true
		for k, want := range keys {
			if !jsonEqual(entry[k], want) {
				match = false
				break
			}
		}
		if match {
			return i
		}
	}
	return -1
}

func jsonEqual(a, b any) bool {
	ja, errA := json.Marshal(a)
	jb, errB := json.Marshal(b)
	return errA == nil && errB == nil && bytes.Equal(ja, jb)
}

func isEmptyJSONValue(v any) bool {
	switch t := v.(type) {
	case nil:
		return true
	case map[string]any:
		return len(t) == 0
	case []any:
		return len(t) == 0
	}
	return false
}

// The scalar fields the API server defaults on a Deployment's pod template,
// with the value it gives each (k8s.io/kubernetes pkg/apis/core/v1
// defaults.go; client-go's scheme registers no defaulting functions, so the
// table is spelled out here). Another manager can own one of these at its
// default value, on an object an Update created or after setting it back by
// hand; reporting that would ask a person to remove a value the server would
// only put back, and a manager that applies an exported copy of the
// Deployment owns all of them. The table covers the common ones: a default it
// misses costs one extra report, never a change to the workload, since
// nothing here removes anything.
var (
	podSpecServerDefaults = map[string]any{
		"f:dnsPolicy":                     string(corev1.DNSClusterFirst),
		"f:restartPolicy":                 string(corev1.RestartPolicyAlways),
		"f:schedulerName":                 corev1.DefaultSchedulerName,
		"f:terminationGracePeriodSeconds": int64(corev1.DefaultTerminationGracePeriodSeconds),
	}
	containerServerDefaults = map[string]any{
		"f:terminationMessagePath":   corev1.TerminationMessagePathDefault,
		"f:terminationMessagePolicy": string(corev1.TerminationMessageReadFile),
	}
	containerProbeFields = []string{"f:livenessProbe", "f:readinessProbe", "f:startupProbe"}
	probeServerDefaults  = map[string]any{
		"f:timeoutSeconds":   int64(1),
		"f:periodSeconds":    int64(10),
		"f:successThreshold": int64(1),
		"f:failureThreshold": int64(3),
	}
	// fieldsV1ContainerListNames are the pod-spec lists whose entries are
	// containers.
	fieldsV1ContainerListNames = []string{"f:containers", "f:initContainers"}
)

const (
	// containerImagePullPolicyField is defaulted from the image reference
	// (imagePullPolicyDefault), not from the table.
	containerImagePullPolicyField = "f:imagePullPolicy"
	imageLatestTag                = "latest"

	// A port entry's protocol (TCP), a probe's httpGet scheme (HTTP), a
	// projected-kind volume's defaultMode (0644) and the deprecated
	// serviceAccount, which the server mirrors from serviceAccountName.
	containerPortsField        = "f:ports"
	containerPortProtocolField = "f:protocol"
	probeHTTPGetField          = "f:httpGet"
	httpGetSchemeField         = "f:scheme"
	podVolumesField            = "f:volumes"
	volumeDefaultModeField     = "f:defaultMode"
	podServiceAccountField     = "f:serviceAccount"
	podServiceAccountNameField = "f:serviceAccountName"
)

// volumeSourcesWithDefaultMode are the volume sources the server gives a
// defaultMode of 0644.
var volumeSourcesWithDefaultMode = []string{"f:configMap", "f:secret", "f:projected", "f:downwardAPI"}

// isServerDefault reports whether the finding at path is a scalar leaf the
// API server defaults and value is that default. Only a leaf reached by
// struct fields qualifies: a pod-spec field, or a field of a container (or of
// one of its probes) inside a container entry the path names by key. Nothing
// addressed as a list entry at its end ever qualifies.
func isServerDefault(live map[string]any, path []string, value any) bool {
	if len(path) <= len(fieldsV1PodSpecPath) || !slices.Equal(path[:len(fieldsV1PodSpecPath)], fieldsV1PodSpecPath) {
		return false
	}
	want, ok := serverDefaultFor(live, path[len(fieldsV1PodSpecPath):])
	return ok && jsonEqual(value, want)
}

func serverDefaultFor(live map[string]any, rel []string) (any, bool) {
	if len(rel) == 1 && rel[0] == podServiceAccountField {
		// The deprecated serviceAccount mirrors serviceAccountName.
		name, ok := liveForeignValue(live, append(slices.Clone(fieldsV1PodSpecPath), podServiceAccountNameField))
		return name, ok
	}
	if len(rel) == 1 {
		v, ok := podSpecServerDefaults[rel[0]]
		return v, ok
	}
	if len(rel) == 4 && rel[0] == podVolumesField && strings.HasPrefix(rel[1], fieldsV1KeyPrefix) &&
		slices.Contains(volumeSourcesWithDefaultMode, rel[2]) && rel[3] == volumeDefaultModeField {
		return int64(corev1.ConfigMapVolumeSourceDefaultMode), true
	}
	if len(rel) < 3 || !slices.Contains(fieldsV1ContainerListNames, rel[0]) || !strings.HasPrefix(rel[1], fieldsV1KeyPrefix) {
		return nil, false
	}
	rest := rel[2:]
	if len(rest) == 3 && rest[0] == containerPortsField && strings.HasPrefix(rest[1], fieldsV1KeyPrefix) && rest[2] == containerPortProtocolField {
		return string(corev1.ProtocolTCP), true
	}
	for _, p := range rest {
		if !strings.HasPrefix(p, fieldsV1FieldPrefix) {
			return nil, false
		}
	}
	switch {
	case len(rest) == 3 && slices.Contains(containerProbeFields, rest[0]) && rest[1] == probeHTTPGetField && rest[2] == httpGetSchemeField:
		return string(corev1.URISchemeHTTP), true
	case len(rest) == 1 && rest[0] == containerImagePullPolicyField:
		container, ok := liveForeignValue(live, append(slices.Clone(fieldsV1PodSpecPath), rel[:2]...))
		if !ok {
			return nil, false
		}
		c, _ := container.(map[string]any)
		image, ok := c["image"].(string)
		if !ok {
			return nil, false
		}
		return string(imagePullPolicyDefault(image)), true
	case len(rest) == 1:
		v, ok := containerServerDefaults[rest[0]]
		return v, ok
	case len(rest) == 2 && slices.Contains(containerProbeFields, rest[0]):
		v, ok := probeServerDefaults[rest[1]]
		return v, ok
	}
	return nil, false
}

// imagePullPolicyDefault is the API server's default for an image: Always for
// the latest tag or no tag, IfNotPresent for any other tag or a digest.
func imagePullPolicyDefault(image string) corev1.PullPolicy {
	if strings.Contains(image, "@") {
		return corev1.PullIfNotPresent
	}
	name := image[strings.LastIndex(image, "/")+1:]
	i := strings.LastIndex(name, ":")
	if i < 0 || name[i+1:] == imageLatestTag {
		return corev1.PullAlways
	}
	return corev1.PullIfNotPresent
}

// foreignFieldRank orders findings hostile-first, so a reader, and the
// bounded Event and condition messages, see a sidecar or a hostPath before a
// pile of env vars or labels: whole containers and initContainers; what
// runs in a container (image, command, args, lifecycle hooks, a probe's
// exec, ports, restartPolicy); template annotations (one can make a webhook inject a container or set an
// AppArmor profile); volumes; host settings (host namespaces, hostAliases,
// DNS); security context and service account; env; mounts; scheduling;
// spec.paused; everything else; then template labels.
func foreignFieldRank(path []string) int {
	if slices.Equal(path, fieldsV1PausedPath) {
		return foreignRankPaused
	}
	n := len(fieldsV1PodSpecPath)
	if len(path) <= n || !slices.Equal(path[:n], fieldsV1PodSpecPath) {
		if len(path) > len(fieldsV1TemplateMetadataPath) && slices.Equal(path[:len(fieldsV1TemplateMetadataPath)], fieldsV1TemplateMetadataPath) {
			if path[len(fieldsV1TemplateMetadataPath)] == fieldsV1TemplateAnnotationsField {
				return foreignRankAnnotation
			}
			return foreignRankMetadata
		}
		return foreignRankOther
	}
	rel := path[n:]
	if slices.Contains(foreignContainerListFields, rel[0]) {
		if len(rel) <= 2 {
			return foreignRankContainer
		}
		if slices.Contains(containerProbeFields, rel[2]) && (len(rel) == 3 || rel[3] == probeExecField) {
			return foreignRankContainerField
		}
		if rank, ok := foreignContainerFieldRanks[rel[2]]; ok {
			return rank
		}
		return foreignRankOther
	}
	if rank, ok := foreignPodFieldRanks[rel[0]]; ok {
		return rank
	}
	return foreignRankOther
}

const (
	foreignRankContainer = iota
	foreignRankContainerField
	foreignRankAnnotation
	foreignRankVolume
	foreignRankHost
	foreignRankPrivilege
	foreignRankEnv
	foreignRankMount
	foreignRankScheduling
	foreignRankPaused
	foreignRankOther
	foreignRankMetadata
)

var (
	foreignContainerListFields = []string{"f:containers", "f:initContainers", "f:ephemeralContainers"}
	// probeExecField is a probe's command, which runs in the container.
	probeExecField             = "f:exec"
	foreignContainerFieldRanks = map[string]int{
		"f:image": foreignRankContainerField, "f:command": foreignRankContainerField, "f:args": foreignRankContainerField,
		"f:lifecycle": foreignRankContainerField, "f:ports": foreignRankContainerField, "f:restartPolicy": foreignRankContainerField,
		"f:securityContext": foreignRankPrivilege,
		"f:env":             foreignRankEnv, "f:envFrom": foreignRankEnv,
		"f:volumeMounts": foreignRankMount, "f:volumeDevices": foreignRankMount,
	}
	foreignPodFieldRanks = map[string]int{
		"f:volumes":     foreignRankVolume,
		"f:hostNetwork": foreignRankHost, "f:hostPID": foreignRankHost, "f:hostIPC": foreignRankHost,
		"f:shareProcessNamespace": foreignRankHost, "f:hostUsers": foreignRankHost,
		"f:hostAliases": foreignRankHost, "f:dnsConfig": foreignRankHost, "f:dnsPolicy": foreignRankHost,
		"f:securityContext": foreignRankPrivilege, "f:serviceAccountName": foreignRankPrivilege,
		"f:serviceAccount": foreignRankPrivilege, "f:automountServiceAccountToken": foreignRankPrivilege,
		"f:nodeName": foreignRankScheduling, "f:nodeSelector": foreignRankScheduling, "f:affinity": foreignRankScheduling,
		"f:tolerations": foreignRankScheduling, "f:runtimeClassName": foreignRankScheduling,
	}
)

// sortForeignFields orders findings by rank, then path, and then brings the
// first of each rank class to the front, in rank order: fourteen ports on a
// container must not push a hostPath volume or hostPID out of a bounded
// message.
func sortForeignFields(fields []foreignField) {
	sort.SliceStable(fields, func(i, j int) bool {
		ri, rj := foreignFieldRank(fields[i].path), foreignFieldRank(fields[j].path)
		if ri != rj {
			return ri < rj
		}
		return fields[i].display() < fields[j].display()
	})
	firstOfEachRank(fields, func(i int) int { return foreignFieldRank(fields[i].path) })
}

// firstOfEachRank reorders a slice already sorted by rank so the first item
// of each rank comes first (in rank order), the rest after in their order.
func firstOfEachRank[T any](items []T, rank func(int) int) {
	var heads, rest []T
	last := -1
	for i, it := range items {
		if r := rank(i); r != last {
			heads = append(heads, it)
			last = r
			continue
		}
		rest = append(rest, it)
	}
	copy(items, append(heads, rest...))
}

// describeForeignFields is "path (field manager "m"); ..." for fields in
// rank order, cut under foreignFieldMessageMax (less room) with a count of
// what was left out.
func describeForeignFields(prefix string, fields []foreignField, room int) string {
	entries := make([]string, 0, len(fields))
	for _, f := range fields {
		entries = append(entries, fmt.Sprintf("%s (field manager %s)", f.boundedDisplay(), quoteManagers(f.managers)))
	}
	return joinBounded(prefix, entries, foreignFieldMessageMax-room)
}

// joinBounded joins entries after prefix with "; ", within max bytes: an
// entry goes in only while the " (and N more)" the rest would need still
// fits after it, and a first entry too long on its own is cut on a rune
// boundary to leave that room.
func joinBounded(prefix string, entries []string, max int) string {
	more := func(n int) string {
		if n == 0 {
			return ""
		}
		return fmt.Sprintf(" (and %d more)", n)
	}
	var b strings.Builder
	b.WriteString(prefix)
	for i, e := range entries {
		if i > 0 {
			e = "; " + e
		}
		rest := more(len(entries) - i - 1)
		if b.Len()+len(e)+len(rest) <= max {
			b.WriteString(e)
			continue
		}
		if i == 0 {
			b.WriteString(truncateOnRune(e, max-b.Len()-len(rest)))
			b.WriteString(rest)
		} else {
			b.WriteString(more(len(entries) - i))
		}
		break
	}
	return b.String()
}

// foreignFieldScopeFor says whether a Deployment this controller renders is
// checked, and what is in scope on it. Checked: the credential broker, its
// exec tier, kube-proxy, the Teams inbound relay (it holds a projected broker
// token) and the profile worker pools, with their template metadata; and the
// agent's gateway Deployment and the A2A components, without it. Any other
// Deployment is not looked at.
func foreignFieldScopeFor(agent *agentv1alpha1.PlatformAgent, dep *appsv1.Deployment) (foreignFieldScope, bool) {
	scope := foreignFieldScope{selectorLabels: selectorLabelKeys(dep)}
	if dep.Namespace == agent.Namespace {
		switch dep.Name {
		case credentialProxyName(agent), credentialProxyExecTierName(agent), kubeProxyName(agent), teamsInboundName(agent):
			scope.templateMetadata = true
			return scope, true
		case agent.Name + "-gateway", a2aGatewayName(agent), a2aCalloutName(agent), a2aDispatcherName(agent),
			a2aVerifierName(agent), a2aMCPName(agent), a2aCuratorName(agent):
			return scope, true
		}
		return scope, false
	}
	if dep.Namespace == profileNamespaceName(agent) && dep.Labels[a2aComponentLabel] == agentProfileWorkerComponent {
		scope.templateMetadata = true
		return scope, true
	}
	return scope, false
}

// foreignFieldMemory is what this process remembers about one PlatformAgent's
// reported fields: per Deployment, the paths whose Event was written for the
// stretch they have been present. Lost on restart, which costs one more Event
// per field.
type foreignFieldMemory struct {
	mu sync.Mutex
	// reported maps each Deployment's reported paths to their value digest
	// (foreignValueDigest).
	reported map[types.NamespacedName]map[string]string
	// remembered are the findings themselves, for a recheck that cannot read
	// the Deployment, and scopes the scope each was found in, which a recheck
	// uses rather than deriving it again from labels another writer can
	// strip.
	remembered map[types.NamespacedName][]foreignField
	scopes     map[types.NamespacedName]foreignFieldScope
}

// forget drops a Deployment's record. The caller holds mu.
func (m *foreignFieldMemory) forget(key types.NamespacedName) {
	delete(m.reported, key)
	delete(m.remembered, key)
	delete(m.scopes, key)
}

func (r *PlatformAgentReconciler) foreignFieldMemoryFor(agent *agentv1alpha1.PlatformAgent) *foreignFieldMemory {
	v, _ := r.foreignFieldMemory.LoadOrStore(client.ObjectKeyFromObject(agent), &foreignFieldMemory{
		reported:   map[types.NamespacedName]map[string]string{},
		remembered: map[types.NamespacedName][]foreignField{},
		scopes:     map[types.NamespacedName]foreignFieldScope{},
	})
	return v.(*foreignFieldMemory)
}

// forgetForeignTemplateFields drops the memory when the CR is deleted.
func (r *PlatformAgentReconciler) forgetForeignTemplateFields(agent *agentv1alpha1.PlatformAgent) {
	r.foreignFieldMemory.Delete(client.ObjectKeyFromObject(agent))
}

// reportForeignTemplateFields is the step applyManaged runs after applying a
// Deployment. dep holds what the API server returned from the apply,
// managedFields included, so no read is needed and nothing is written to the
// Deployment.
func (r *PlatformAgentReconciler) reportForeignTemplateFields(ctx context.Context, agent *agentv1alpha1.PlatformAgent, dep *appsv1.Deployment) {
	scope, checked := foreignFieldScopeFor(agent, dep)
	if !checked {
		return
	}
	r.reportForeignTemplateFieldsInScope(ctx, agent, dep, scope)
}

// reportForeignTemplateFieldsInScope is reportForeignTemplateFields with the
// scope given: from the render on an apply, or as remembered on a recheck.
func (r *PlatformAgentReconciler) reportForeignTemplateFieldsInScope(ctx context.Context, agent *agentv1alpha1.PlatformAgent, dep *appsv1.Deployment, scope foreignFieldScope) {
	depKey := client.ObjectKeyFromObject(dep)
	collector := foreignTemplateFieldsFrom(ctx)
	collector.markChecked(depKey)
	mem := r.foreignFieldMemoryFor(agent)
	log := logf.FromContext(ctx)
	found, err := findForeignTemplateFields(dep.ManagedFields, scope)
	if err != nil {
		// A managedFields entry this cannot parse is the API server's bug, not
		// a reason to stop the reconcile; say so, keep what was found before,
		// and look again next pass.
		log.Error(err, "could not read the field managers of a Deployment; foreign pod-template fields are not checked on this pass",
			"namespace", dep.Namespace, "name", dep.Name)
		mem.mu.Lock()
		collector.addRemembered(depKey, mem.remembered[depKey])
		mem.mu.Unlock()
		return
	}
	live, err := runtime.DefaultUnstructuredConverter.ToUnstructured(dep)
	if err != nil {
		log.Error(err, "could not read a Deployment for foreign pod-template fields", "namespace", dep.Namespace, "name", dep.Name)
		return
	}

	mem.mu.Lock()
	defer mem.mu.Unlock()
	reported := mem.reported[depKey]
	if reported == nil {
		reported = map[string]string{}
	}
	// A field found before stays found while it is still on the object and
	// the operator's apply doesn't own it, even when no entry names it any
	// more: a writer can delete its own managedFields entry and leave the
	// field.
	seen := map[string]bool{}
	for _, f := range found {
		seen[strings.Join(f.path, "\x00")] = true
	}
	ours := operatorOwnedTree(dep.ManagedFields)
	for _, f := range mem.remembered[depKey] {
		if !seen[strings.Join(f.path, "\x00")] && ours.at(f.path...) == nil {
			found = append(found, f)
		}
	}
	present := map[string]string{}
	var fresh, kept []foreignField
	for _, f := range found {
		value, ok := liveForeignValue(live, f.path)
		if !ok || isServerDefault(live, f.path, value) {
			continue
		}
		key := strings.Join(f.path, "\x00")
		// A struct or list named whole (a lifecycle, a probe, affinity) is
		// keyed with its value too, so a change inside it is a new finding.
		digest := foreignValueDigest(value)
		present[key] = digest
		if old, ok := reported[key]; !ok || old != digest {
			fresh = append(fresh, f)
		}
		kept = append(kept, f)
		collector.add(dep, f)
	}
	// One Event per Deployment when its set of findings gains a field, not
	// one per field: client-go's recorder merges and rate-limits same-reason
	// Events per object, so a burst of per-field Events (thirty labels ahead
	// of a sidecar) would drop the ones that matter and crowd out the
	// PlatformAgent's other warnings. The new fields are listed hostile-first.
	if len(fresh) > 0 {
		sortForeignFields(fresh)
		advice := foreignFieldAdvice(agent, dep)
		msg := describeForeignFields(fmt.Sprintf("Deployment %s/%s has %d new field(s) another manager added, reported and kept: ", dep.Namespace, dep.Name, len(fresh)), fresh, len(advice)+1) + "." + advice
		r.recordEvent(agent, corev1.EventTypeWarning, reasonForeignFieldFound, truncateOnRune(msg, foreignFieldMessageMax))
	}
	if len(present) == 0 {
		mem.forget(depKey)
		return
	}
	mem.reported[depKey] = present
	mem.remembered[depKey] = kept
	mem.scopes[depKey] = scope
}

// foreignValueDigest is a whole-struct or list finding's value as JSON, or ""
// for a scalar, whose change is the server's or the operator's business.
func foreignValueDigest(v any) string {
	switch v.(type) {
	case map[string]any, []any:
		j, _ := json.Marshal(v)
		return string(j)
	}
	return ""
}

// foreignFieldAdvice is what an Event tells its reader: on the gateway, the
// spec field that adds env, volumes and sidecars; elsewhere, where the spec
// adds none, the docs section on removing the field.
func foreignFieldAdvice(agent *agentv1alpha1.PlatformAgent, dep *appsv1.Deployment) string {
	if dep.Namespace == agent.Namespace && dep.Name == agent.Name+"-gateway" {
		return " To keep a field on the gateway, add it through the PlatformAgent's spec.deployment (on a chart install, the chart value platformAgent.deployment.env for env); otherwise remove it from the Deployment."
	}
	return " Remove a field from the Deployment if it isn't meant to be there (" + foreignFieldsDocsSection + ")."
}

// quoteManagers is the first manager quoted, and "+N" for the rest, so
// co-owning managers can't fill a message.
func quoteManagers(managers []string) string {
	if len(managers) == 0 {
		return ""
	}
	out := strconv.Quote(truncateOnRune(managers[0], foreignManagerNameMax))
	if len(managers) > 1 {
		out += fmt.Sprintf(" +%d", len(managers)-1)
	}
	return out
}

// foreignTemplateFields collects one pass's findings for the condition, the
// way profileNamespaceFailures collects its failures: Reconcile puts one in
// the pass's context and the status writers read it.
type foreignTemplateFields struct {
	mu      sync.Mutex
	records map[string]foreignFieldRecord
	// checked are the Deployments this pass looked at.
	checked map[types.NamespacedName]bool
}

func (c *foreignTemplateFields) markChecked(key types.NamespacedName) {
	if c == nil {
		return
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.checked == nil {
		c.checked = map[types.NamespacedName]bool{}
	}
	c.checked[key] = true
}

func (c *foreignTemplateFields) wasChecked(key types.NamespacedName) bool {
	if c == nil {
		return true
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.checked[key]
}

// recheckUnappliedForeignTemplateFields looks again, before a full pass
// writes the condition, at every Deployment this process last found foreign
// fields on that the pass did not apply: the MCP server and curator while the
// auth callout is held, a profile pool while the profile namespace isn't
// ready. Without it the full pass would clear the condition with the fields
// still there. Each is read (uncached, as the profile namespace's
// Deployments are) and checked as after an apply, with nothing written; one
// that is gone is forgotten. An Event is written only if its findings grew.
//
// The memory is this process's: after an operator restart, a Deployment no
// pass applies is not rechecked until one applies it again.
func (r *PlatformAgentReconciler) recheckUnappliedForeignTemplateFields(ctx context.Context, agent *agentv1alpha1.PlatformAgent) {
	collector := foreignTemplateFieldsFrom(ctx)
	if collector == nil {
		return
	}
	mem := r.foreignFieldMemoryFor(agent)
	mem.mu.Lock()
	var keys []types.NamespacedName
	scopes := map[types.NamespacedName]foreignFieldScope{}
	for key := range mem.reported {
		if !collector.wasChecked(key) {
			keys = append(keys, key)
			scopes[key] = mem.scopes[key]
		}
	}
	mem.mu.Unlock()
	for _, key := range keys {
		live := &appsv1.Deployment{}
		if err := r.a2aReader().Get(ctx, key, live); err != nil {
			if apierrors.IsNotFound(err) {
				mem.mu.Lock()
				mem.forget(key)
				mem.mu.Unlock()
				continue
			}
			// Unreadable: keep what was found, so the condition doesn't clear
			// on a guess.
			logf.FromContext(ctx).Error(err, "could not read a Deployment to recheck its foreign pod-template fields", "namespace", key.Namespace, "name", key.Name)
			mem.mu.Lock()
			collector.addRemembered(key, mem.remembered[key])
			mem.mu.Unlock()
			continue
		}
		scope := scopes[key]
		scope.selectorLabels = selectorLabelKeys(live)
		r.reportForeignTemplateFieldsInScope(ctx, agent, live, scope)
	}
}

type foreignFieldRecord struct {
	deployment string
	field      foreignField
}

type foreignTemplateFieldsKey struct{}

func withForeignTemplateFields(ctx context.Context) context.Context {
	return context.WithValue(ctx, foreignTemplateFieldsKey{}, &foreignTemplateFields{})
}

// foreignTemplateFieldsFrom is the pass's collector, or nil outside Reconcile.
func foreignTemplateFieldsFrom(ctx context.Context) *foreignTemplateFields {
	f, _ := ctx.Value(foreignTemplateFieldsKey{}).(*foreignTemplateFields)
	return f
}

// addRemembered adds a Deployment's last findings by key.
func (c *foreignTemplateFields) addRemembered(key types.NamespacedName, fields []foreignField) {
	dep := &appsv1.Deployment{ObjectMeta: metav1.ObjectMeta{Namespace: key.Namespace, Name: key.Name}}
	for _, f := range fields {
		c.add(dep, f)
	}
}

func (c *foreignTemplateFields) add(dep *appsv1.Deployment, f foreignField) {
	if c == nil {
		return
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.records == nil {
		c.records = map[string]foreignFieldRecord{}
	}
	name := dep.Namespace + "/" + dep.Name
	c.records[name+"\x00"+strings.Join(f.path, "\x00")] = foreignFieldRecord{deployment: name, field: f}
}

// message is the condition's message for the pass, or "" when it found
// nothing: hostile-first (foreignFieldRank), then by Deployment and path, so
// a pass that finds the same fields writes the same text and the status is
// not rewritten on every pass; bounded, with a count of what was left out, so
// labels never push a sidecar past the bound.
func (c *foreignTemplateFields) message() string {
	if c == nil {
		return ""
	}
	c.mu.Lock()
	recs := make([]foreignFieldRecord, 0, len(c.records))
	for _, r := range c.records {
		recs = append(recs, r)
	}
	c.mu.Unlock()
	if len(recs) == 0 {
		return ""
	}
	sort.Slice(recs, func(i, j int) bool {
		ri, rj := foreignFieldRank(recs[i].field.path), foreignFieldRank(recs[j].field.path)
		if ri != rj {
			return ri < rj
		}
		if recs[i].deployment != recs[j].deployment {
			return recs[i].deployment < recs[j].deployment
		}
		return recs[i].field.display() < recs[j].field.display()
	})
	firstOfEachRank(recs, func(i int) int { return foreignFieldRank(recs[i].field.path) })
	entries := make([]string, 0, len(recs))
	for _, r := range recs {
		entries = append(entries, fmt.Sprintf("Deployment %s %s (field manager %s)", r.deployment, r.field.boundedDisplay(), quoteManagers(r.field.managers)))
	}
	return joinBounded("Fields another manager added, reported and kept: ", entries, foreignFieldMessageMax)
}

// foreignTemplateFieldsConditionCurrent reports whether the condition already
// says what setForeignTemplateFieldsCondition would make it say, on the
// profileNamespaceConditionCurrent terms: clearClean is a full pass.
func foreignTemplateFieldsConditionCurrent(agent *agentv1alpha1.PlatformAgent, msg string, clearClean bool) bool {
	existing := meta.FindStatusCondition(agent.Status.Conditions, foreignTemplateFieldsConditionType)
	if msg == "" {
		return !clearClean || existing == nil
	}
	return existing != nil && existing.Status == metav1.ConditionTrue &&
		existing.Reason == reasonForeignFieldFound && existing.Message == msg &&
		existing.ObservedGeneration == agent.Generation
}

// setForeignTemplateFieldsCondition writes the condition True when the pass
// found a foreign field, and when it did not, removes it on a full pass and
// leaves it on a park. The caller does the API write.
func setForeignTemplateFieldsCondition(agent *agentv1alpha1.PlatformAgent, msg string, clearClean bool, now metav1.Time) {
	if msg == "" {
		if clearClean {
			meta.RemoveStatusCondition(&agent.Status.Conditions, foreignTemplateFieldsConditionType)
		}
		return
	}
	meta.SetStatusCondition(&agent.Status.Conditions, metav1.Condition{
		Type:               foreignTemplateFieldsConditionType,
		Status:             metav1.ConditionTrue,
		Reason:             reasonForeignFieldFound,
		Message:            msg,
		ObservedGeneration: agent.Generation,
		LastTransitionTime: now,
	})
}
