package gateway

import (
	"encoding/json"
	"strings"
	"testing"
)

// choiceClickPayload is a tap on the question's first choice, in Slack's
// block_actions shape, from user in userTeam on the click's team, with its
// own action_ts, and its reply as the button's value and label, so each
// click is told apart, in its turn and in an answered line.
func choiceClickPayload(t *testing.T, user, userTeam, team, messageTS, actionTS, reply string) json.RawMessage {
	t.Helper()
	return buttonPayload(t, slackChoiceActionPrefix+"0", user, userTeam, team, messageTS, actionTS, reply)
}

// buttonPayload is choiceClickPayload for the button actionID.
func buttonPayload(t *testing.T, actionID, user, userTeam, team, messageTS, actionTS, reply string) json.RawMessage {
	t.Helper()
	raw, err := json.Marshal(map[string]any{
		"type":       "block_actions",
		"user":       map[string]any{"id": user, "team_id": userTeam},
		"team":       map[string]any{"id": team},
		"channel":    map[string]any{"id": "C1"},
		"container":  map[string]any{"type": "message", "message_ts": messageTS, "channel_id": "C1", "thread_ts": "40.0"},
		"trigger_id": "trig-" + actionTS,
		"message":    map[string]any{"ts": messageTS, "thread_ts": "40.0", "text": "Which one?", "blocks": json.RawMessage(uxQuestionBlocks)},
		"actions": []any{map[string]any{"type": "button", "action_id": actionID, "block_id": "a",
			"value": reply, "text": map[string]any{"type": "plain_text", "text": reply}, "action_ts": actionTS}},
	})
	if err != nil {
		t.Fatal(err)
	}
	return raw
}

// TestSlackChoiceClickFromAnUnlistedUserChangesNothing (conformance row A3): a
// choice click, through the Socket Mode pump as Slack sends it, from a member
// the allowlist doesn't name starts no turn and leaves the question's buttons
// alone; so does one whose payload names a listed member's user id from
// another workspace, which the allowlist would have to name by workspace. A
// listed member's click on the unlisted member's question, sent after both,
// is the turn and the one rewrite: a refused click doesn't spend the question.
// An unlisted member's press on one of the gateway's own buttons is refused
// the same way.
func TestSlackChoiceClickFromAnUnlistedUserChangesNothing(t *testing.T) {
	t.Parallel()
	c := startSlackClickRig(t)

	// The unlisted member's click claims its question until the gateway's
	// verdict, which refuses it with the once-per-sender notice and releases
	// the claim; the listed member clicks the same question after that notice,
	// so the refused click has not spent it. The other workspace's click, on a
	// question of its own, is refused in the adapter and claims nothing.
	c.deliver("Env-unlisted", choiceClickPayload(t, "U9", "T1", "T1", "50.0", "61.0", "NEG unlisted member"))
	waitFor(t, "the unlisted member's refusal notice", func() bool {
		c.api.mu.Lock()
		defer c.api.mu.Unlock()
		for _, p := range c.api.posted {
			if strings.Contains(p.text, "U9") {
				return true
			}
		}
		return false
	})
	// The verdict's word to the adapter follows the notice: wait for the
	// question's claim to go too.
	waitFor(t, "the refused click's claim on its question to go", func() bool {
		c.adapter.mu.Lock()
		defer c.adapter.mu.Unlock()
		return !c.adapter.uxLocked().claims["C1/50.0"]
	})
	c.deliver("Env-foreign", choiceClickPayload(t, "U1", "T2", "T2", "51.0", "62.0", "NEG other workspace"))
	// A press on one of the gateway's own buttons (#8959) takes no claim and
	// is the gateway's to answer: from another unlisted member it goes
	// through the same verification, which refuses it with that member's own
	// notice (once per sender, so a second member).
	c.deliver("Env-press", buttonPayload(t, slackGatewayChoiceActionPrefix+"0", "U8", "T1", "T1", "53.0", "64.0", "NEG unlisted press"))
	waitFor(t, "the unlisted presser's refusal notice", func() bool {
		c.api.mu.Lock()
		defer c.api.mu.Unlock()
		for _, p := range c.api.posted {
			if strings.Contains(p.text, "U8") {
				return true
			}
		}
		return false
	})
	c.deliver("Env-listed", choiceClickPayload(t, "U1", "T1", "T1", "50.0", "63.0", "Option A: restart"))

	// A refused click that had become a turn would be the first task on the
	// bus.
	origin := c.r.awaitTask(t, "platform")
	var m struct {
		Parts []struct {
			Text string `json:"text"`
		} `json:"parts"`
	}
	if err := json.Unmarshal(origin.Payload, &m); err != nil {
		t.Fatal(err)
	}
	var text strings.Builder
	for _, p := range m.Parts {
		text.WriteString(p.Text)
	}
	if got := text.String(); strings.Contains(got, "NEG") || !strings.Contains(got, "Option A: restart") {
		t.Fatalf("the first task's text = %q, want the listed member's click", got)
	}
	waitFor(t, "the listed member's click to rewrite the question", func() bool {
		c.api.mu.Lock()
		defer c.api.mu.Unlock()
		return len(c.api.updated) > 0
	})
	c.api.mu.Lock()
	defer c.api.mu.Unlock()
	if len(c.api.updated) != 1 {
		t.Fatalf("the question was rewritten %d times, want once, for the listed member: %+v", len(c.api.updated), c.api.updated)
	}
	// The answered line names the clicked button's label, and each click's
	// label is its own: the one rewrite is the listed member's.
	if u, blocks := c.api.updated[0], c.api.updatedBlocks[0]; u.ts != "50.0" || strings.Contains(blocks, "NEG") || !strings.Contains(blocks, "Option A: restart") {
		t.Fatalf("the rewrite = %+v with blocks %q, want the listed member's answer to question 50.0 alone", u, blocks)
	}
}
