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
	"unicode/utf8"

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

func TestCompactDescriptionKeepsOpeningSentenceAndDeprecation(t *testing.T) {
	cases := []struct {
		name string
		in   string
		want string
	}{
		{
			name: "short single sentence unchanged",
			in:   "Name is the widget's name.",
			want: "Name is the widget's name.",
		},
		{
			name: "drops second sentence and later non-deprecated paragraphs",
			in:   "EgressPolicy selects the NetworkPolicy the operator renders.\n\"None\" (the default) renders nothing.\n\nSecond paragraph essay.",
			want: "EgressPolicy selects the NetworkPolicy the operator renders.",
		},
		{
			name: "keeps opening sentence of Deprecated paragraph after dropping middle paragraphs",
			in:   "Legacy names the old repository.\nExtra detail here.\n\nImplementation note.\n\nDeprecated: use Forges and\nRepositories instead. Second deprecation sentence dropped.",
			want: "Legacy names the old repository.\n\nDeprecated: use Forges and Repositories instead.",
		},
		{
			name: "ignores abbreviations, dotted paths, backticks, and parentheticals",
			in:   "Pool maps projects (see spec.scope; e.g. proj-a. Other note) and `v1.0. foo` to an IP like 169.254.169.254, i.e. the resolver. Second sentence.",
			want: "Pool maps projects (see spec.scope; e.g. proj-a. Other note) and `v1.0. foo` to an IP like 169.254.169.254, i.e. the resolver.",
		},
		{
			name: "keeps closing quote with sentence ending",
			in:   "Mode defaults to \"None.\" Anything else enables enforcement.",
			want: "Mode defaults to \"None.\"",
		},
		{
			name: "replaces trailing colon introducing dropped example",
			in:   "Kind introduces the example below:\n\n  kind: Widget",
			want: "Kind introduces the example below.",
		},
		{
			name: "does not swallow sentence ending in the word no",
			in:   "Defaults to no. Set true to opt in.",
			want: "Defaults to no.",
		},
		{
			name: "empty or whitespace collapses to empty",
			in:   "   \n\n  ",
			want: "",
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := compactDescription(tc.in); got != tc.want {
				t.Errorf("compactDescription:\n got: %q\nwant: %q", got, tc.want)
			}
		})
	}
}

func TestCompactDescriptionCapsLongSingleSentenceAtWordBoundaryAndValidUTF8(t *testing.T) {
	// Em-dashes are 3-byte UTF-8 runes; truncation must count runes and never split a rune.
	long := "MemoryBudgetMiB is the pod memory budget — " + strings.Repeat("alpha — beta ", 30) + "end."
	got := compactDescription(long)
	if !utf8.ValidString(got) {
		t.Fatalf("result is not valid UTF-8: %q", got)
	}
	if n := utf8.RuneCountInString(got); n > maxSummaryRunes {
		t.Errorf("rune count %d exceeds maxSummaryRunes (%d): %q", n, maxSummaryRunes, got)
	}
	if !strings.HasSuffix(got, summaryEllipsis) {
		t.Errorf("expected %q suffix on truncated description: %q", summaryEllipsis, got)
	}
	// Truncating right on a word boundary must not drop the complete word before the space.
	exactWord := strings.Repeat("a", maxSummaryRunes-len(summaryEllipsis)) + " tail"
	if gotExact := compactDescription(exactWord); gotExact != strings.Repeat("a", maxSummaryRunes-len(summaryEllipsis))+summaryEllipsis {
		t.Errorf("exact word boundary truncated too aggressively: %q", gotExact)
	}
	// A space before the half-budget floor must not collapse a long token to the leading word.
	longToken := "Prefix " + strings.Repeat("x", maxSummaryRunes)
	wantFloor := longToken[:maxSummaryRunes-len(summaryEllipsis)] + summaryEllipsis
	if gotFloor := compactDescription(longToken); gotFloor != wantFloor {
		t.Errorf("half-budget floor failed:\n got: %q\nwant: %q", gotFloor, wantFloor)
	}
}

func TestCompactDescriptionCapsLongDeprecatedParagraph(t *testing.T) {
	dep := "Deprecated: " + strings.Repeat("migrate ", 50) + "now."
	got := compactDescription("Old field.\n\n" + dep)
	parts := strings.Split(got, paragraphSeparator)
	if len(parts) != 2 {
		t.Fatalf("expected 2 paragraphs, got %d: %q", len(parts), got)
	}
	if parts[0] != "Old field." {
		t.Errorf("opening sentence = %q", parts[0])
	}
	if n := utf8.RuneCountInString(parts[1]); n > maxSummaryRunes {
		t.Errorf("deprecated paragraph rune count %d exceeds %d", n, maxSummaryRunes)
	}
	if !strings.HasPrefix(parts[1], deprecatedParagraphPrefix) || !strings.HasSuffix(parts[1], summaryEllipsis) {
		t.Errorf("unexpected truncated deprecated paragraph: %q", parts[1])
	}
}

func TestRunCompactsLocalDescriptionsAndLeavesDataDescriptionsAlone(t *testing.T) {
	longWidget := strings.Replace(widgetCRD,
		"description: Name is ours.",
		"description: |\n                  Name is ours. Second sentence dropped.\n\n                  Second paragraph dropped.\n\n                  Deprecated: use Title.",
		1,
	)
	longWidget = strings.Replace(longWidget,
		"description: kept, this is data",
		"description: kept, this is data. Second sentence in data stays.",
		1,
	)
	dir, path := writeWidget(t, longWidget)
	if err := run(strings.NewReader(widgetModel), dir); err != nil {
		t.Fatalf("run: %v", err)
	}
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	var crd map[string]any
	if err := yaml.Unmarshal(data, &crd); err != nil {
		t.Fatal(err)
	}
	root, err := schemaRoot(crd)
	if err != nil {
		t.Fatal(err)
	}
	spec, err := lookup(root, "spec")
	if err != nil {
		t.Fatal(err)
	}
	gotName, _ := descriptionAt(t, spec, "properties/name")
	wantName := "Name is ours.\n\nDeprecated: use Title."
	if gotName != wantName {
		t.Errorf("name description = %q, want %q", gotName, wantName)
	}
	labels, _ := spec["properties"].(map[string]any)["labels"].(map[string]any)
	def, _ := labels["default"].(map[string]any)
	if def["description"] != "kept, this is data. Second sentence in data stays." {
		t.Errorf("default data description was altered: %v", def["description"])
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
