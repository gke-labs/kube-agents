package gateway

// The optional interfaces the gateway finds on its adapter by type assertion
// (o.Adapter.(X), g.adapter.(X)), pinned at compile time for the A2A door and
// the side-door composite in front of it. A type assertion compiles whatever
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
)
