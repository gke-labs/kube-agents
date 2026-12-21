package k8sapiproxy

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"sort"
	"strings"
	"testing"
)

// keptValue sits beside every planted value; a redaction must leave it as it is.
const keptValue = "kept-value"

// plantKCCPath sets the value at steps under obj to planted metadata in shape: two keys for a map
// or a list of pairs, the value itself for a string. A field followed by "[]" becomes a list of
// two planted items and a null one.
func plantKCCPath(obj map[string]any, steps []string, shape kccMetadataShape) {
	field, each := strings.CutSuffix(steps[0], eachListItem)
	if len(steps) == 1 {
		switch shape {
		case kccShapeMap:
			obj[field] = map[string]any{"startup-script": plantedNodeMetadata, "team-token": plantedNodeMetadata}
		case kccShapePairs:
			obj[field] = []any{
				map[string]any{fieldKey: "startup-script", fieldValue: plantedNodeMetadata},
				map[string]any{fieldKey: "team-token", fieldValue: plantedNodeMetadata},
			}
		case kccShapeString:
			obj[field] = plantedNodeMetadata
		case kccShapeStrings:
			obj[field] = []any{plantedNodeMetadata, plantedNodeMetadata}
		}
		return
	}
	if each {
		items := []any{}
		for range 2 {
			item := map[string]any{"other": keptValue}
			plantKCCPath(item, steps[1:], shape)
			items = append(items, item)
		}
		obj[field] = append(items, nil)
		return
	}
	child, _ := obj[field].(map[string]any)
	if child == nil {
		child = map[string]any{"other": keptValue}
		obj[field] = child
	}
	plantKCCPath(child, steps[1:], shape)
}

// plantedKCCObject is an object of k with every path planted, a kept field beside each, and an
// annotation holding a copy.
func plantedKCCObject(k *kccMetadataKind, withKind bool) map[string]any {
	obj := map[string]any{
		fieldMetadata: map[string]any{
			fieldName: "o",
			fieldAnnotations: map[string]any{
				"kubectl.kubernetes.io/last-applied-configuration": plantedNodeMetadata,
				"cnrm.cloud.google.com/project-id":                 "p",
			},
		},
		"spec": map[string]any{"other": keptValue},
	}
	if withKind {
		obj[fieldAPIVersion], obj[fieldKind] = k.group+"/v1beta1", k.kind
	}
	for _, p := range k.paths {
		plantKCCPath(obj, strings.Split(p.path, "."), p.shape)
	}
	return obj
}

func TestKCCMetadataKindsRedactEveryPath(t *testing.T) {
	for i := range kccMetadataKinds {
		k := &kccMetadataKinds[i]
		t.Run(k.kind, func(t *testing.T) {
			before, _ := json.Marshal(plantedKCCObject(k, true))
			for name, obj := range map[string]map[string]any{
				"object": plantedKCCObject(k, true),
				// A typed list's items are redacted as the list's kind, named or not.
				"typed list": {fieldAPIVersion: k.group + "/v1beta1", fieldKind: k.kind + listKindSuffix,
					fieldItems: []any{plantedKCCObject(k, false), plantedKCCObject(k, true)}},
			} {
				if err := redactNodeMetadataObject(obj); err != nil {
					t.Fatalf("%s: %v", name, err)
				}
				out, _ := json.Marshal(obj)
				assertNoNodeMetadata(t, out)
				body := string(out)
				wants := []string{redactedNodeMetadataValue, redactedNodeMetadataAnnotationText, `"cnrm.cloud.google.com/project-id":"p"`}
				for _, p := range k.paths {
					if p.shape == kccShapeMap || p.shape == kccShapePairs {
						wants = append(wants, "startup-script") // a key, kept
					}
				}
				for _, want := range wants {
					if !strings.Contains(body, want) {
						t.Errorf("%s: %q missing: %s", name, want, body)
					}
				}
				copies := 1
				if name == "typed list" {
					copies = 2
				}
				if got, want := strings.Count(body, keptValue), copies*strings.Count(string(before), keptValue); got != want {
					t.Errorf("%s: %d kept values, want %d: %s", name, got, want, body)
				}
			}
			info := mustRequestInfo(t, http.MethodGet, "/apis/"+k.group+"/v1beta1/namespaces/infra/"+k.resource)
			if !isKCCNodeMetadataResource(info) {
				t.Errorf("%s/%s is not covered", k.group, k.resource)
			}
		})
	}
}

// wrongAtLeaf is a value of the wrong type for each shape.
var wrongAtLeaf = map[kccMetadataShape]any{
	kccShapeMap:     "startup-script=" + plantedNodeMetadata,
	kccShapePairs:   map[string]any{"startup-script": plantedNodeMetadata},
	kccShapeString:  []any{plantedNodeMetadata},
	kccShapeStrings: []any{plantedNodeMetadata, map[string]any{"script": plantedNodeMetadata}},
}

func TestKCCMetadataPathOfTheWrongTypeIsRefused(t *testing.T) {
	for i := range kccMetadataKinds {
		k := &kccMetadataKinds[i]
		for _, p := range k.paths {
			steps := strings.Split(p.path, ".")
			t.Run(k.kind+" "+p.path, func(t *testing.T) {
				// The value itself of the wrong type.
				obj := plantedKCCObject(k, true)
				node := obj
				for _, step := range steps[:len(steps)-1] {
					field, each := strings.CutSuffix(step, eachListItem)
					if each {
						node = node[field].([]any)[0].(map[string]any)
					} else {
						node = node[field].(map[string]any)
					}
				}
				node[steps[len(steps)-1]] = wrongAtLeaf[p.shape]
				if err := redactNodeMetadataObject(obj); err == nil {
					t.Error("the wrong type at the value was passed")
				}
				// Every step on the way of the wrong type.
				for depth := range len(steps) - 1 {
					obj := plantedKCCObject(k, true)
					node := obj
					for _, step := range steps[:depth] {
						field, each := strings.CutSuffix(step, eachListItem)
						if each {
							node = node[field].([]any)[0].(map[string]any)
						} else {
							node = node[field].(map[string]any)
						}
					}
					field, _ := strings.CutSuffix(steps[depth], eachListItem)
					node[field] = plantedNodeMetadata
					if err := redactNodeMetadataObject(obj); err == nil {
						t.Errorf("a string at %s was passed", strings.Join(steps[:depth+1], "."))
					}
				}
			})
		}
	}
}

func TestKCCMetadataPairsWithAnotherFieldAreRefused(t *testing.T) {
	obj := plantedKCCObject(kccMetadataByKind["compute.cnrm.cloud.google.com/ComputeInstance"], true)
	obj["spec"].(map[string]any)["metadata"] = []any{map[string]any{fieldKey: "k", "valueFrom": plantedNodeMetadata}}
	if err := redactNodeMetadataObject(obj); err == nil || !strings.Contains(err.Error(), "valueFrom") {
		t.Errorf("err = %v", err)
	}
}

// TestKCCMetadataAbsentLastFieldIsNothingToRedact: an object that leaves out a path's last field,
// under a parent that is there, passes with its other paths redacted.
func TestKCCMetadataAbsentLastFieldIsNothingToRedact(t *testing.T) {
	for i := range kccMetadataKinds {
		k := &kccMetadataKinds[i]
		for _, p := range k.paths {
			steps := strings.Split(p.path, ".")
			t.Run(k.kind+" "+p.path, func(t *testing.T) {
				obj := plantedKCCObject(k, true)
				parents := []map[string]any{obj}
				for _, step := range steps[:len(steps)-1] {
					field, each := strings.CutSuffix(step, eachListItem)
					var next []map[string]any
					for _, parent := range parents {
						if each {
							for _, it := range parent[field].([]any) {
								if item, ok := it.(map[string]any); ok {
									next = append(next, item)
								}
							}
						} else {
							next = append(next, parent[field].(map[string]any))
						}
					}
					parents = next
				}
				for _, parent := range parents {
					delete(parent, steps[len(steps)-1])
				}
				if err := redactNodeMetadataObject(obj); err != nil {
					t.Fatalf("err = %v", err)
				}
				out, _ := json.Marshal(obj)
				if len(k.paths) > 1 {
					assertNoNodeMetadata(t, out)
				}
			})
		}
	}
}

func TestKCCMetadataPairsAreJudgedItemByItem(t *testing.T) {
	k := kccMetadataByKind["compute.cnrm.cloud.google.com/ComputeInstance"]
	for _, value := range []any{nil, map[string]any{"v": plantedNodeMetadata}, []any{plantedNodeMetadata}} {
		obj := plantedKCCObject(k, true)
		obj["spec"].(map[string]any)["metadata"] = []any{map[string]any{fieldKey: "k", fieldValue: value}}
		if err := redactNodeMetadataObject(obj); err != nil {
			t.Fatalf("value %v: err = %v", value, err)
		}
		out, _ := json.Marshal(obj)
		assertNoNodeMetadata(t, out)
		if !strings.Contains(string(out), `{"key":"k","value":"`+redactedNodeMetadataValue+`"}`) {
			t.Errorf("value %v was not replaced: %s", value, out)
		}
	}
	obj := plantedKCCObject(k, true)
	obj["spec"].(map[string]any)["metadata"] = []any{map[string]any{fieldKey: "k", fieldValue: plantedNodeMetadata}, nil}
	if err := redactNodeMetadataObject(obj); err == nil {
		t.Error("a null pair passed")
	}
}

// TestKCCMetadataKindsMatchTheReviewedSweep holds kccMetadataKinds to the review of the Config
// Connector CRDs recorded in testdata/kcc-instance-metadata.json (its kcc_commit names the
// commit read). To review a newer Config Connector, run hack/kcc-instance-metadata-sweep.py on a
// checkout of it with --check against that file, judge each new hit, and update both.
func TestKCCMetadataKindsMatchTheReviewedSweep(t *testing.T) {
	raw, err := os.ReadFile("testdata/kcc-instance-metadata.json")
	if err != nil {
		t.Fatal(err)
	}
	var sweep struct {
		KCCCommit string `json:"kcc_commit"`
		Kinds     []struct {
			Group, Kind, Resource string
			Paths                 []struct{ Path, Shape string }
		}
	}
	if err := json.Unmarshal(raw, &sweep); err != nil {
		t.Fatal(err)
	}
	if len(sweep.KCCCommit) != 40 {
		t.Errorf("kcc_commit %q is not a commit", sweep.KCCCommit)
	}
	var reviewed, table []string
	for _, k := range sweep.Kinds {
		for _, p := range k.Paths {
			reviewed = append(reviewed, strings.Join([]string{k.Group, k.Resource, k.Kind, p.Path, p.Shape}, " "))
		}
	}
	resources, kinds := map[string]bool{}, map[string]bool{}
	for _, k := range kccMetadataKinds {
		if resources[k.group+"/"+k.resource] || kinds[k.group+"/"+k.kind] {
			t.Errorf("%s/%s is in the table twice", k.group, k.kind)
		}
		resources[k.group+"/"+k.resource], kinds[k.group+"/"+k.kind] = true, true
		for _, p := range k.paths {
			if strings.HasSuffix(p.path, eachListItem) {
				t.Errorf("%s: %s ends in a list, not a value", k.kind, p.path)
			}
			table = append(table, strings.Join([]string{k.group, k.resource, k.kind, p.path, string(p.shape)}, " "))
		}
	}
	sort.Strings(reviewed)
	sort.Strings(table)
	if strings.Join(reviewed, "\n") != strings.Join(table, "\n") {
		t.Errorf("the table and the reviewed sweep differ\ntable:\n%s\nreviewed:\n%s", strings.Join(table, "\n"), strings.Join(reviewed, "\n"))
	}
}

func TestKCCTableRowsAreCountedAgainstTheColumns(t *testing.T) {
	columns := `"columnDefinitions":[{"name":"Name"},{"name":"Age"},{"name":"Ready"},{"name":"Status"},{"name":"Status Age"}]`
	row := func(cells int) string {
		c := make([]string, cells)
		for i := range c {
			c[i] = `"x"`
		}
		return `{"cells":[` + strings.Join(c, ",") + `]}`
	}
	table := func(defs string, cells int) map[string]any {
		obj, err := parseJSONObject([]byte(`{"apiVersion":"meta.k8s.io/v1","kind":"Table",` + defs + `"rows":[` + row(cells) + `]}`))
		if err != nil {
			t.Fatal(err)
		}
		return obj
	}
	if err := redactNodeMetadataObject(table(columns+",", 5)); err != nil {
		t.Errorf("a row with a cell per column was refused: %v", err)
	}
	if err := redactNodeMetadataObject(table(columns+",", 6)); err == nil {
		t.Error("a row with a cell past the columns was passed")
	}
	// Rows and cells of the wrong type are refused, not passed uncounted.
	for name, rows := range map[string]string{
		"rows not an array":   `"rows":{"cells":["x"]}`,
		"a row not an object": `"rows":["x"]`,
		"cells an object":     `"rows":[{"cells":{"a":"x","b":"x"}}]`,
		"cells a string":      `"rows":[{"cells":"x"}]`,
		"cells missing":       `"rows":[{"object":{}}]`,
	} {
		obj, err := parseJSONObject([]byte(`{"apiVersion":"meta.k8s.io/v1","kind":"Table",` + columns + `,` + rows + `}`))
		if err != nil {
			t.Fatal(err)
		}
		if err := redactNodeMetadataObject(obj); err == nil {
			t.Errorf("%s: passed", name)
		}
	}
	// In a watch the later events' rows are counted against the columns the first one sent.
	stream := &nodeMetadataStream{}
	if err := stream.redactInStream(table(columns+",", 5)); err != nil {
		t.Fatal(err)
	}
	if err := stream.redactInStream(table("", 5)); err != nil {
		t.Errorf("a later event's row with a cell per column was refused: %v", err)
	}
	if err := stream.redactInStream(table("", 6)); err == nil {
		t.Error("a later event's row with a cell past the columns was passed")
	}
}

func TestHandlerRedactsConfigConnectorComputeInstances(t *testing.T) {
	const instancePath = "/clusters/in-cluster/apis/compute.cnrm.cloud.google.com/v1beta1/namespaces/infra/computeinstances/vm"
	body, _ := json.Marshal(plantedKCCObject(kccMetadataByKind["compute.cnrm.cloud.google.com/ComputeInstance"], true))

	upstream := &recordingTransport{response: func(*http.Request) *http.Response { return jsonResponse(body, nil) }}
	h, _ := newTestHandler(t, Config{Upstream: upstream})
	rec := serve(h, httptest.NewRequest(http.MethodGet, instancePath, nil))
	if rec.Code != http.StatusOK {
		t.Fatalf("code = %d: %s", rec.Code, rec.Body.String())
	}
	assertNoNodeMetadata(t, rec.Body.Bytes())
	if !strings.Contains(rec.Body.String(), `"key":"startup-script"`) {
		t.Errorf("a key was lost: %s", rec.Body.String())
	}

	called := false
	upstream = &recordingTransport{response: func(*http.Request) *http.Response {
		called = true
		return jsonResponse(body, nil)
	}}
	h, _ = newTestHandler(t, Config{Upstream: upstream, Policy: Policy{Mode: ModeReadWrite, RedactSecrets: true}})
	req := httptest.NewRequest(http.MethodPatch, instancePath, strings.NewReader(`{}`))
	req.Header.Set(headerContentType, "application/merge-patch+json")
	rec = serve(h, req)
	if rec.Code != http.StatusForbidden || called {
		t.Errorf("patch: code %d, upstream called %v: %s", rec.Code, called, rec.Body.String())
	}
	assertNoNodeMetadata(t, rec.Body.Bytes())

	// The one write the install's mode admits on these kinds, a dry-run create, comes back redacted.
	upstream = &recordingTransport{response: func(*http.Request) *http.Response { return jsonResponse(body, nil) }}
	h, _ = newTestHandler(t, Config{Upstream: upstream, Policy: Policy{Mode: ModeReadOnlyWithDryRun, RedactSecrets: true}})
	req = httptest.NewRequest(http.MethodPost, strings.TrimSuffix(instancePath, "/vm")+"?dryRun=All", strings.NewReader(string(body)))
	req.Header.Set(headerContentType, contentTypeJSON)
	rec = serve(h, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("dry-run create: code %d: %s", rec.Code, rec.Body.String())
	}
	assertNoNodeMetadata(t, rec.Body.Bytes())
}

// TestKCCStringsShapeIsJudged holds the strings shape (review of #9623): a value
// that isn't a list is an error, and a list it replaced reports that it did.
func TestKCCStringsShapeIsJudged(t *testing.T) {
	const field = "prologBashScripts"
	for _, value := range []any{"echo planted", map[string]any{"a": "echo planted"}, []any{"ok", 1}} {
		node := map[string]any{field: value}
		if _, err := redactKCCValue(node, field, value, kccShapeStrings, field); err == nil {
			t.Errorf("redactKCCValue(%v) passed a value of the wrong shape", value)
		}
	}
	items := []any{"echo planted", "echo two"}
	node := map[string]any{field: items}
	replaced, err := redactKCCValue(node, field, items, kccShapeStrings, field)
	if err != nil || !replaced {
		t.Fatalf("redactKCCValue(list) = %v, %v; want true, nil", replaced, err)
	}
	for i, it := range items {
		if it != redactedNodeMetadataValue {
			t.Errorf("item %d = %v, want %q", i, it, redactedNodeMetadataValue)
		}
	}
	empty := []any{}
	if replaced, err := redactKCCValue(map[string]any{field: empty}, field, empty, kccShapeStrings, field); err != nil || replaced {
		t.Errorf("redactKCCValue(empty) = %v, %v; want false, nil", replaced, err)
	}
}
