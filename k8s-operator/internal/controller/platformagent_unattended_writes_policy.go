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
	"errors"
	"fmt"
	"io"
	"strings"
	"sync"

	admissionregistrationv1 "k8s.io/api/admissionregistration/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	apimeta "k8s.io/apimachinery/pkg/api/meta"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/types"
	utilyaml "k8s.io/apimachinery/pkg/util/yaml"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
	admissionfiles "github.com/gke-labs/kube-agents/k8s-operator/config/admission"
)

// The unattended writes admission policy and its binding are in force when the
// two objects are in the cluster and the spec of each one is the spec of the
// file that the operator ships (config/admission/unattended-writes-policy.yaml,
// which the operator embeds). The operator reads the two by name, with no
// cache, and compares each spec with the file: a field that the file sets has
// the same value in the cluster, and a field that the file does not set is
// empty in the cluster or has the value of unattendedWritesPolicyDefaults.
const (
	unattendedWritesPolicyKind  = "ValidatingAdmissionPolicy"
	unattendedWritesBindingKind = "ValidatingAdmissionPolicyBinding"
	// admissionKindField and admissionSpecField are the two keys of a document
	// of the shipped file that the compare reads.
	admissionKindField = "kind"
	admissionSpecField = "spec"
	// admissionSpecEachItem stands, in the path of an admissionSpecDefault, for
	// each item of a list.
	admissionSpecEachItem = "*"

	// Why the two objects are not in force, with the kind and the name.
	unattendedWritesNotInClusterFormat = "the %s %s is not in the cluster"
	unattendedWritesSpecDiffersFormat  = "the spec of the %s %s in the cluster differs from the spec that the operator ships"
	// Which read failed, with the kind and the name.
	unattendedWritesNoGetGrantFormat = "the operator can't read the %s %s (its role lacks the get grant)"
	unattendedWritesReadFailedFormat = "the read of the %s %s failed: %v"
	// unattendedWritesShippedFileFormat: the operator cannot read its own copy
	// of the file. It counts as a failed read.
	unattendedWritesShippedFileFormat = "the operator can't read its own copy of the policy file: %v"
	// unattendedWritesShippedNoSpecFormat: that copy has no spec of a kind.
	unattendedWritesShippedNoSpecFormat = "the file has no spec of a %s"
)

// admissionSpecDefault is a value that the API server stores for a field that
// the shipped file does not set.
type admissionSpecDefault struct {
	// path is the field, below spec.
	path []string
	// value is what the API server stores there.
	value string
}

// unattendedWritesPolicyDefaults is each stored default that the compare
// accepts for the policy. The compare accepts none for the binding.
var unattendedWritesPolicyDefaults = []admissionSpecDefault{
	{path: []string{"matchConstraints", "matchPolicy"}, value: string(admissionregistrationv1.Equivalent)},
	{path: []string{"matchConstraints", "resourceRules", admissionSpecEachItem, "scope"}, value: string(admissionregistrationv1.AllScopes)},
}

// unattendedWritesPolicyRead is what one pass read of the policy and of its
// binding.
type unattendedWritesPolicyRead struct {
	// policy and binding are the versions of the two objects. They are set
	// only when the two are in force.
	policy, binding agentv1alpha1.UnattendedWritesObjectVersion
	// notInForce says why the two are not in force, when the pass read that:
	// one of them is not in the cluster, or its spec differs from the shipped
	// one. "" otherwise.
	notInForce string
	// failed says which read failed, or "". A failed read shows nothing of
	// the two objects: the pass uses no entry and keeps the record as it is.
	failed string
}

// inForce reports whether the pass read the policy and its binding in force.
func (p unattendedWritesPolicyRead) inForce() bool {
	return p.notInForce == "" && p.failed == ""
}

// why is the reason that the pass did not read the two in force, or "".
func (p unattendedWritesPolicyRead) why() string {
	return p.notInForce + p.failed
}

// shippedUnattendedWritesSpecs is the spec of the policy and of the binding
// in the shipped file, by kind.
var shippedUnattendedWritesSpecs = sync.OnceValues(func() (map[string]map[string]any, error) {
	specs := map[string]map[string]any{}
	text := admissionfiles.UnattendedWritesPolicy
	decoder := utilyaml.NewYAMLOrJSONDecoder(strings.NewReader(text), len(text))
	for {
		var document map[string]any
		if err := decoder.Decode(&document); err != nil {
			if errors.Is(err, io.EOF) {
				break
			}
			return nil, err
		}
		kind, _ := document[admissionKindField].(string)
		if spec, ok := document[admissionSpecField].(map[string]any); ok {
			specs[kind] = spec
		}
	}
	for _, kind := range []string{unattendedWritesPolicyKind, unattendedWritesBindingKind} {
		if specs[kind] == nil {
			return nil, fmt.Errorf(unattendedWritesShippedNoSpecFormat, kind)
		}
	}
	return specs, nil
})

// readUnattendedWritesPolicy reads the policy and then its binding by name,
// with no cache, and says whether the two are in force. An object that is not
// in the cluster, a kind that the API server does not serve and a spec that
// differs from the shipped one mean that the two are not in force. A read
// that the API server refuses and a read that fails in another way are failed
// reads: the pass knows nothing of the two.
func (r *PlatformAgentReconciler) readUnattendedWritesPolicy(ctx context.Context) unattendedWritesPolicyRead {
	shipped, err := shippedUnattendedWritesSpecs()
	if err != nil {
		return unattendedWritesPolicyRead{failed: fmt.Sprintf(unattendedWritesShippedFileFormat, err)}
	}
	var read unattendedWritesPolicyRead
	for _, object := range []struct {
		kind     string
		defaults []admissionSpecDefault
		version  *agentv1alpha1.UnattendedWritesObjectVersion
	}{
		{unattendedWritesPolicyKind, unattendedWritesPolicyDefaults, &read.policy},
		{unattendedWritesBindingKind, nil, &read.binding},
	} {
		stored := &unstructured.Unstructured{}
		stored.SetGroupVersionKind(admissionregistrationv1.SchemeGroupVersion.WithKind(object.kind))
		err := r.a2aReader().Get(ctx, types.NamespacedName{Name: unattendedWritesPolicyName}, stored)
		switch {
		case err == nil:
		case apierrors.IsNotFound(err), apimeta.IsNoMatchError(err):
			// An API server that does not serve the kind (Kubernetes 1.29,
			// where the chart installs no policy) has no such object.
			return unattendedWritesPolicyRead{notInForce: fmt.Sprintf(unattendedWritesNotInClusterFormat, object.kind, unattendedWritesPolicyName)}
		case apierrors.IsForbidden(err):
			return unattendedWritesPolicyRead{failed: fmt.Sprintf(unattendedWritesNoGetGrantFormat, object.kind, unattendedWritesPolicyName)}
		default:
			return unattendedWritesPolicyRead{failed: fmt.Sprintf(unattendedWritesReadFailedFormat, object.kind, unattendedWritesPolicyName, err)}
		}
		spec, _ := stored.Object[admissionSpecField].(map[string]any)
		if !admissionSpecAsShipped(spec, shipped[object.kind], object.defaults) {
			return unattendedWritesPolicyRead{notInForce: fmt.Sprintf(unattendedWritesSpecDiffersFormat, object.kind, unattendedWritesPolicyName)}
		}
		*object.version = agentv1alpha1.UnattendedWritesObjectVersion{UID: string(stored.GetUID()), Generation: stored.GetGeneration()}
	}
	return read
}

// admissionSpecAsShipped reports whether stored, the spec of an object in the
// cluster, is the shipped spec. Each field that shipped sets has the same
// value in stored. Each field that shipped does not set is empty in stored,
// or has its value of defaults.
func admissionSpecAsShipped(stored, shipped map[string]any, defaults []admissionSpecDefault) bool {
	want := withoutEmptyFields(shipped)
	have := withoutEmptyFields(stored)
	for _, d := range defaults {
		dropStoredDefault(have, want, d.path, d.value)
	}
	// A map that held only a default is empty now.
	haveJSON, haveErr := json.Marshal(withoutEmptyFields(have))
	wantJSON, wantErr := json.Marshal(want)
	return haveErr == nil && wantErr == nil && bytes.Equal(haveJSON, wantJSON)
}

// withoutEmptyFields is a copy of value in which a map has no key with an
// empty value: null, a map with no key and a list with no item. A list keeps
// each of its items.
func withoutEmptyFields(value any) any {
	switch v := value.(type) {
	case map[string]any:
		out := map[string]any{}
		for key, field := range v {
			switch kept := withoutEmptyFields(field).(type) {
			case nil:
			case map[string]any:
				if len(kept) > 0 {
					out[key] = kept
				}
			case []any:
				if len(kept) > 0 {
					out[key] = kept
				}
			default:
				out[key] = kept
			}
		}
		return out
	case []any:
		out := make([]any, 0, len(v))
		for _, item := range v {
			out = append(out, withoutEmptyFields(item))
		}
		return out
	}
	return value
}

// dropStoredDefault takes the field at path out of stored when shipped does
// not set that field and its stored value is value.
func dropStoredDefault(stored, shipped any, path []string, value string) {
	if path[0] == admissionSpecEachItem {
		shippedItems, _ := shipped.([]any)
		storedItems, _ := stored.([]any)
		for i, item := range storedItems {
			var shippedItem any
			if i < len(shippedItems) {
				shippedItem = shippedItems[i]
			}
			dropStoredDefault(item, shippedItem, path[1:], value)
		}
		return
	}
	storedFields, ok := stored.(map[string]any)
	if !ok {
		return
	}
	shippedFields, _ := shipped.(map[string]any)
	if len(path) > 1 {
		dropStoredDefault(storedFields[path[0]], shippedFields[path[0]], path[1:], value)
		return
	}
	if _, set := shippedFields[path[0]]; !set && storedFields[path[0]] == value {
		delete(storedFields, path[0])
	}
}
