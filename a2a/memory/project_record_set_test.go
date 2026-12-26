// Copyright 2026 The Kubernetes Authors.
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

package memory

import (
	"archive/tar"
	"bytes"
	"encoding/json"
	"maps"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"testing"
)

// TestProjectRecordsMatchTheSharedRows runs tests/data/project_record_set.json
// through the snapshot unpack and projectRecords. The project review's
// planner_state.py reads the same rows from a git checkout (record_set), so a
// record-active gate sees the records the index holds.
func TestProjectRecordsMatchTheSharedRows(t *testing.T) {
	raw, err := os.ReadFile(filepath.Join("..", "..", "tests", "data", "project_record_set.json"))
	if err != nil {
		t.Fatal(err)
	}
	var doc struct {
		Cases []struct {
			Name    string              `json:"name"`
			Intent  *string             `json:"intent"`
			Files   map[string]string   `json:"files"`
			Links   map[string]string   `json:"links"`
			Indexed map[string][]string `json:"indexed"`
		} `json:"cases"`
	}
	if err := json.Unmarshal(raw, &doc); err != nil {
		t.Fatal(err)
	}
	if len(doc.Cases) < 20 {
		t.Fatalf("%d rows, want the whole table", len(doc.Cases))
	}
	for _, c := range doc.Cases {
		t.Run(c.Name, func(t *testing.T) {
			files := maps.Clone(c.Files)
			if c.Intent != nil {
				files[".kube-agents/intent.yaml"] = *c.Intent
			}
			var buf bytes.Buffer
			tw := tar.NewWriter(&buf)
			for _, name := range slices.Sorted(maps.Keys(files)) {
				body := []byte(files[name])
				if err := tw.WriteHeader(&tar.Header{Name: name, Mode: 0o644, Size: int64(len(body)), Typeflag: tar.TypeReg}); err != nil {
					t.Fatal(err)
				}
				if _, err := tw.Write(body); err != nil {
					t.Fatal(err)
				}
			}
			for _, name := range slices.Sorted(maps.Keys(c.Links)) {
				if err := tw.WriteHeader(&tar.Header{Name: name, Linkname: c.Links[name], Mode: 0o777, Typeflag: tar.TypeSymlink}); err != nil {
					t.Fatal(err)
				}
			}
			if err := tw.Close(); err != nil {
				t.Fatal(err)
			}
			vDir := filepath.Join(t.TempDir(), "acme__gitops")
			if err := unpackVerifiedSnapshotArchive(t.TempDir(), vDir, "acme/gitops", buf.Bytes(), false); err != nil {
				t.Fatal(err)
			}
			recs, _, err := projectRecords(vDir, "acme/gitops", func(string, string) {})
			if err != nil {
				t.Fatal(err)
			}
			got := map[string][]string{}
			for _, r := range recs {
				got[r.Meta.ID] = append(got[r.Meta.ID], string(r.Meta.Status))
			}
			for id := range got {
				slices.Sort(got[id])
			}
			want := map[string][]string{}
			for id, statuses := range c.Indexed {
				want[id] = slices.Sorted(slices.Values(statuses))
			}
			if !reflect.DeepEqual(got, want) {
				t.Errorf("indexed %v, want %v", got, want)
			}
		})
	}
}
