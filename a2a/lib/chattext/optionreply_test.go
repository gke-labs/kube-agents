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
