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
	"testing"

	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

// managedField carries its fields through FieldsV1's accessor unchanged, as a
// FieldsV1-typed entry.
func TestManagedFieldCarriesItsFieldsVerbatim(t *testing.T) {
	const fields = `{"f:status":{"f:conditions":{}}}`
	at := metav1.Unix(1700000000, 0)
	e := managedField("kubelet", string(metav1.ManagedFieldsOperationUpdate), "status", at, fields)
	if e.FieldsV1 == nil || string(e.FieldsV1.GetRawBytes()) != fields || e.FieldsType != "FieldsV1" {
		t.Fatalf("entry = %+v (fields %q), want FieldsV1 holding %q", e, e.FieldsV1.GetRawBytes(), fields)
	}
	if e.Manager != "kubelet" || e.Subresource != "status" || e.Time == nil || !e.Time.Equal(&at) {
		t.Fatalf("entry = %+v, want manager kubelet, subresource status, time %v", e, at)
	}
}
