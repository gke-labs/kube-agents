package gateway

// The optional interfaces the gateway finds on its adapter by type assertion
// (o.Adapter.(X), g.adapter.(X), the mux's and the relay's), pinned at compile
// time for each one the A2A door and the side-door composite implement. A type assertion compiles whatever
// the method set is, so a method whose signature drifts would stop being
// called with nothing failing; these make that drift a build error.
var (
	_ TaskObserver        = (*A2ADoor)(nil)
	_ DeliverableObserver = (*A2ADoor)(nil)
	_ CardStopObserver    = (*A2ADoor)(nil)
	_ InboundObserver     = (*A2ADoor)(nil)
	_ ProbeSink           = (*A2ADoor)(nil)
	_ TaskLocatorSink     = (*A2ADoor)(nil)
	_ SubmissionObserver  = (*A2ADoor)(nil)

	_ TaskObserver        = (*sideDoorAdapter)(nil)
	_ DeliverableObserver = (*sideDoorAdapter)(nil)
	_ CardStopObserver    = (*sideDoorAdapter)(nil)
	_ InboundObserver     = (*sideDoorAdapter)(nil)
	_ CapLineObserver     = (*sideDoorAdapter)(nil)
	_ MarkObserver        = (*sideDoorAdapter)(nil)
	_ ProbeSink           = (*sideDoorAdapter)(nil)
	_ TaskLocatorSink     = (*sideDoorAdapter)(nil)
	_ SubmissionObserver  = (*sideDoorAdapter)(nil)
	// What the composite forwards to its primary, the chat adapter behind
	// the doors: a drift here would stop the primary being handed a gate or
	// a sink whenever a side door sits in front of it.
	_ TerminalPoster        = (*sideDoorAdapter)(nil)
	_ ConsoleStepPoster     = (*sideDoorAdapter)(nil)
	_ StatusShower          = (*sideDoorAdapter)(nil)
	_ PrivatePoster         = (*sideDoorAdapter)(nil)
	_ ConfirmPoster         = (*sideDoorAdapter)(nil)
	_ LineAnswerer          = (*sideDoorAdapter)(nil)
	_ WholeLineAnswerer     = (*sideDoorAdapter)(nil)
	_ PieceSizer            = (*sideDoorAdapter)(nil)
	_ VerifiedObserver      = (*sideDoorAdapter)(nil)
	_ HomeSink              = (*sideDoorAdapter)(nil)
	_ BoardActSink          = (*sideDoorAdapter)(nil)
	_ BoardAdmitSink        = (*sideDoorAdapter)(nil)
	_ SessionLookupSink     = (*sideDoorAdapter)(nil)
	_ SenderAdmissionSink   = (*sideDoorAdapter)(nil)
	_ FeedbackSink          = (*sideDoorAdapter)(nil)
	_ ConversationTasksSink = (*sideDoorAdapter)(nil)
)
