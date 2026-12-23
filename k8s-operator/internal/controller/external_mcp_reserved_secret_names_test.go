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

package controller

import (
	"go/ast"
	"go/parser"
	"go/token"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"sort"
	"strconv"
	"strings"
	"testing"

	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// operatorSecretWriters names, for each function of this package that makes a
// Secret object with a name, the name forms of
// agentv1alpha1.OperatorSecretNameForms that it writes, deletes or reads by
// that object. TestEachSecretObjectOfTheOperatorHasANameFormOfTheList reads
// the source of the package and fails for a function that is not here: a
// Secret that the operator starts to write gets its name form in the list of
// the API package first, and its function here. A function with more than
// one form gets the name as a parameter: the test holds the count of its
// calls equal to the count of its forms, so a new caller fails it too.
var operatorSecretWriters = map[string][]string{
	"ensureA2ACredsSecret":               {"<name>-a2a-nats-creds"},
	"buildA2ANATSConfigSecret":           {"<name>-a2a-nats-config"},
	"ensureA2ACalloutKeysSecret":         {"<name>-a2a-callout-keys"},
	"writeA2ATLSSecret":                  {"<name>-a2a-nats-tls", "<name>-a2a-nats-ca"},
	"ensureA2AClusterKeySecret":          {"<name>-a2a-task-signing-key", "<name>-a2a-session-signing-key", "<name>-a2a-cap-signing-key"},
	"ensureInferenceKey":                 {"<name>-inference-key-<class>"},
	"writeCallerKeysMap":                 {"litellm-caller-keys"},
	"ensureA2AMCPToken":                  {"<name>-a2a-mcp-token"},
	"a2aMCPObjects":                      {"<name>-a2a-mcp-token"},
	"ensureA2AInjectTokenSecret":         {"<name>-a2a-inject"},
	"a2aInjectObjects":                   {"<name>-a2a-inject"},
	"ensureA2ADoorTokenSecret":           {"<name>-a2a-door"},
	"a2aDoorObjects":                     {"<name>-a2a-door"},
	"ensureKubeProxyTLSSecret":           {"<name>-kube-proxy-tls"},
	"ensureCredentialProxyControlSecret": {"<name>-credential-proxy-control"},
	"ensureProfileIdentitiesSecret":      {"<name>-profile-identities"},
	"ensureBusRunSecret":                 {"<name>-bus-run-<run>"},
	"cleanupBusMigration":                {"<name>-bus-run-<run>"},
	"writeReportSeedGrant":               {"<name>-report-seed-grant"},
}

// operatorSecretWritersElsewhere are name forms of the list whose Secret the
// operator writes from another package, with the function that writes it:
// that package's tests hold its name to the form
// (cronmigrate's TestTheOriginalsSecretIsAnOperatorSecretName).
var operatorSecretWritersElsewhere = map[string]string{
	"<name>-hermes-cron-originals-<profilehash>": "cronmigrate.clientCreator.KeepOriginal",
}

// The rule of an external MCP server's credentialsRef and the rule of the
// volume refusals are in the API package, with the one list of the name forms
// (agentv1alpha1.OperatorSecretNameForms). The names of the Secrets are built
// here. This test walks the name function of each form and holds that the
// name has that form and no other, and that the rule of credentialsRef
// refuses it, for an agent of any name, also a name so long that the run
// Secret's name ends in a hash. A form of the list with no name function
// here fails it, and so does a name function whose form is not in the list.
func TestTheCredentialsRefRuleRefusesTheSecretNamesTheOperatorBuilds(t *testing.T) {
	forms := agentv1alpha1.OperatorSecretNameForms()
	for _, agentName := range []string{"test-agent", "a", strings.Repeat("a", 60)} {
		agent := &agentv1alpha1.PlatformAgent{ObjectMeta: metav1.ObjectMeta{Name: agentName, Namespace: "default"}}
		names := map[string]string{
			"<name>-a2a-nats-creds":                      a2aCredsSecretName(agent),
			"<name>-a2a-nats-config":                     a2aNATSConfigSecretName(agent),
			"<name>-a2a-callout-keys":                    a2aCalloutKeysName(agent),
			"<name>-a2a-nats-tls":                        agentv1alpha1.A2ANATSTLSSecretName(agentName),
			"<name>-a2a-nats-ca":                         agentv1alpha1.A2ANATSCASecretName(agentName),
			"<name>-a2a-task-signing-key":                a2aTaskSigningKeyName(agent),
			"<name>-a2a-session-signing-key":             a2aSessionSigningKeyName(agent),
			"<name>-a2a-cap-signing-key":                 a2aCapSigningKeyName(agent),
			"<name>-inference-key-<class>":               inferenceKeySecretName(agent, "agent"),
			"litellm-caller-keys":                        callerKeysSecretName,
			"<name>-a2a-mcp-token":                       a2aMCPAccessName(agent),
			"<name>-a2a-inject":                          a2aInjectName(agent),
			"<name>-a2a-door":                            a2aDoorName(agent),
			"<name>-kube-proxy-tls":                      kubeProxyTLSSecretName(agent),
			"<name>-credential-proxy-control":            credentialProxyControlSecretName(agent),
			"<name>-profile-identities":                  profileIdentitiesSecretName(agent),
			"<name>-report-seed-grant":                   reportSeedGrantName(agent),
			"<name>-bus-run-<run>":                       busMigrationRunSecret(agent, "20261207t0101"),
			"<name>-hermes-cron-originals-<profilehash>": agentv1alpha1.HermesCronOriginalsSecretName(agentName, "ops"),
		}
		for _, form := range forms {
			name, ok := names[form.Form]
			if !ok {
				t.Errorf("the form %q of the list has no name function in this test", form.Form)
				continue
			}
			for _, other := range forms {
				if other.Matches(name) != (other.Form == form.Form) {
					t.Errorf("agent %q: %q, built for the form %q: Matches of the form %q is %v", agentName, name, form.Form, other.Form, other.Matches(name))
				}
			}
			if !agentv1alpha1.IsExternalMCPReservedSecretName(name) {
				t.Errorf("agent %q: %q is not refused as a credentialsRef", agentName, name)
			}
		}
		for written := range names {
			if !slices.ContainsFunc(forms, func(f agentv1alpha1.OperatorSecretNameForm) bool { return f.Form == written }) {
				t.Errorf("the name function for %q has no form in the list", written)
			}
		}
	}
}

// secretLiteralTypeDepth is how many type declarations of the package
// secretLiteralSetsObjectMeta follows from one name to the next.
const secretLiteralTypeDepth = 8

// secretLiteralSetsObjectMeta says if lit, a composite literal of the type
// typ, holds a corev1.Secret that sets ObjectMeta: lit itself, or an element
// of lit whose type the code leaves out (an element, a key or a value of a
// slice, an array or a map; also through a pointer). declared has the type
// declarations of the package by name.
func secretLiteralSetsObjectMeta(typ ast.Expr, lit *ast.CompositeLit, declared map[string]ast.Expr, depth int) bool {
	// untyped reads an element of lit that is a literal with no type of its
	// own: it has the type elem.
	untyped := func(elem ast.Expr, n ast.Expr) bool {
		inner, ok := n.(*ast.CompositeLit)
		return ok && inner.Type == nil && secretLiteralSetsObjectMeta(elem, inner, declared, depth)
	}
	switch typ := typ.(type) {
	case *ast.ParenExpr:
		return secretLiteralSetsObjectMeta(typ.X, lit, declared, depth)
	case *ast.StarExpr:
		return secretLiteralSetsObjectMeta(typ.X, lit, declared, depth)
	case *ast.Ident:
		next, ok := declared[typ.Name]
		return ok && depth < secretLiteralTypeDepth && secretLiteralSetsObjectMeta(next, lit, declared, depth+1)
	case *ast.SelectorExpr:
		if pkg, ok := typ.X.(*ast.Ident); !ok || pkg.Name != "corev1" || typ.Sel.Name != "Secret" {
			return false
		}
		for _, elt := range lit.Elts {
			if kv, ok := elt.(*ast.KeyValueExpr); ok {
				if key, ok := kv.Key.(*ast.Ident); ok && key.Name == "ObjectMeta" {
					return true
				}
			}
		}
	case *ast.ArrayType:
		for _, elt := range lit.Elts {
			if kv, ok := elt.(*ast.KeyValueExpr); ok {
				elt = kv.Value
			}
			if untyped(typ.Elt, elt) {
				return true
			}
		}
	case *ast.MapType:
		for _, elt := range lit.Elts {
			if kv, ok := elt.(*ast.KeyValueExpr); ok && (untyped(typ.Key, kv.Key) || untyped(typ.Value, kv.Value)) {
				return true
			}
		}
	}
	return false
}

// secretObjectOwners reads files, the parsed source of one package, and gives
// the owner of each Secret object with a name (the function that holds the
// literal, or a text for a declaration outside a function, with the name of
// the file from names) and the count of the calls of each function name.
func secretObjectOwners(files []*ast.File, names []string) (found map[string]bool, calls map[string]int) {
	found, calls = map[string]bool{}, map[string]int{}
	declared := map[string]ast.Expr{}
	for _, file := range files {
		ast.Inspect(file, func(n ast.Node) bool {
			if spec, ok := n.(*ast.TypeSpec); ok {
				declared[spec.Name.Name] = spec.Type
			}
			return true
		})
	}
	// secretObjects marks owner for each Secret object with a name below n,
	// and counts each call of a function.
	secretObjects := func(owner string, n ast.Node) {
		ast.Inspect(n, func(n ast.Node) bool {
			switch n := n.(type) {
			case *ast.CallExpr:
				switch fun := n.Fun.(type) {
				case *ast.Ident:
					calls[fun.Name]++
				case *ast.SelectorExpr:
					calls[fun.Sel.Name]++
				}
			case *ast.CompositeLit:
				if n.Type != nil && secretLiteralSetsObjectMeta(n.Type, n, declared, 0) {
					found[owner] = true
				}
			}
			return true
		})
	}
	for i, file := range files {
		for _, decl := range file.Decls {
			if fn, ok := decl.(*ast.FuncDecl); ok {
				secretObjects(fn.Name.Name, fn)
				continue
			}
			secretObjects("a declaration outside a function in "+names[i], decl)
		}
	}
	return found, calls
}

// Each function of this package that makes a Secret object with a name is in
// operatorSecretWriters, with name forms of the list, and each form of the
// list has such a function. The test reads the source: a composite literal
// corev1.Secret that sets ObjectMeta, in a function or outside one, also
// where the code leaves the type out for an element of a slice, an array or
// a map. A Secret that the operator only reads by an empty object, or by an
// object key, has no such literal.
//
// What the test does not see: a second Secret object in a function that is
// in the table, a Secret whose name the code sets after an empty literal,
// and an element with no type in a literal of a slice or map type that
// another package declares. For the Secrets of a default render,
// TestEachSecretOfTheGoldenFilesHasANameFormOfTheList reads the names
// themselves.
func TestEachSecretObjectOfTheOperatorHasANameFormOfTheList(t *testing.T) {
	entries, err := os.ReadDir(".")
	if err != nil {
		t.Fatal(err)
	}
	fset := token.NewFileSet()
	var files []*ast.File
	var names []string
	for _, entry := range entries {
		if entry.IsDir() || !strings.HasSuffix(entry.Name(), ".go") || strings.HasSuffix(entry.Name(), "_test.go") {
			continue
		}
		file, err := parser.ParseFile(fset, entry.Name(), nil, parser.SkipObjectResolution)
		if err != nil {
			t.Fatal(err)
		}
		files = append(files, file)
		names = append(names, entry.Name())
	}
	found, calls := secretObjectOwners(files, names)
	if len(found) == 0 {
		t.Fatal("the source read found no Secret object: the test reads nothing")
	}

	forms := map[string]bool{}
	for _, form := range agentv1alpha1.OperatorSecretNameForms() {
		forms[form.Form] = false
	}
	var functions []string
	for fn := range found {
		functions = append(functions, fn)
	}
	sort.Strings(functions)
	for _, fn := range functions {
		written, ok := operatorSecretWriters[fn]
		if !ok {
			t.Errorf("the function %s makes a Secret object with a name and is not in operatorSecretWriters: put the name form into agentv1alpha1.OperatorSecretNameForms, build the name from it, and name the function here", fn)
			continue
		}
		for _, form := range written {
			if _, ok := forms[form]; !ok {
				t.Errorf("operatorSecretWriters[%s] names %q, which is no form of the list", fn, form)
				continue
			}
			forms[form] = true
		}
	}
	for fn, written := range operatorSecretWriters {
		if !found[fn] {
			t.Errorf("operatorSecretWriters names %s, and the source has no such function with a Secret object", fn)
		}
		// A function with more than one form writes the Secret of each caller.
		if len(written) > 1 && calls[fn] != len(written) {
			t.Errorf("%s has %d name forms in operatorSecretWriters and %d calls in the source: a new caller writes a Secret that needs its name form in the list and here", fn, len(written), calls[fn])
		}
	}
	for form := range operatorSecretWritersElsewhere {
		if _, ok := forms[form]; !ok {
			t.Errorf("operatorSecretWritersElsewhere names %q, which is no form of the list", form)
			continue
		}
		forms[form] = true
	}
	for form, written := range forms {
		if !written {
			t.Errorf("no function of operatorSecretWriters writes the form %q of the list", form)
		}
	}
}

// secretObjectFormsSource is a made-up package for the source read of
// TestEachSecretObjectOfTheOperatorHasANameFormOfTheList: each function whose
// name starts with "named" makes a Secret object with a name in one form of a
// composite literal, and each other function makes none.
const secretObjectFormsSource = `package made

type secretList []corev1.Secret

type secretsByKey map[string]*corev1.Secret

var namedOutsideAFunction = []*corev1.Secret{{ObjectMeta: metav1.ObjectMeta{Name: "a"}}}

func namedValue() any { return corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: "a"}} }

func namedPointer() any { return &corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: "a"}} }

func namedSliceOfValues() any { return []corev1.Secret{{ObjectMeta: metav1.ObjectMeta{Name: "a"}}} }

func namedSliceOfPointers() any {
	return []*corev1.Secret{{Data: nil}, {ObjectMeta: metav1.ObjectMeta{Name: "a"}}}
}

func namedArray() any { return [...]corev1.Secret{1: {ObjectMeta: metav1.ObjectMeta{Name: "a"}}} }

func namedMapValue() any {
	return map[string]*corev1.Secret{"k": {ObjectMeta: metav1.ObjectMeta{Name: "a"}}}
}

func namedMapKey() any { return map[corev1.Secret]bool{{ObjectMeta: metav1.ObjectMeta{Name: "a"}}: true} }

func namedSliceOfSlices() any {
	return [][]corev1.Secret{{{ObjectMeta: metav1.ObjectMeta{Name: "a"}}}}
}

func namedDeclaredSlice() any { return secretList{{ObjectMeta: metav1.ObjectMeta{Name: "a"}}} }

func namedDeclaredMap() any { return secretsByKey{"k": {ObjectMeta: metav1.ObjectMeta{Name: "a"}}} }

func emptyMap() any { return map[string]*corev1.Secret{} }

func emptyObject() any { return &corev1.Secret{} }

func noObjectMeta() any { return []corev1.Secret{{Data: nil}} }

func otherKind() any { return []corev1.ConfigMap{{ObjectMeta: metav1.ObjectMeta{Name: "a"}}} }

func otherPackage() any { return []other.Secret{{ObjectMeta: metav1.ObjectMeta{Name: "a"}}} }
`

// The source read of TestEachSecretObjectOfTheOperatorHasANameFormOfTheList
// finds a Secret object with a name in each form of a composite literal: with
// its type, and as an element, a key or a value of a slice, an array or a map
// where the code leaves the type out. It finds none in a literal that sets no
// ObjectMeta or that has another type.
func TestEachSecretObjectOfTheOperatorIsFoundInEachLiteralForm(t *testing.T) {
	file, err := parser.ParseFile(token.NewFileSet(), "made.go", secretObjectFormsSource, parser.SkipObjectResolution)
	if err != nil {
		t.Fatal(err)
	}
	found, _ := secretObjectOwners([]*ast.File{file}, []string{"made.go"})
	want := map[string]bool{"a declaration outside a function in made.go": true}
	for _, decl := range file.Decls {
		if fn, ok := decl.(*ast.FuncDecl); ok && strings.HasPrefix(fn.Name.Name, "named") {
			want[fn.Name.Name] = true
		}
	}
	if len(want) < 2 {
		t.Fatal("the made-up source has no function that makes a Secret object: the test reads nothing")
	}
	for owner := range want {
		if !found[owner] {
			t.Errorf("the source read does not find the Secret object of %s", owner)
		}
	}
	for owner := range found {
		if !want[owner] {
			t.Errorf("the source read finds a Secret object in %s, which makes none", owner)
		}
	}
}

// operatorNameSourceFolders are the folders, from this package, whose code
// builds or reads the name of a Secret outside the API package.
var operatorNameSourceFolders = []string{".", "../webhook"}

// conditionDocsFile holds the texts of the condition documents. They write a
// name form for the reader, such as `<agent>-a2a-mcp-token`, and build no
// name.
const conditionDocsFile = "condition_docs.go"

// nameFormPlaceholder is a part of a written name form that stands for a
// value, such as <name> or <class>.
var nameFormPlaceholder = regexp.MustCompile(`<[a-z]+>`)

// The fixed part of each name form has one home, the API package. This test
// reads each string of the non-test source of this package and of the webhook
// package, and fails for a string that holds the fixed part of a form of the
// list: such a string is a second copy, which the list cannot keep equal.
//
// What the test does not see: a fixed part that the code joins from smaller
// strings, and the file of the condition documents.
func TestNoStringOfTheOperatorHoldsASecondCopyOfANameForm(t *testing.T) {
	var parts []string
	for _, form := range agentv1alpha1.OperatorSecretNameForms() {
		part := nameFormPlaceholder.ReplaceAllString(form.Form, "")
		if part == "" || strings.ContainsAny(part, "<>") {
			t.Fatalf("the form %q leaves the fixed part %q: the test cannot read it", form.Form, part)
		}
		parts = append(parts, part)
	}
	fset := token.NewFileSet()
	read := 0
	for _, folder := range operatorNameSourceFolders {
		entries, err := os.ReadDir(folder)
		if err != nil {
			t.Fatal(err)
		}
		for _, entry := range entries {
			name := entry.Name()
			if entry.IsDir() || !strings.HasSuffix(name, ".go") || strings.HasSuffix(name, "_test.go") || name == conditionDocsFile {
				continue
			}
			file, err := parser.ParseFile(fset, filepath.Join(folder, name), nil, parser.SkipObjectResolution)
			if err != nil {
				t.Fatal(err)
			}
			read++
			ast.Inspect(file, func(n ast.Node) bool {
				lit, ok := n.(*ast.BasicLit)
				if !ok || lit.Kind != token.STRING {
					return true
				}
				value, err := strconv.Unquote(lit.Value)
				if err != nil {
					t.Errorf("%s: %v", fset.Position(lit.Pos()), err)
					return true
				}
				for _, part := range parts {
					if strings.Contains(value, part) {
						t.Errorf("%s: the string %q holds %q, the fixed part of a name form: build the name with the function of the API package", fset.Position(lit.Pos()), value, part)
					}
				}
				return true
			})
		}
	}
	if read == 0 {
		t.Fatal("the source read found no file: the test reads nothing")
	}
}
