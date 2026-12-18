package lib

import "testing"

func TestTheScheduleAskSubjectNamesOnePod(t *testing.T) {
	t.Parallel()
	if got := ScheduleAskSubject("pod-a"); got != "credential.schedule.ask.pod-a" {
		t.Fatalf("ScheduleAskSubject = %q", got)
	}
	pod, err := ParseScheduleAskSubject("credential.schedule.ask.pod-a")
	if err != nil || pod != "pod-a" {
		t.Fatalf("ParseScheduleAskSubject = %q, %v", pod, err)
	}
	for _, bad := range []string{
		"credential.schedule.ask.",
		"credential.schedule.ask.a.b",
		"credential.schedule.ask.*",
		"credential.schedule.ask.>",
		"credential.schedule.ask",
		"credential.schedule.reply.pod-a",
		"credential.session.turn.pod-a",
	} {
		if _, err := ParseScheduleAskSubject(bad); err == nil {
			t.Errorf("ParseScheduleAskSubject(%q) accepted it", bad)
		}
	}
}

// The gateway answers a schedule ask only under the schedule reply
// namespace: an ask whose reply-to names any other subject, one the
// gateway's wider grants reach, is refused, not answered there.
func TestTheGatewayAnswersAScheduleAskOnlyInItsReplyNamespace(t *testing.T) {
	t.Parallel()
	if got := ScheduleReplySubject("r1"); got != "credential.schedule.reply.r1" || !ValidScheduleReplySubject(got) {
		t.Fatalf("ScheduleReplySubject = %q, valid=%v", got, ValidScheduleReplySubject(got))
	}
	for _, bad := range []string{
		"",
		"credential.schedule.reply.",
		"credential.schedule.reply.a.b",
		"credential.schedule.reply.*",
		"credential.schedule.reply.>",
		"credential.session.turnreply.pod-a.r1",
		"a2a.tasks.t.c.supervisor",
		"chat.console.tok.out",
		"_INBOX.session-revocations.x",
		"_INBOX.broker.x",
		"_INBOX.gateway.x",
		"credential.schedule.ask.pod-a",
	} {
		if ValidScheduleReplySubject(bad) {
			t.Errorf("ValidScheduleReplySubject(%q) = true", bad)
		}
	}
}
