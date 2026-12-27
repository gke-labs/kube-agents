package workeradapter

// The one line a turn's server-side web searches get in the worker's log
// (docs/designs/profile-pod-telemetry.md). The model provider runs the
// searches, so no tool-call line covers them: the harness counts the search
// queries its model responses name, and the adapter writes this line for a
// turn whose count is above zero, on the task's logger, when the turn's
// result arrives (publishUsage). The same count is on the turn's usage part
// when the turn has one.
//
// The line is the worker's own word, labelled as the tool-call lines are
// (toolLineReportedByKey): no reader may trust it, and no alert and no gate
// reads it.
const (
	// webSearchesMsg is the line's message. A reader finds the line by it.
	webSearchesMsg = "web searches in the turn"
	// webSearchesKey holds the count.
	webSearchesKey = "webSearches"
	// webSearchesContentKey and its one value say what the turn read: web
	// content nobody checked.
	webSearchesContentKey       = "content"
	webSearchesContentUntrusted = "untrusted"
)
