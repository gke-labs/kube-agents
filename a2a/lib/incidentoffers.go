package lib

import (
	"regexp"
	"sort"
	"strings"
	"unicode/utf8"
)

// incidentApplySources are the incident sources whose reports an `apply`
// acts on: the one place a source is added. The Python copies are
// session_kv_server.INCIDENT_APPLY_SOURCES and
// incident_context.APPLY_SOURCES; TestIncidentApplySourcesMatchThePythonCopies
// holds the three in step.
var incidentApplySources = []string{IncidentSourceKanbanTriage, IncidentSourceTriage}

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

// IncidentApplyNotStoredOptionReply is the prompt of an `apply` under a
// relayed a2a-triage report that doesn't name one of the stored report's
// options by its title, when that stored report, the thread's first triage
// report, offers a fix and the relayed one is another report: an apply that
// names an option only the relayed report has, or one that names no title
// (a bare `apply`, or a letter alone, which the relayed report's own call to
// action may have asked for). An apply acts on the stored report alone, so
// the reply is refused with a line that names the stored report's option
// letters and asks the user to reply with a letter and its title as the first
// report shows it (the user sees that report; the line carries no report
// text), then the user's words, without either report.
func IncidentApplyNotStoredOptionReply(userText, storedReport string) string {
	line := "[This apply does not name one of the first triage report's options by its title. Only the first triage report in this thread can be applied"
	if opts := incidentReportOptions(storedReport); len(opts) > 0 {
		line += ", and its options are: " + strings.Join(opts, "; ")
	}
	line += ". Do not act on any later report for this apply; tell the user which options of the first report they can apply, and ask them to reply with the option's letter and its title as the first report shows it, as in \"apply Option <letter>: <its title>\".]"
	return line + "\n\n" + ReportFrameUser + userText
}

// incidentReportOptions is report's option letters as triageTitles reads
// them, "Option A" in letter order: none when it has no single "What to do"
// section. It names letters alone: the line it goes into is the gateway's
// own, outside the report frame, so no report text is copied there.
func incidentReportOptions(report string) []string {
	options, _ := triageTitles(report)
	letters := make([]string, 0, len(options))
	for l := range options {
		letters = append(letters, l)
	}
	sort.Strings(letters)
	out := make([]string, 0, len(letters))
	for _, l := range letters {
		out = append(out, "Option "+l)
	}
	return out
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
