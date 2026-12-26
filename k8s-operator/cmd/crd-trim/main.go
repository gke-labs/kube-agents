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

// Command crd-trim shrinks CRD schemas in place after controller-gen so they
// and the Helm release record stay under Kubernetes' size limits (#8800):
//
//  1. It drops every description controller-gen copies into a CRD from
//     Kubernetes' own types (corev1.Volume, corev1.Container, corev1.Affinity
//     and the like). The text is the same that `kubectl explain
//     pod.spec.volumes` shows, so the nested descriptions go and the field's
//     own description stays.
//  2. It compacts every remaining description in the schema to its opening
//     sentence (capped at maxSummaryRunes runes on a word boundary) plus the
//     opening sentence of any later paragraph opening with "Deprecated:" (also
//     capped at maxSummaryRunes runes). The docs site's field pages read Go AST
//     directly (scripts/gen_crd_docs.go), so trimming the CRD YAML keeps those
//     pages complete while cutting multi-paragraph essays out of the stored CRD
//     and Helm release Secret.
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
	"unicode"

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

	// maxSummaryRunes caps any single kept sentence or deprecation paragraph in
	// Unicode runes so a run-on comment cannot grow the stored CRD unboundedly.
	maxSummaryRunes = 256
	// minWordBreakDivisor keeps word-boundary truncation from collapsing a
	// summary shorter than half the budget when a single token is very long.
	minWordBreakDivisor = 2
	summaryEllipsis     = "..."
	ellipsisTrimCutset  = " ,;:-"

	// A later paragraph opening this way is operative for a reader running
	// `kubectl explain`, matching scripts/gen_crd_docs.go's rule.
	deprecatedParagraphPrefix = "Deprecated:"
	paragraphSeparator        = "\n\n"
	spaceSeparator            = " "
	lineSeparator             = "\n"
	carriageReturn            = "\r"
	colonSuffix               = ":"
	periodSuffix              = "."

	backtickRune            = '`'
	openParenRune           = '('
	closeParenRune          = ')'
	dotRune                 = '.'
	sentenceEndRunes        = ".!?"
	sentenceTrailingClosers = "\"')`]}"
)

// abbreviations lists lowercase dot-terminated tokens that do not end a
// sentence when followed by whitespace.
var abbreviations = map[string]struct{}{
	"approx": {},
	"cf":     {},
	"e.g":    {},
	"i.e":    {},
	"vs":     {},
}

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
		compactDescriptions(root)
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

// compactDescriptions shortens every remaining description in schema (and its
// child schemas) to its opening sentence plus any Deprecated: paragraph.
func compactDescriptions(schema map[string]any) {
	if desc, ok := schema[keyDescription].(string); ok {
		schema[keyDescription] = compactDescription(desc)
	}
	forEachChildSchema(schema, compactDescriptions)
}

// compactDescription reduces a CRD field description to its opening sentence
// (capped at maxSummaryRunes) plus the opening sentence of any later paragraph
// opening with "Deprecated:" (each capped at maxSummaryRunes).
func compactDescription(text string) string {
	paragraphs := splitParagraphs(text)
	if len(paragraphs) == 0 {
		return ""
	}
	kept := []string{summarizeParagraph(paragraphs[0])}
	for _, p := range paragraphs[1:] {
		if strings.HasPrefix(p, deprecatedParagraphPrefix) {
			kept = append(kept, summarizeParagraph(p))
		}
	}
	return strings.Join(kept, paragraphSeparator)
}

func summarizeParagraph(paragraph string) string {
	summary := firstSentence(paragraph)
	if strings.HasSuffix(summary, colonSuffix) {
		summary = strings.TrimSuffix(summary, colonSuffix) + periodSuffix
	}
	return capAtWordBoundary(summary, maxSummaryRunes)
}

// splitParagraphs breaks text at blank lines and collapses internal whitespace
// within each paragraph to single spaces.
func splitParagraphs(text string) []string {
	normalized := strings.ReplaceAll(text, carriageReturn, "")
	var paragraphs []string
	var current []string
	flush := func() {
		if len(current) > 0 {
			paragraphs = append(paragraphs, strings.Join(current, spaceSeparator))
			current = nil
		}
	}
	for _, line := range strings.Split(normalized, lineSeparator) {
		fields := strings.Fields(line)
		if len(fields) == 0 {
			flush()
			continue
		}
		current = append(current, fields...)
	}
	flush()
	return paragraphs
}

// firstSentence returns the opening sentence of a single whitespace-normalized
// paragraph, ignoring periods inside backticks, inside parentheses, inside
// dotted tokens (no following whitespace), and after known abbreviations.
func firstSentence(paragraph string) string {
	runes := []rune(paragraph)
	inBackticks := false
	parenDepth := 0
	for i := 0; i < len(runes); i++ {
		r := runes[i]
		if r == backtickRune {
			inBackticks = !inBackticks
			continue
		}
		if inBackticks {
			continue
		}
		switch r {
		case openParenRune:
			parenDepth++
			continue
		case closeParenRune:
			if parenDepth > 0 {
				parenDepth--
			}
			continue
		}
		if parenDepth != 0 || !strings.ContainsRune(sentenceEndRunes, r) {
			continue
		}
		if r == dotRune && endsWithAbbreviation(runes[:i]) {
			continue
		}
		end := i + 1
		for end < len(runes) && strings.ContainsRune(sentenceTrailingClosers, runes[end]) {
			end++
		}
		if end == len(runes) || unicode.IsSpace(runes[end]) {
			return strings.TrimSpace(string(runes[:end]))
		}
	}
	return paragraph
}

func endsWithAbbreviation(beforeDot []rune) bool {
	end := len(beforeDot)
	start := end
	for start > 0 && (unicode.IsLetter(beforeDot[start-1]) || beforeDot[start-1] == dotRune) {
		start--
	}
	if start == end {
		return false
	}
	_, ok := abbreviations[strings.ToLower(string(beforeDot[start:end]))]
	return ok
}

// capAtWordBoundary truncates s to at most maxRunes Unicode runes, backing up
// to a word boundary when doing so keeps at least half the budget.
func capAtWordBoundary(s string, maxRunes int) string {
	runes := []rune(s)
	if len(runes) <= maxRunes {
		return s
	}
	ellipsis := []rune(summaryEllipsis)
	if maxRunes <= len(ellipsis) {
		return string(ellipsis[:maxRunes])
	}
	limit := maxRunes - len(ellipsis)
	cut := runes[:limit]
	if !unicode.IsSpace(runes[limit]) {
		minBreak := limit / minWordBreakDivisor
		for i := limit - 1; i >= minBreak; i-- {
			if unicode.IsSpace(cut[i]) {
				cut = cut[:i]
				break
			}
		}
	}
	trimmed := strings.TrimRight(string(cut), ellipsisTrimCutset)
	if trimmed == "" {
		trimmed = string(runes[:limit])
	}
	return trimmed + summaryEllipsis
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
