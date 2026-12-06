package chattext

import "testing"

func TestIsOptionReply(t *testing.T) {
	for _, text := range []string{"apply", "apply Option A", "apply Option B", "apply Option Z"} {
		if !IsOptionReply(text) {
			t.Errorf("IsOptionReply(%q) = false, want one of the fixed replies", text)
		}
	}
	for _, text := range []string{
		"", "Apply", "apply ", " apply", "apply\n", "apply Option", "apply Option b", "apply Option BB",
		"apply option B", "apply B", "apply Option B: Restore the secret", "apply: Restore the secret",
		"Restore the secret — apply Option B", "apply Option B\nRestore the secret", "apply Option 1",
	} {
		if IsOptionReply(text) {
			t.Errorf("IsOptionReply(%q) = true, want only the fixed replies", text)
		}
	}
	// A fixed reply is never a gateway command, so the choice rules accept it.
	for _, text := range []string{"apply", "apply Option B"} {
		if IsCommand(text) {
			t.Errorf("IsCommand(%q) = true, want a fixed option reply to be an ordinary turn", text)
		}
	}
}

func TestCutLedOptionReply(t *testing.T) {
	cut := []struct{ text, label, want string }{
		{"Restore the secret — apply Option B", "Restore the secret", "apply Option B"},
		{"Lower the node pool max — apply", "Lower the node pool max", "apply"},
		// The label as Slack sends a clicked button's text: its entities escaped.
		{"Scale & wait — apply Option A", "Scale &amp; wait", "apply Option A"},
		{"a < b — apply", "a &lt; b", "apply"},
		// A label that itself ends like a reply: only what follows the whole label is the reply.
		{"Roll back — apply — apply Option C", "Roll back — apply", "apply Option C"},
	}
	for _, c := range cut {
		if got := CutLedOptionReply(c.text, c.label); got != c.want {
			t.Errorf("CutLedOptionReply(%q, %q) = %q, want %q", c.text, c.label, got, c.want)
		}
	}
	kept := []struct{ text, label string }{
		{"apply Option B", "Restore the secret"},     // names the option alone already
		{"Restore the secret", "Restore the secret"}, // the label alone
		{"Roll back — apply", "Roll back — apply"},   // a label that ends like a reply, sent as it is
		// Another choice's reply that only ends like an option reply keeps its words.
		{"Fix first issue: istiod — apply Option B", "Fix first issue"},
		{"Roll back the deploy — apply Option B", "Restore the secret"}, // led by other words than the label
		{"Restore the secret — apply Option B", ""},                     // no label to check against
		{"Restore the secret — apply option b", "Restore the secret"},
		{"Restore the secret — apply Option B please", "Restore the secret"},
		{"Restore the secret - apply Option B", "Restore the secret"},
		{"Restore the secret — apply Option B\nRoll back to 14:02", "Restore the secret"},
		{"Restore the secret —apply Option B", "Restore the secret"},
		{"", "Restore the secret"},
	}
	for _, c := range kept {
		if got := CutLedOptionReply(c.text, c.label); got != c.text {
			t.Errorf("CutLedOptionReply(%q, %q) = %q, want the text unchanged", c.text, c.label, got)
		}
	}
}
