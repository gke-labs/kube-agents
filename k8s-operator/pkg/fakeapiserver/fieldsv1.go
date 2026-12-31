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

import metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"

// fieldsV1Of is a FieldsV1 holding raw, set through the accessor: k8s.io 0.38
// removes the Raw field by default, and SetRawBytes is on both 0.37 and 0.38
// (#11398).
func fieldsV1Of(raw []byte) *metav1.FieldsV1 {
	f := &metav1.FieldsV1{}
	f.SetRawBytes(raw)
	return f
}
