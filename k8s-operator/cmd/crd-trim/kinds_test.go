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
	"regexp"
	"sort"
	"strings"
	"testing"
)

// The field pages' shared intro (CRD_INTRO in scripts/generate_docs.py) tells
// the reader the CRD has no text inside an upstream type, so every kind with a
// field page must be one `make manifests` trims, and the other way round.
var (
	makefileTrimKinds = regexp.MustCompile(`(?m)^CRD_TRIM_KINDS := (.+)$`)
	docsKindsBlock    = regexp.MustCompile(`(?s)\nCRD_KINDS: dict\[str, Path\] = \{\n(.*?)\n\}`)
	docsKindKey       = regexp.MustCompile(`(?m)^\s+"([A-Za-z]+)":`)
)

func TestTheTrimmedKindsAreTheKindsWithFieldPages(t *testing.T) {
	makefile, err := os.ReadFile("../../Makefile")
	if err != nil {
		t.Fatal(err)
	}
	m := makefileTrimKinds.FindSubmatch(makefile)
	if m == nil {
		t.Fatal("no CRD_TRIM_KINDS line in k8s-operator/Makefile")
	}
	trimmed := strings.Split(strings.TrimSpace(string(m[1])), ",")

	docs, err := os.ReadFile("../../../scripts/generate_docs.py")
	if err != nil {
		t.Fatal(err)
	}
	block := docsKindsBlock.FindSubmatch(docs)
	if block == nil {
		t.Fatal("no CRD_KINDS dict in scripts/generate_docs.py")
	}
	var paged []string
	for _, k := range docsKindKey.FindAllSubmatch(block[1], -1) {
		paged = append(paged, string(k[1]))
	}

	sort.Strings(trimmed)
	sort.Strings(paged)
	if strings.Join(trimmed, ",") != strings.Join(paged, ",") {
		t.Errorf("CRD_TRIM_KINDS in k8s-operator/Makefile is %v, but scripts/generate_docs.py's CRD_KINDS is %v; keep them the same", trimmed, paged)
	}
}
