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

package main

import (
	"os"
	"path/filepath"
	"testing"

	"sigs.k8s.io/yaml"
)

// storedCRDBudget is the most a committed CRD may weigh as compact JSON, the
// form the API server stores it in. A CRD is one etcd object, and etcd
// refuses a write over its request limit, 1.5 MiB by default; the API
// server adds metadata and managedFields, though those stay small for a CRD
// because spec.versions is an atomic list (one managedFields entry, not the
// schema's tree). A quarter of a MiB under 1 MiB leaves room for both, and
// fails here months before an install would.
//
// The same CRD files are most of the Helm release record, which has its own
// tighter check (scripts/chart_release_size.py); this one keeps a CRD's
// growth visible on its own.
const storedCRDBudget = 768 * 1024

const crdBasesDir = "../../config/crd/bases"

func TestEveryCommittedCRDFitsTheStoredSizeBudget(t *testing.T) {
	files, err := filepath.Glob(filepath.Join(crdBasesDir, "*.yaml"))
	if err != nil {
		t.Fatal(err)
	}
	if len(files) == 0 {
		t.Fatalf("no CRD files under %s", crdBasesDir)
	}
	for _, path := range files {
		data, err := os.ReadFile(filepath.Clean(path))
		if err != nil {
			t.Fatal(err)
		}
		stored, err := yaml.YAMLToJSON(data)
		if err != nil {
			t.Fatalf("%s: %v", path, err)
		}
		if len(stored) > storedCRDBudget {
			t.Errorf("%s is %d bytes as stored JSON, over the %d-byte budget. "+
				"Shorten the longest field comments in api/v1alpha1 (the CRD carries every paragraph; "+
				"the docs pages show only the first), or move long prose to the docs site.",
				filepath.Base(path), len(stored), storedCRDBudget)
		}
	}
}
