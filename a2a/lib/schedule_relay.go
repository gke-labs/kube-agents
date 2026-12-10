package lib

// The schedule tool's relay (cron epic #4685, piece 4). The credential broker
// relays a schedule tool call to the gateway as a core NATS request on
// ScheduleAskPrefix plus the calling worker's pod, with a reply subject under
// ScheduleReplyPrefix, and the gateway answers there. The broker asks as its
// one bus identity (sessionrevoke.BusUser, "session-revocations").
//
// A reply namespace of its own, not the broker's inbox, for the reason the
// turn credential's answer has one (SessionTurnCredentialReplyPrefix): no
// principal names another's inbox. Only the broker reads the namespace, and
// only the gateway writes it, so no pod reads an answer.
//
// Outside a2a.* on purpose, like SessionTurnEndSubject: no a2a.> grant any
// principal holds can reach either subject. The broker is the asks' one writer
// and the gateway their one reader.
const (
	// ScheduleAskPrefix is the asks' subject before the calling pod.
	ScheduleAskPrefix = "credential.schedule.ask."

	// ScheduleAskWildcard is every ask: the gateway's subscription and the
	// broker's publish grant.
	ScheduleAskWildcard = ScheduleAskPrefix + "*"

	// ScheduleReplyPrefix is the answers' namespace; the broker names one
	// subject under it per ask.
	ScheduleReplyPrefix = "credential.schedule.reply."

	// ScheduleReplyWildcard is every answer: the broker's subscription and
	// the gateway's publish grant.
	ScheduleReplyWildcard = ScheduleReplyPrefix + ">"
)
