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

// Command crd-trim drops the descriptions controller-gen copies into a CRD
// from Kubernetes' own types, and keeps every description on kube-agents'
// fields.
//
// A spec field typed as corev1.Volume, corev1.Container or corev1.Affinity
// makes controller-gen inline that type's whole schema, with the upstream
// doc comment of every nested field as its description. In the PlatformAgent
// CRD that copied text was most of the descriptions, and the CRD is most of
// the Helm release record, which Kubernetes refuses past 1 MiB (#8800). The
// text is the same that `kubectl explain pod.spec.volumes` shows, so the
// nested descriptions go and the field's own description stays.
//
// Which fields hold another package's type is the field model
// scripts/gen_crd_docs.go prints (its rows' "external" flag), read on stdin:
//
//	(cd .. && GOTOOLCHAIN=local go run scripts/gen_crd_docs.go -dir k8s-operator/api/v1alpha1 -kinds $(CRD_TRIM_KINDS)) \
//	  | go run ./cmd/crd-trim -dir config/crd/bases
//
// `make manifests` runs it so, between controller-gen and prettier, over the
// kinds in the Makefile's CRD_TRIM_KINDS; kinds_test.go holds that list to the
// docs site's. A model row whose path the CRD does not have fails the run.
package main

import (
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strings"

	"sigs.k8s.io/yaml"
)

const (
	// controller-gen opens every CRD file with a document separator, which
	// yaml.Marshal does not write.
	documentStart = "---\n"

	pathSeparator  = "."
	listItemSuffix = "[]"
	mapValueSuffix = "{}"

	keyDescription          = "description"
	keyProperties           = "properties"
	keyItems                = "items"
	keyAdditionalProperties = "additionalProperties"
	keyPatternProperties    = "patternProperties"
	keyNot                  = "not"
	keyAllOf                = "allOf"
	keyAnyOf                = "anyOf"
	keyOneOf                = "oneOf"

	// The model's two trees and the schema property each is under.
	treeSpec   = "spec"
	treeStatus = "status"

	// CRD files are generated output under git; owner-only write is enough.
	crdFileMode = 0o600
)

// model is the part of gen_crd_docs.go's output this command reads.
type model struct {
	Kinds []struct {
		Kind   string     `json:"kind"`
		Spec   []modelRow `json:"spec"`
		Status []modelRow `json:"status"`
	} `json:"kinds"`
}

type modelRow struct {
	Path     string `json:"path"`
	External bool   `json:"external"`
}

func main() {
	dir := flag.String("dir", "", "directory of controller-gen CRD files to trim in place")
	flag.Parse()
	if *dir == "" {
		fmt.Fprintln(os.Stderr, "crd-trim: -dir is required")
		os.Exit(2)
	}
	if err := run(os.Stdin, filepath.Clean(*dir)); err != nil {
		fmt.Fprintln(os.Stderr, "crd-trim:", err)
		os.Exit(1)
	}
}

func run(in io.Reader, dir string) error {
	var m model
	if err := json.NewDecoder(in).Decode(&m); err != nil {
		return fmt.Errorf("reading the field model on stdin: %w", err)
	}
	if len(m.Kinds) == 0 {
		return errors.New("the field model on stdin names no kinds")
	}
	files, err := filepath.Glob(filepath.Join(dir, "*.yaml"))
	if err != nil {
		return err
	}
	for _, k := range m.Kinds {
		path, crd, err := findCRD(files, k.Kind)
		if err != nil {
			return err
		}
		root, err := schemaRoot(crd)
		if err != nil {
			return fmt.Errorf("%s: %w", path, err)
		}
		for _, tree := range []struct {
			name string
			rows []modelRow
		}{{treeSpec, k.Spec}, {treeStatus, k.Status}} {
			for _, row := range tree.rows {
				if !row.External {
					continue
				}
				node, err := lookup(root, tree.name+pathSeparator+row.Path)
				if err != nil {
					return fmt.Errorf("%s: %s: %w", path, k.Kind, err)
				}
				trimBelow(node)
			}
		}
		out, err := yaml.Marshal(crd)
		if err != nil {
			return fmt.Errorf("%s: %w", path, err)
		}
		if err := os.WriteFile(path, append([]byte(documentStart), out...), crdFileMode); err != nil {
			return err
		}
	}
	return nil
}

// findCRD returns the file among files whose CRD serves kind, parsed.
func findCRD(files []string, kind string) (string, map[string]any, error) {
	for _, path := range files {
		data, err := os.ReadFile(filepath.Clean(path))
		if err != nil {
			return "", nil, err
		}
		var crd map[string]any
		if err := yaml.Unmarshal(data, &crd); err != nil {
			return "", nil, fmt.Errorf("%s: %w", path, err)
		}
		if names, ok := dig(crd, "spec", "names"); ok && names["kind"] == kind {
			return path, crd, nil
		}
	}
	return "", nil, fmt.Errorf("no CRD file serves kind %s", kind)
}

// schemaRoot returns the properties of the CRD's one served version.
func schemaRoot(crd map[string]any) (map[string]any, error) {
	spec, _ := dig(crd, "spec")
	versions, _ := spec["versions"].([]any)
	if len(versions) != 1 {
		return nil, fmt.Errorf("want one version, the CRD has %d", len(versions))
	}
	version, _ := versions[0].(map[string]any)
	root, ok := dig(version, "schema", "openAPIV3Schema")
	if !ok {
		return nil, errors.New("the version has no openAPIV3Schema")
	}
	return root, nil
}

// lookup walks a model path ("deployment.storages[].accessModes") down the
// schema: each name is a property, each "[]" the list's items and each "{}"
// the map's values.
func lookup(node map[string]any, path string) (map[string]any, error) {
	for _, segment := range strings.Split(path, pathSeparator) {
		name := strings.TrimRight(segment, "[]{}")
		props, _ := node[keyProperties].(map[string]any)
		next, ok := props[name].(map[string]any)
		if !ok {
			return nil, fmt.Errorf("the model's field %q is not in the CRD schema", path)
		}
		node = next
		for suffix := segment[len(name):]; suffix != ""; suffix = suffix[len(listItemSuffix):] {
			key := keyItems
			if strings.HasPrefix(suffix, mapValueSuffix) {
				key = keyAdditionalProperties
			} else if !strings.HasPrefix(suffix, listItemSuffix) {
				return nil, fmt.Errorf("the model's field %q has a suffix this command does not read", path)
			}
			if node, ok = node[key].(map[string]any); !ok {
				return nil, fmt.Errorf("the model's field %q has no %s in the CRD schema", path, key)
			}
		}
	}
	return node, nil
}

// trimBelow removes every description in the schemas under node and keeps
// node's own.
func trimBelow(node map[string]any) {
	forEachChildSchema(node, stripDescriptions)
}

func stripDescriptions(schema map[string]any) {
	if _, ok := schema[keyDescription].(string); ok {
		delete(schema, keyDescription)
	}
	forEachChildSchema(schema, stripDescriptions)
}

// forEachChildSchema calls fn on each schema nested directly in schema. Only
// schema positions are walked: a default, an example or an enum value is
// data, and a "description" key inside one is the user's, not the schema's.
func forEachChildSchema(schema map[string]any, fn func(map[string]any)) {
	for _, key := range []string{keyProperties, keyPatternProperties} {
		if props, ok := schema[key].(map[string]any); ok {
			for _, child := range props {
				if c, ok := child.(map[string]any); ok {
					fn(c)
				}
			}
		}
	}
	for _, key := range []string{keyItems, keyAdditionalProperties, keyNot} {
		if c, ok := schema[key].(map[string]any); ok {
			fn(c)
		}
	}
	for _, key := range []string{keyAllOf, keyAnyOf, keyOneOf} {
		if list, ok := schema[key].([]any); ok {
			for _, child := range list {
				if c, ok := child.(map[string]any); ok {
					fn(c)
				}
			}
		}
	}
}

// dig follows keys through nested maps.
func dig(m map[string]any, keys ...string) (map[string]any, bool) {
	for _, k := range keys {
		next, ok := m[k].(map[string]any)
		if !ok {
			return nil, false
		}
		m = next
	}
	return m, true
}
