package gateway

import (
	"encoding/json"
	"net/http"
	"strconv"
	"strings"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/chattext"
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
// (Gateway.relayedReport). A plant that the request marks as the post of an
// alert route's run (plantReportRequest.AlertRun) is carried with the alert
// runs' incident source, so an eval can send a turn or a click under such a
// report. A click on a planted report names the id of its
// post (injectRequest.Clicked), and the door reads the root from its own
// record of its plants (clickedRoot).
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

// plantAlertRunLogKey is the key, on the door's log line of a plant, that
// says if the plant stands for the post of an alert route's run
// (plantReportRequest.AlertRun).
const plantAlertRunLogKey = "alertRun"

// plantMarkSet is the one JSON value of a plant body's alertRun that sets
// the mark (plantMark).
const plantMarkSet = "true"

// The 400s of a click through the door (injectRequest.Clicked), one for each
// thing that the door refuses beside a malformed id.
const (
	injectClickReplyToError = "clicked goes with no replyTo: the clicked message names the report"
	injectClickIntentError  = "clicked goes with no intent: a click on an option requests no change"
	injectClickProfileError = "clicked goes with no profile and no parameters: a click continues the route of its conversation"
	injectClickTextError    = `clicked goes with a fixed option reply as text: "apply" or "apply Option <letter>"`
	injectClickNoPlantError = "clicked names no report that the plant route planted on this conversation"
)

// ReportKeeper keeps a planted report under its root, for the next human
// turn naming that root, in a cache of its own apart from the reports the
// notify route keeps (gatewayConversations.KeepPlantedReport), so plants
// can never evict a real conversation's kept report. alertRun says that the
// plant stands for the post of an alert route's run
// (plantReportRequest.AlertRun): the keeper then keeps it with the alert
// runs' incident source, and each other plant with none. The keeper takes
// no source word.
type ReportKeeper interface {
	KeepPlantedReport(conversation, root, text string, alertRun bool)
}

// plantMark is the alertRun mark of a plant body. Only the JSON value true
// sets it. Each other value reads as no mark and is no error, as an absent
// key does: a door from before the field ignores the key, so the route
// refuses no body that it took before.
type plantMark bool

// UnmarshalJSON sets the mark for the JSON value true alone.
func (m *plantMark) UnmarshalJSON(value []byte) error {
	*m = plantMark(string(value) == plantMarkSet)
	return nil
}

// plantReportRequest is the POST /conversations/<key>/plant-report body.
type plantReportRequest struct {
	Text string `json:"text"`
	// AlertRun plants the report as the post of an alert route's run: a
	// turn or a click under its root carries it with the alert runs'
	// incident source (lib.IncidentSourceAlert), as a turn under such a
	// post in a chat thread does. The gateway sets that one fixed word, and
	// the door takes no source of the caller. Absent, false or any other
	// value is a plant with no incident source (plantMark).
	AlertRun plantMark `json:"alertRun,omitempty"`
}

// plantReportResponse is its reply: the root the report is kept under,
// which a turn under it names in replyTo, the transcript entry's id, and
// AlertRun as the door kept it. A door from before the field answers
// without it, so a caller that asked for the mark and reads none knows
// that the plant has none.
type plantReportResponse struct {
	Conversation string `json:"conversation"`
	Root         string `json:"root"`
	MessageID    string `json:"messageId"`
	AlertRun     bool   `json:"alertRun,omitempty"`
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
	alertRun := bool(req.AlertRun)
	// Kept and recorded first, then the entry: a reader that sees the entry
	// can send the turn under it, or the click on it, at once. notePlant
	// runs as an argument of the post. This adapter's post returns no error
	// today; if it did, the plant would stay kept and recorded with no
	// transcript entry, and the record would drop it at its bound.
	keeper.KeepPlantedReport(key, root, req.Text, alertRun)
	messageID, err := a.PostNotifyFrame(key, a.notePlant(key, root), req.Text, root, true, false)
	if err != nil {
		injectError(w, http.StatusInternalServerError, "transcript entry: "+err.Error())
		return
	}
	a.log.Info("inject door planted a report", "conversation", key, "root", root, "bytes", len(req.Text), plantAlertRunLogKey, alertRun)
	writeJSON(w, http.StatusOK, plantReportResponse{Conversation: key, Root: root, MessageID: messageID, AlertRun: alertRun})
}

// injectPlant is one plant in a conversation's record
// (injectConversation.plants): the id of its post and the root that the door
// minted for it.
type injectPlant struct {
	messageID string
	root      string
}

// notePlant mints the id of a plant's post and records the plant under it
// (injectConversation.plants). The record drops its oldest plant at its
// bound.
func (a *InjectAdapter) notePlant(key, root string) string {
	a.mu.Lock()
	defer a.mu.Unlock()
	conv := a.conversationLocked(key)
	a.nextID = a.nextID + 1
	messageID := injectMessageIDPrefix + strconv.Itoa(a.nextID)
	conv.plants = append(conv.plants, injectPlant{messageID: messageID, root: root})
	if len(conv.plants) > injectMaxEntries {
		conv.plants = conv.plants[len(conv.plants)-injectMaxEntries:]
	}
	return messageID
}

// clickedRoot is the root of the plant that a click names
// (injectRequest.Clicked), or the reason why the door refuses the click. The
// door knows a plant from its own record alone, not from the form of a root:
// a post of a turn, a post of the notify route and a plant of another
// conversation are in no record of this conversation. The door asks the
// report keeper nothing, so a click on a plant that the keeper forgot goes
// on to the gateway. On the platform route its turn carries no report
// (Gateway.relayedReport); on the session route the gateway opens no turn
// for it (Gateway.unreportedOptionClick): the text of a click that the
// door admits is a fixed option reply, so it is an option click there. A
// plant can be clicked more than one time: the door keeps no claim on it.
func (a *InjectAdapter) clickedRoot(key string, req injectRequest) (root, refusal string) {
	switch {
	case req.ReplyTo != "":
		return "", injectClickReplyToError
	case req.Intent != "":
		return "", injectClickIntentError
	case req.Profile != "" || len(req.Parameters) > 0:
		return "", injectClickProfileError
	case !chattext.IsOptionReply(req.Text):
		return "", injectClickTextError
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	if conv, ok := a.conversations[key]; ok {
		for _, p := range conv.plants {
			if p.messageID == req.Clicked {
				return p.root, ""
			}
		}
	}
	return "", injectClickNoPlantError
}
