package lib

// The schedule tool's relay (cron epic #4685, piece 4). The credential broker
// relays a schedule tool call to the gateway as a core NATS request on
// ScheduleAskPrefix plus the calling worker's pod, and the gateway answers on
// the request's reply subject, the broker's own inbox. The broker asks as its
// one bus identity (sessionrevoke.BusUser, "session-revocations"), so its
// inbox is _INBOX.session-revocations.>, which no pod can read.
//
// Outside a2a.* on purpose, like SessionTurnEndSubject: no a2a.> grant any
// principal holds can reach it. The broker is its one writer and the gateway
// its one reader.
const (
	// ScheduleAskPrefix is the asks' subject before the calling pod.
	ScheduleAskPrefix = "credential.schedule.ask."

	// ScheduleAskWildcard is every ask: the gateway's subscription and the
	// broker's publish grant.
	ScheduleAskWildcard = ScheduleAskPrefix + "*"
)
