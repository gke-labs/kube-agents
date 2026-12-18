package lib

import (
	"encoding/json"
	"strings"
	"testing"
)

// The value check of the mark: no mark and the one mark of the design are
// known, and each other text is not, also a text that differs only in case or
// in a space.
func TestValidTargetShape(t *testing.T) {
	t.Parallel()
	for _, c := range []struct {
		shape TargetShape
		want  bool
	}{
		{"", true},
		{TargetShapeNamespace, true},
		{"Namespace", false},
		{"namespace ", false},
		{"cluster", false},
	} {
		if got := ValidTargetShape(c.shape); got != c.want {
			t.Errorf("ValidTargetShape(%q) = %v, want %v", c.shape, got, c.want)
		}
	}
}

// The card and the dispatcher's line have the key targetShape with the value
// namespace when the mark is set, and no such key when it is not. Each JSON
// value of the key decodes with no error: a null is no mark, and a string
// that this build does not know or a value of another JSON type is a mark
// that the value check does not know.
func TestTheMarkIsAKeyOfTheCardAndOfTheDispatchLineOnlyWhenSet(t *testing.T) {
	t.Parallel()
	const (
		key    = `"targetShape"`
		marked = `"targetShape":"namespace"`
	)
	for _, c := range []struct {
		name    string
		plain   any
		with    any
		decoded func(raw []byte) (TargetShape, error)
	}{
		{
			"the card", AgentCard{Name: "devteam"}, AgentCard{Name: "devteam", TargetShape: TargetShapeNamespace},
			func(raw []byte) (TargetShape, error) {
				var card AgentCard
				err := json.Unmarshal(raw, &card)
				return card.TargetShape, err
			},
		},
		{
			"the dispatcher's line", DispatchProfile{Name: "devteam"}, DispatchProfile{Name: "devteam", TargetShape: TargetShapeNamespace},
			func(raw []byte) (TargetShape, error) {
				var line DispatchProfile
				err := json.Unmarshal(raw, &line)
				return line.TargetShape, err
			},
		},
	} {
		t.Run(c.name, func(t *testing.T) {
			plain, err := json.Marshal(c.plain)
			if err != nil {
				t.Fatal(err)
			}
			if strings.Contains(string(plain), key) {
				t.Errorf("with no mark the JSON is %s, want no key %s", plain, key)
			}
			if got, err := c.decoded(plain); err != nil || got != "" {
				t.Errorf("with no mark the decoded mark = %q, %v, want no mark", got, err)
			}

			with, err := json.Marshal(c.with)
			if err != nil {
				t.Fatal(err)
			}
			if !strings.Contains(string(with), marked) {
				t.Errorf("with the mark the JSON is %s, want it to have %s", with, marked)
			}
			if got, err := c.decoded(with); err != nil || got != TargetShapeNamespace {
				t.Errorf("with the mark the decoded mark = %q, %v, want %q", got, err, TargetShapeNamespace)
			}

			for _, v := range []struct {
				name  string
				value string
				want  TargetShape
				known bool
			}{
				{"a null", `null`, "", true},
				{"an empty string", `""`, "", true},
				{"a string that this build does not know", `"a-later-shape"`, "a-later-shape", false},
				{"a number", `5`, "5", false},
				{"an object", `{"kind":"namespace"}`, `{"kind":"namespace"}`, false},
				{"a list", `["namespace"]`, `["namespace"]`, false},
			} {
				other := strings.Replace(string(with), marked, key+":"+v.value, 1)
				got, err := c.decoded([]byte(other))
				if err != nil || got != v.want {
					t.Errorf("%s decoded as %q, %v, want %q and no error", v.name, got, err, v.want)
				}
				if ValidTargetShape(got) != v.known {
					t.Errorf("%s: ValidTargetShape(%q) = %v, want %v", v.name, got, !v.known, v.known)
				}
			}
		})
	}
}
