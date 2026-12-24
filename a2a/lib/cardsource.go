package lib

// IncidentSourceKanbanTriage is the incident source the kanban notifier
// stores a triage card's report under, and the one its card relay names on
// that report's post (`a2a notify --report --source`,
// deploy/docker/patches/kanban_chat_notify.py CARD_REPORT_SOURCE).
const IncidentSourceKanbanTriage = "kanban-triage"

// cardReportSources are the sources the gateway keeps a card's report with
// (NotifyRequest.Source): the one place a source is added.
var cardReportSources = []string{IncidentSourceKanbanTriage}

// CardReportSources are the sources the gateway keeps a card's report with.
func CardReportSources() []string {
	return append([]string(nil), cardReportSources...)
}

// CardReportSource is source when it is one of CardReportSources, else "":
// a value off the list is kept and relayed as no source, and the post goes
// out as it would with none.
func CardReportSource(source string) string {
	for _, s := range cardReportSources {
		if s == source {
			return s
		}
	}
	return ""
}
