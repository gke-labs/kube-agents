package lib

import "strconv"

// ApplyVerdictKind is what JudgeIncidentApply makes of a reply under a
// report. More refusals may join it; a caller should branch on
// ApplyVerdict.Refused, which treats a kind it does not know as a refusal.
type ApplyVerdictKind int

const (
	// ApplyNotApply is a reply that is no `apply` under the report: it gets
	// the report as any reply does.
	ApplyNotApply ApplyVerdictKind = iota
	// ApplyAccepted is an `apply` of a fix the report offers: it gets the
	// report and is recorded for the recurrence hold.
	ApplyAccepted
	// ApplyRefusedNoFix is an `apply` under a report that offers nothing to
	// apply (IncidentOffersFix is false): it gets ApplyVerdict.Reply in
	// place of the report and records nothing.
	ApplyRefusedNoFix
)

// String names k for a log line: "not-apply", "accepted",
// "refused-no-fix", or "ApplyVerdictKind(n)" for a kind it does not know.
func (k ApplyVerdictKind) String() string {
	switch k {
	case ApplyNotApply:
		return "not-apply"
	case ApplyAccepted:
		return "accepted"
	case ApplyRefusedNoFix:
		return "refused-no-fix"
	}
	return "ApplyVerdictKind(" + strconv.Itoa(int(k)) + ")"
}

// ApplyVerdict is JudgeIncidentApply's answer.
type ApplyVerdict struct {
	Kind ApplyVerdictKind
	// Option is the option text an accepted apply named by its text, a
	// button's label or the text after `apply B:`, as option text (case
	// folded, markup and whitespace collapsed); "" for a bare `apply`, for
	// `apply Option B` and `apply B`, and for each other kind. It is what
	// the reply carried, not the option's whole title: a button's label may
	// be one the presenter clipped, so Option can be a prefix of the title.
	Option string
	// Letter is the option letter an accepted apply named, upper case:
	// "B" for `apply B`, `apply Option B`, `apply B: <text>` and a button's
	// "<label> — apply Option B". It is "" when the reply names no letter
	// (a bare `apply`, `apply: <text>`, "<label> — apply"), when the letter
	// it names has no ASCII upper case, and for each other kind.
	Letter string
	// Reply is the prompt a refused apply gets in place of the report
	// (IncidentApplyRefusedReply of the user's words); "" for each kind
	// that is not a refusal.
	Reply string
}

// JudgeIncidentApply is the one judgement of a human's reply text under
// a pushed report: whether it is an `apply` (IsIncidentApply) and, if so,
// whether report offers a fix under its own source (IncidentOffersFix of
// report.Source()). The hermes-bridge's attachPushedReport asks it of the
// relayed report and of each stored row (JudgeIncidentApplyTo).
func JudgeIncidentApply(text string, report PushedReport) ApplyVerdict {
	return JudgeIncidentApplyTo(text, report.Source(), report.Text)
}

// JudgeIncidentApplyTo is JudgeIncidentApply of a report held as its
// source and text, as a stored incident row is.
func JudgeIncidentApplyTo(text, source, report string) ApplyVerdict {
	option, letter, ok := incidentApply(text, report)
	if !ok {
		return ApplyVerdict{Kind: ApplyNotApply}
	}
	if !IncidentOffersFix(source, report) {
		return ApplyVerdict{Kind: ApplyRefusedNoFix, Reply: IncidentApplyRefusedReply(text)}
	}
	return ApplyVerdict{Kind: ApplyAccepted, Option: option, Letter: letter}
}

// Refused reports whether v refuses the apply: true for every kind but
// ApplyNotApply and ApplyAccepted, a kind added after the caller was
// written among them, so a caller that branches on it fails closed.
func (v ApplyVerdict) Refused() bool {
	return v.Kind != ApplyNotApply && v.Kind != ApplyAccepted
}
