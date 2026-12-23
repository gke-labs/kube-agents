package lib

import (
	"regexp"
	"strings"
	"unicode/utf8"
)

// incidentApplySources are the incident sources whose reports an `apply`
// acts on: the one place a source is added. The Python copies are
// session_kv_server.INCIDENT_APPLY_SOURCES and
// incident_context.APPLY_SOURCES; TestIncidentApplySourcesMatchThePythonCopies
// holds the three in step.
//
// IncidentSourceAlert is the source the gateway itself gives the post of an
// alert route's run, and a report that the inject door's eval-only plant
// route marks as one; no thread delivery can name it (ValidIncidentSource). On
// the platform route an `apply` under such a report does not act by itself:
// the hermes-bridge puts the text of the picked option in front of the turn,
// and the persona shows it and waits for a yes (replyUnderReport). The
// a2a-worker's route reads no apply list.
var incidentApplySources = []string{IncidentSourceKanbanTriage, IncidentSourceAlert}

// IncidentApplySources are the incident sources an `apply` acts on.
func IncidentApplySources() []string {
	return append([]string(nil), incidentApplySources...)
}

// IncidentReportNothingToApply is the line an `apply` gets in place of the
// report when the report in its thread offers nothing to apply
// (incident_context.NOTHING_TO_APPLY spells it the same way).
const IncidentReportNothingToApply = "[There is nothing to apply in this thread: its report offers no fix to apply. Do not act on any earlier report for this apply; tell the user there is nothing to apply.]"

// IncidentApplyRefusedReply is the prompt of an `apply` whose thread's
// report offers nothing to apply: IncidentReportNothingToApply and the
// user's words, without the report (incident_context._nothing_to_apply_text).
func IncidentApplyRefusedReply(userText string) string {
	return IncidentReportNothingToApply + "\n\n" + ReportFrameUser + userText
}

// IncidentOffersFix reports whether an `apply` acts on report, stored or
// relayed under source: source is one of IncidentApplySources and report
// offers options (ActionableReport).
func IncidentOffersFix(source, report string) bool {
	listed := false
	for _, s := range incidentApplySources {
		if s == source {
			listed = true
			break
		}
	}
	return listed && ActionableReport(report)
}

var (
	// actionableWhatToDo is kanban_notifier._WHAT_TO_DO_RE without its
	// closing `\b`, which actionableHeadingEnd checks instead (RE2's `\b`
	// is ASCII only).
	actionableWhatToDo = regexp.MustCompile(`(?im)^ {0,3}#{1,6} +what to do`)
	// actionableOption is kanban_notifier._OPTION_RE without its `\b`s,
	// which actionableReportAfter checks.
	actionableOption = regexp.MustCompile(`Option [A-Z]`)
	// actionableAuthorize is kanban_notifier._AUTHORIZE_RE without its
	// lookbehind, which actionableReportAfter checks.
	actionableAuthorize = regexp.MustCompile(`To authorize[*_]*:`)
)

// ActionableReport is kanban_notifier.actionable_report: whether report
// carries a "What to do" heading and, after it, a lettered option
// ("Option A") or the "To authorize:" call to action. The cases both copies
// answer are one table, testdata/actionable_reports.json beside the
// incident_context hook.
func ActionableReport(report string) bool {
	body := strings.TrimFunc(report, isPySpace)
	if body == "" {
		return false
	}
	end, ok := actionableHeadingEnd(body)
	if !ok {
		return false
	}
	return actionableReportAfter(body, end, actionableOption, func(prev rune) bool { return !isWordRune(prev) }, true) ||
		actionableReportAfter(body, end, actionableAuthorize, func(prev rune) bool { return !isASCIIAlnum(prev) }, false)
}

// actionableHeadingEnd is the end of the first "What to do" heading in body
// that the word ends (Python's `\b` after "do"), as re.search finds it.
func actionableHeadingEnd(body string) (int, bool) {
	for _, m := range actionableWhatToDo.FindAllStringIndex(body, -1) {
		if next, _ := utf8.DecodeRuneInString(body[m[1]:]); m[1] < len(body) && isWordRune(next) {
			continue
		}
		return m[1], true
	}
	return 0, false
}

// actionableReportAfter reports whether re matches in body at or after from
// with the character before the match accepted by before, and, when
// wordEnd, no word character after it (Python's closing `\b`). Like
// Python's search from a position, the character before may lie before
// from.
func actionableReportAfter(body string, from int, re *regexp.Regexp, before func(rune) bool, wordEnd bool) bool {
	// One match at a time, the next search starting just past a rejected
	// match's start: a rejected match can overlap an accepted one, as in
	// "XOption Option A", where "Option O" is no match but "Option A" is.
	for pos := from; pos <= len(body); {
		m := re.FindStringIndex(body[pos:])
		if m == nil {
			return false
		}
		start, end := pos+m[0], pos+m[1]
		_, size := utf8.DecodeRuneInString(body[start:])
		pos = start + max(size, 1)
		if start > 0 {
			if prev, _ := utf8.DecodeLastRuneInString(body[:start]); !before(prev) {
				continue
			}
		}
		if wordEnd && end < len(body) {
			if next, _ := utf8.DecodeRuneInString(body[end:]); isWordRune(next) {
				continue
			}
		}
		return true
	}
	return false
}

func isASCIIAlnum(r rune) bool {
	return r < utf8.RuneSelf && (r >= '0' && r <= '9' || r >= 'A' && r <= 'Z' || r >= 'a' && r <= 'z')
}
