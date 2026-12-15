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
	"strings"
	"testing"

	"sigs.k8s.io/yaml"
)

// widgetCRD is a CRD in controller-gen's layout: a local field (name), a
// field of another package's type (volume, its nested text upstream's), a
// list and a map of such types, and a default whose data has a
// "description" key of its own.
const widgetCRD = `---
apiVersion: apiextensions.k8s.io/v1
kind: CustomResourceDefinition
metadata:
  name: widgets.example.io
spec:
  group: example.io
  names:
    kind: Widget
    plural: widgets
  scope: Namespaced
  versions:
  - name: v1
    schema:
      openAPIV3Schema:
        description: Widget is a widget.
        properties:
          spec:
            description: Spec is the widget's spec.
            properties:
              labels:
                default:
                  description: kept, this is data
                description: Labels is ours.
                type: object
              name:
                description: Name is ours.
                type: string
              owner:
                description: Owner is ours.
                properties:
                  team:
                    description: Team is ours too.
                    type: string
                type: object
              shelves:
                additionalProperties:
                  description: Shelf is ours.
                  properties:
                    volume:
                      description: Volume on a shelf is ours.
                      properties:
                        name:
                          allOf:
                          - description: upstream text in allOf
                          description: upstream text
                          type: string
                      type: object
                  type: object
                description: Shelves is ours.
                type: object
              volume:
                description: Volume is ours; its fields are upstream's.
                properties:
                  name:
                    description: upstream text
                    type: string
                  source:
                    anyOf:
                    - description: upstream text in anyOf
                      type: object
                    description: upstream text
                    properties:
                      path:
                        description: upstream text
                        type: string
                    type: object
                type: object
              volumes:
                description: Volumes is ours.
                items:
                  description: upstream item text
                  properties:
                    name:
                      description: upstream text
                      type: string
                  type: object
                type: array
              volumesByName:
                additionalProperties:
                  description: upstream value text
                  properties:
                    name:
                      description: upstream text
                      type: string
                  type: object
                description: VolumesByName is ours.
                type: object
            type: object
          status:
            description: Status is the widget's status.
            properties:
              conditions:
                description: Conditions is ours.
                items:
                  description: upstream condition text
                  properties:
                    reason:
                      description: upstream text
                      type: string
                  type: object
                type: array
            type: object
        type: object
    served: true
    storage: true
`

const widgetModel = `{"kinds":[{"kind":"Widget","spec":[
  {"path":"labels","external":false},
  {"path":"name","external":false},
  {"path":"volume","external":true},
  {"path":"volumes","external":true},
  {"path":"volumesByName","external":true},
  {"path":"owner","external":false},
  {"path":"owner.team","external":false},
  {"path":"shelves","external":false},
  {"path":"shelves{}.volume","external":true}
],"status":[
  {"path":"conditions","external":true}
]}]}`

func writeWidget(t *testing.T, crd string) (dir, path string) {
	t.Helper()
	dir = t.TempDir()
	path = filepath.Join(dir, "example.io_widgets.yaml")
	if err := os.WriteFile(path, []byte(crd), 0o600); err != nil {
		t.Fatal(err)
	}
	return dir, path
}

func trimmedSpec(t *testing.T, model string) map[string]any {
	t.Helper()
	return trimmedTree(t, model, "spec")
}

func trimmedTree(t *testing.T, model, tree string) map[string]any {
	t.Helper()
	dir, path := writeWidget(t, widgetCRD)
	if err := run(strings.NewReader(model), dir); err != nil {
		t.Fatalf("run: %v", err)
	}
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.HasPrefix(string(data), documentStart) {
		t.Errorf("the trimmed file lost controller-gen's document separator")
	}
	var crd map[string]any
	if err := yaml.Unmarshal(data, &crd); err != nil {
		t.Fatal(err)
	}
	root, err := schemaRoot(crd)
	if err != nil {
		t.Fatal(err)
	}
	node, err := lookup(root, tree)
	if err != nil {
		t.Fatal(err)
	}
	return node
}

func descriptionAt(t *testing.T, spec map[string]any, path string) (string, bool) {
	t.Helper()
	node := spec
	for _, key := range strings.Split(path, "/") {
		next, ok := node[key].(map[string]any)
		if !ok {
			if list, isList := node[key].([]any); isList && len(list) > 0 {
				next, ok = list[0].(map[string]any)
			}
		}
		if !ok {
			t.Fatalf("no %q in %s", key, path)
		}
		node = next
	}
	d, ok := node["description"].(string)
	return d, ok
}

func TestAnExternalFieldKeepsItsOwnDescriptionAndLosesItsTypes(t *testing.T) {
	spec := trimmedSpec(t, widgetModel)
	for path, want := range map[string]string{
		"properties/volume":        "Volume is ours; its fields are upstream's.",
		"properties/volumes":       "Volumes is ours.",
		"properties/volumesByName": "VolumesByName is ours.",
	} {
		if got, _ := descriptionAt(t, spec, path); got != want {
			t.Errorf("%s: description %q, want %q", path, got, want)
		}
	}
	for _, path := range []string{
		"properties/volume/properties/name",
		"properties/volume/properties/source",
		"properties/volume/properties/source/anyOf",
		"properties/volume/properties/source/properties/path",
		"properties/volumes/items",
		"properties/volumes/items/properties/name",
		"properties/volumesByName/additionalProperties",
		"properties/volumesByName/additionalProperties/properties/name",
	} {
		if got, ok := descriptionAt(t, spec, path); ok {
			t.Errorf("%s: kept upstream description %q", path, got)
		}
	}
}

func TestLocalFieldsAndTheSchemaRootKeepTheirDescriptions(t *testing.T) {
	spec := trimmedSpec(t, widgetModel)
	if got, _ := spec["description"].(string); got != "Spec is the widget's spec." {
		t.Errorf("spec description %q", got)
	}
	for path, want := range map[string]string{
		"properties/name":                                           "Name is ours.",
		"properties/owner":                                          "Owner is ours.",
		"properties/owner/properties/team":                          "Team is ours too.",
		"properties/shelves":                                        "Shelves is ours.",
		"properties/shelves/additionalProperties":                   "Shelf is ours.",
		"properties/shelves/additionalProperties/properties/volume": "Volume on a shelf is ours.",
	} {
		if got, _ := descriptionAt(t, spec, path); got != want {
			t.Errorf("%s: description %q, want %q", path, got, want)
		}
	}
}

func TestAMapValuesExternalFieldIsTrimmedBelowIt(t *testing.T) {
	spec := trimmedSpec(t, widgetModel)
	for _, path := range []string{
		"properties/shelves/additionalProperties/properties/volume/properties/name",
		"properties/shelves/additionalProperties/properties/volume/properties/name/allOf",
	} {
		if got, ok := descriptionAt(t, spec, path); ok {
			t.Errorf("%s: kept upstream description %q", path, got)
		}
	}
}

func TestTheStatusTreeIsTrimmedToo(t *testing.T) {
	status := trimmedTree(t, widgetModel, "status")
	if got, _ := descriptionAt(t, status, "properties/conditions"); got != "Conditions is ours." {
		t.Errorf("conditions description %q", got)
	}
	for _, path := range []string{
		"properties/conditions/items",
		"properties/conditions/items/properties/reason",
	} {
		if got, ok := descriptionAt(t, status, path); ok {
			t.Errorf("%s: kept upstream description %q", path, got)
		}
	}
}

func TestADescriptionKeyInsideDataIsNotASchemaDescription(t *testing.T) {
	// labels is local, so mark it external too: the walk must still leave
	// the "description" inside its default alone.
	model := strings.Replace(widgetModel, `{"path":"labels","external":false}`, `{"path":"labels","external":true}`, 1)
	spec := trimmedSpec(t, model)
	labels, _ := spec["properties"].(map[string]any)["labels"].(map[string]any)
	def, _ := labels["default"].(map[string]any)
	if def["description"] != "kept, this is data" {
		t.Errorf("default data lost its description key: %v", labels["default"])
	}
}

func TestANoOpPassRewritesTheFileByteForByte(t *testing.T) {
	// controller-gen and this command marshal with the same sigs.k8s.io/yaml,
	// so a CRD with nothing to trim must come back unchanged; otherwise
	// every `make manifests` would reformat files it did not trim.
	dir, path := writeWidget(t, widgetCRD)
	if err := run(strings.NewReader(`{"kinds":[{"kind":"Widget","spec":[],"status":[]}]}`), dir); err != nil {
		t.Fatal(err)
	}
	before, err := yaml.Marshal(mustUnmarshal(t, widgetCRD))
	if err != nil {
		t.Fatal(err)
	}
	after, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	if string(after) != documentStart+string(before) {
		t.Errorf("a pass with nothing to trim changed the file:\n%s", after)
	}
}

func TestAModelFieldTheCRDDoesNotHaveFailsTheRun(t *testing.T) {
	dir, _ := writeWidget(t, widgetCRD)
	err := run(strings.NewReader(`{"kinds":[{"kind":"Widget","spec":[{"path":"gone[]","external":true}],"status":[]}]}`), dir)
	if err == nil || !strings.Contains(err.Error(), `"spec.gone[]"`) {
		t.Fatalf("got %v, want an error naming the missing field", err)
	}
}

func TestAKindWithNoCRDFileFailsTheRun(t *testing.T) {
	dir, _ := writeWidget(t, widgetCRD)
	err := run(strings.NewReader(`{"kinds":[{"kind":"Gadget","spec":[],"status":[]}]}`), dir)
	if err == nil || !strings.Contains(err.Error(), "Gadget") {
		t.Fatalf("got %v, want an error naming the kind", err)
	}
}

func TestAnEmptyModelFailsTheRun(t *testing.T) {
	dir, _ := writeWidget(t, widgetCRD)
	for _, in := range []string{"", `{"kinds":[]}`} {
		if err := run(strings.NewReader(in), dir); err == nil {
			t.Errorf("model %q: got no error", in)
		}
	}
}

func mustUnmarshal(t *testing.T, s string) map[string]any {
	t.Helper()
	var m map[string]any
	if err := yaml.Unmarshal([]byte(s), &m); err != nil {
		t.Fatal(err)
	}
	return m
}
