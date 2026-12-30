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

package triagesubmit

import (
	"go/ast"
	"go/parser"
	"go/token"
	"reflect"
	"strconv"
	"strings"
	"testing"
)

// The operator module does not import the a2a module, so these tests read
// a2a/lib's source and hold this package's wire copy to it.
const libDir = "../../../a2a/lib/"

func parseLib(t *testing.T, file string) *ast.File {
	t.Helper()
	f, err := parser.ParseFile(token.NewFileSet(), libDir+file, nil, 0)
	if err != nil {
		t.Fatalf("parse %s: %v", file, err)
	}
	return f
}

// libJSONTags returns the json tags of struct name in f, field name -> tag.
func libJSONTags(t *testing.T, f *ast.File, name string) map[string]string {
	t.Helper()
	tags := map[string]string{}
	ast.Inspect(f, func(n ast.Node) bool {
		ts, ok := n.(*ast.TypeSpec)
		if !ok || ts.Name.Name != name {
			return true
		}
		st, ok := ts.Type.(*ast.StructType)
		if !ok {
			t.Fatalf("lib %s is not a struct", name)
		}
		for _, fld := range st.Fields.List {
			if fld.Tag == nil || len(fld.Names) == 0 {
				continue
			}
			raw, _ := strconv.Unquote(fld.Tag.Value)
			tags[fld.Names[0].Name] = reflect.StructTag(raw).Get("json")
		}
		return false
	})
	if len(tags) == 0 {
		t.Fatalf("lib has no struct %s", name)
	}
	return tags
}

// libIntConst returns integer constant name in f.
func libIntConst(t *testing.T, f *ast.File, name string) int {
	t.Helper()
	v := -1
	ast.Inspect(f, func(n ast.Node) bool {
		vs, ok := n.(*ast.ValueSpec)
		if !ok {
			return true
		}
		for i, id := range vs.Names {
			if id.Name == name && i < len(vs.Values) {
				if bl, ok := vs.Values[i].(*ast.BasicLit); ok && bl.Kind == token.INT {
					v, _ = strconv.Atoi(bl.Value)
				}
			}
		}
		return true
	})
	if v < 0 {
		t.Fatalf("lib has no integer constant %s", name)
	}
	return v
}

func libConst(t *testing.T, f *ast.File, name string) string {
	t.Helper()
	var v string
	ast.Inspect(f, func(n ast.Node) bool {
		vs, ok := n.(*ast.ValueSpec)
		if !ok {
			return true
		}
		for i, id := range vs.Names {
			if id.Name == name && i < len(vs.Values) {
				if bl, ok := vs.Values[i].(*ast.BasicLit); ok {
					v, _ = strconv.Unquote(bl.Value)
				}
			}
		}
		return true
	})
	if v == "" {
		t.Fatalf("lib has no string constant %s", name)
	}
	return v
}

func TestTheWireCopyMatchesTheGatewaysTypes(t *testing.T) {
	f := parseLib(t, "trigger_submit.go")
	for _, c := range []struct {
		lib  string
		mine any
	}{
		{"TriggerSubmit", triggerSubmit{}},
		{"TriggerClaim", triggerClaim{}},
		{"ScheduleDelivery", delivery{}},
		{"TriggerSubmitReply", triggerReply{}},
		{"TriggerRefusal", triggerRefusal{}},
	} {
		lib := libJSONTags(t, f, c.lib)
		rt := reflect.TypeOf(c.mine)
		for i := 0; i < rt.NumField(); i++ {
			fld := rt.Field(i)
			want, ok := lib[fld.Name]
			if !ok {
				t.Errorf("%s.%s: lib has no such field", c.lib, fld.Name)
				continue
			}
			if got := fld.Tag.Get("json"); got != want {
				t.Errorf("%s.%s: json tag %q, lib's is %q", c.lib, fld.Name, got, want)
			}
		}
	}
}

func TestTheRefusalsAndThreadPlatformsAreTheGatewaysNames(t *testing.T) {
	ts := parseLib(t, "trigger_submit.go")
	if got := libConst(t, ts, "TriggerRefusedUnavailable"); got != RefusedUnavailable {
		t.Errorf("unavailable: lib %q, here %q", got, RefusedUnavailable)
	}
	if got := libConst(t, ts, "TriggerRefusedRateLimited"); got != RefusedRateLimited {
		t.Errorf("rate_limited: lib %q, here %q", got, RefusedRateLimited)
	}
	n := parseLib(t, "notify.go")
	want := map[string]bool{}
	for _, name := range gatewayThreadPlatforms(t) {
		want[libConst(t, n, name)] = true
	}
	if len(want) == 0 {
		t.Fatal("read no thread platform from the gateway's notifyThreadPlatform")
	}
	if !reflect.DeepEqual(threadPlatforms, want) {
		t.Errorf("thread platforms %v, the gateway delivers threads on %v", threadPlatforms, want)
	}
}

func TestTheSubjectsAreTheGatewaysSubjects(t *testing.T) {
	f := parseLib(t, "trigger_submit.go")
	pre, suf := libConst(t, f, "TriggerSubmitSubjectPrefix"), libConst(t, f, "TriggerSubmitSubjectSuffix")
	if got, want := submitSubject("event-watcher"), pre+"event-watcher"+suf; got != want {
		t.Errorf("submit subject %q, lib's %q", got, want)
	}
	rp := libConst(t, f, "TriggerReplySubjectPrefix")
	if got, want := replySubject("event-watcher", "x1"), rp+"event-watcher.x1"; got != want {
		t.Errorf("reply subject %q, lib's %q", got, want)
	}
}

func TestTheCopiedLimitsAreTheGatewaysLimits(t *testing.T) {
	ts := parseLib(t, "trigger_submit.go")
	pl := parseLib(t, "payload.go")
	for _, c := range []struct {
		name string
		lib  int
		here int
	}{
		{"TriggerSubmitPromptMaxLen", libIntConst(t, ts, "TriggerSubmitPromptMaxLen"), promptMaxChars},
		{"scheduleDeliveryTargetMaxLen", libIntConst(t, ts, "scheduleDeliveryTargetMaxLen"), threadTargetMaxLen},
		{"TaskParametersMax", libIntConst(t, pl, "TaskParametersMax"), paramsMax},
	} {
		if c.lib != c.here {
			t.Errorf("%s: lib %d, here %d", c.name, c.lib, c.here)
		}
	}
	// The value pattern's length bound: one leading character plus {0,N-1}.
	max := libIntConst(t, pl, "TaskParameterValueMaxLen")
	long := "a" + strings.Repeat("b", max-1)
	if !paramValue.MatchString(long) || paramValue.MatchString(long+"b") {
		t.Errorf("paramValue does not bound values at lib's %d characters", max)
	}
}

// gatewayThreadPlatforms is the lib constants the gateway's notifyThreadPlatform
// compares against (a2a/gateway/notify_threads.go), by name.
func gatewayThreadPlatforms(t *testing.T) []string {
	t.Helper()
	f, err := parser.ParseFile(token.NewFileSet(), "../../../a2a/gateway/notify_threads.go", nil, 0)
	if err != nil {
		t.Fatalf("parse notify_threads.go: %v", err)
	}
	var names []string
	for _, d := range f.Decls {
		fn, ok := d.(*ast.FuncDecl)
		if !ok || fn.Name.Name != "notifyThreadPlatform" {
			continue
		}
		ast.Inspect(fn.Body, func(n ast.Node) bool {
			if sel, ok := n.(*ast.SelectorExpr); ok {
				if x, ok := sel.X.(*ast.Ident); ok && x.Name == "lib" {
					names = append(names, sel.Sel.Name)
				}
			}
			return true
		})
	}
	return names
}
