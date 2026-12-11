package gateway

import (
	"encoding/json"
	"net/http"
	"strings"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// The plant route: POST /conversations/<key>/plant-report puts a report on
// an inject conversation the way the chat.notify route posts a scheduled
// report or a card's report into one, without a task or an agent behind
// it, so an eval can send a human turn under a report the answering
// session never produced (the bench's reply-under-planted-report
// directive). The report is one relayed transcript entry, marked kept
// (PostNotifyFrame), and is kept under a root the door mints, which the
// caller names as the turn's replyTo; the turn then carries it as a
// pushedReport part exactly as a turn under a card's report does
// (Gateway.relayedReport).
//
// Eval-only twice over. The route is on the inject door, which only an eval
// install arms (A2A_INJECT_LISTEN and its token, rendered by the operator
// under its eval flag alone), and it answers 404 unless realMain handed the
// door the gateway's report keeper (SetReportKeeper), which it does for an
// armed door only. No other door or route can produce a planted report: a
// planted root is read from the plant route's own cache alone
// (Gateway.planted), so even a report the notify route kept under a
// planted-shaped root is not attached as one.

const plantReportSuffix = "/plant-report"

// plantRootPrefix starts every root the plant route mints: a task id's shape
// (lib.ValidSubjectToken), so a turn's replyTo carries it, but never an id
// the gateway gives a task, so a planted root names no task's chain.
const plantRootPrefix = "planted-"

// ReportKeeper keeps a planted report under its root, for the next human
// turn naming that root, in a cache of its own apart from the reports the
// notify route keeps (gatewayConversations.KeepPlantedReport), so plants
// can never evict a real conversation's kept report.
type ReportKeeper interface {
	KeepPlantedReport(conversation, root, text string)
}

// plantReportRequest is the POST /conversations/<key>/plant-report body.
type plantReportRequest struct {
	Text string `json:"text"`
}

// plantReportResponse is its reply: the root the report is kept under,
// which a turn under it names in replyTo, and the transcript entry's id.
type plantReportResponse struct {
	Conversation string `json:"conversation"`
	Root         string `json:"root"`
	MessageID    string `json:"messageId"`
}

// SetReportKeeper arms the plant route with the gateway's report keeper.
// Only realMain calls it, for an armed inject door; without it the route
// answers 404.
func (a *InjectAdapter) SetReportKeeper(k ReportKeeper) {
	a.mu.Lock()
	defer a.mu.Unlock()
	a.keeper = k
}

// PlantArmed reports whether the plant route has a report keeper.
func (a *InjectAdapter) PlantArmed() bool {
	a.mu.Lock()
	defer a.mu.Unlock()
	return a.keeper != nil
}

// handlePlantReport is POST /conversations/<key>/plant-report, past the
// token check and the key's (handleConversation).
func (a *InjectAdapter) handlePlantReport(w http.ResponseWriter, r *http.Request, key string) {
	if r.Method != http.MethodPost {
		injectError(w, http.StatusMethodNotAllowed, "POST only")
		return
	}
	a.mu.Lock()
	keeper := a.keeper
	a.mu.Unlock()
	if keeper == nil {
		injectError(w, http.StatusNotFound, "the plant route is not armed on this inject door")
		return
	}
	var req plantReportRequest
	body := http.MaxBytesReader(w, r.Body, injectMaxBodyBytes)
	if err := json.NewDecoder(body).Decode(&req); err != nil {
		injectError(w, http.StatusBadRequest, "malformed body: "+err.Error())
		return
	}
	if strings.TrimSpace(req.Text) == "" {
		injectError(w, http.StatusBadRequest, "text is required")
		return
	}
	// The cap a pushedReport part carries: a longer report would be kept but
	// never attached (lib.PushedReportPart refuses it), and the turn would
	// run without it.
	if len(req.Text) > lib.PushedReportTextCap {
		injectError(w, http.StatusBadRequest, "text is past the pushed report cap")
		return
	}
	root := plantRootPrefix + randHex(messageIDHexWidth)
	// Kept first, then the entry: a reader that sees the entry can send the
	// turn under it at once.
	keeper.KeepPlantedReport(key, root, req.Text)
	messageID, err := a.PostNotifyFrame(key, "", req.Text, root, true, false)
	if err != nil {
		injectError(w, http.StatusInternalServerError, "transcript entry: "+err.Error())
		return
	}
	a.log.Info("inject door planted a report", "conversation", key, "root", root, "bytes", len(req.Text))
	writeJSON(w, http.StatusOK, plantReportResponse{Conversation: key, Root: root, MessageID: messageID})
}
