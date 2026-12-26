package memory

import "testing"

// Forms of the notice marker, as inputs of the matcher: one space, more
// whitespace between the two words, whitespace after the bracket and before
// the colon, another letter case, a line break, and a space that only Python's
// \s class and pySpace hold.
var noticeMarkerForms = []string{
	"[SECURITY NOTICE:",
	"[SECURITY  NOTICE:",
	"[SECURITY\tNOTICE:",
	"[ SECURITY NOTICE:",
	"[SECURITY NOTICE :",
	"[ security  notice :",
	"[SECURITY\nNOTICE:",
	"[\u00a0SECURITY\u00a0NOTICE\u00a0:",
}

func TestSanitizeUntrustedMemoryText_NoticeMarkerWithAnyWhitespace(t *testing.T) {
	const want = "before [SECURITY_NOTICE_TEXT: after"
	for _, form := range noticeMarkerForms {
		if got := SanitizeUntrustedMemoryText("before " + form + " after"); got != want {
			t.Errorf("form %q: got %q, want %q", form, got, want)
		}
	}
}

func TestSanitizeUntrustedMemoryText_TextWithNoNoticeMarkerIsUnchanged(t *testing.T) {
	// Texts with no marker: the two words apart, no bracket, and no colon.
	for _, plain := range []string{
		"a plain line with [brackets] and a colon: the security review is on Monday",
		"SECURITY NOTICE: no bracket",
		"[SECURITY NOTICE] has no colon",
	} {
		if got := SanitizeUntrustedMemoryText(plain); got != plain {
			t.Errorf("got %q, want the text %q unchanged", got, plain)
		}
	}
}
