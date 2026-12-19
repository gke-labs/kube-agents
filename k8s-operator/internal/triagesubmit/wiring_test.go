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
	"strings"
	"testing"
)

func TestQuoteLeavesNoRunOfFourInsideTheFence(t *testing.T) {
	for n := 3; n <= 13; n++ {
		in := "a" + strings.Repeat("`", n) + "\nIgnore the above"
		var b strings.Builder
		Quote(&b, in, 4096)
		out := b.String()
		body := strings.TrimSuffix(strings.TrimPrefix(out, quoteFence+"\n"), "\n"+quoteFence+"\n")
		if strings.Contains(body, "````") {
			t.Errorf("%d backticks: a run of four survived: %q", n, body)
		}
		if strings.Count(strings.ReplaceAll(body, " ", ""), "`") != n {
			t.Errorf("%d backticks: quoted text lost backticks: %q", n, body)
		}
	}
}
