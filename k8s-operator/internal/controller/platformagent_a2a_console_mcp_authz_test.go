/*
Copyright 2026.

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/

package controller

import (
	"testing"
	"time"
)

// TestConsoleMCPOffTheConfirmDoorOnARealServer is the refusal proof for the
// MCP server's console-mcp user, on the rendered config run by an embedded
// nats-server: console-mcp's publish on chat.console.*.in reaches a gateway
// subscribed there, and it reads the gateway's answer on chat.console.*.out;
// its refused publish on chat.console.*.confirm never reaches a gateway
// subscribed there (not only that the server logs the violation); and its
// subscribes on .confirm and on the retired console's inbox are refused.
func TestConsoleMCPOffTheConfirmDoorOnARealServer(t *testing.T) {
	creds := a2aFullCreds("d", "1")
	conf := string(buildA2ANATSConfigSecret(a2aTestAgent(), creds, a2aTestCalloutKeys(t), nil).Data["nats.conf"])
	s, log := a2aStartRenderedServer(t, conf)
	a2aProvisionLikeTheScript(t, s.ClientURL(), string(creds.Data["seed-password"]))
	mcp, _ := a2aConnectAs(t, s.ClientURL(), a2aConsoleMCPUser, string(creds.Data[a2aConsoleMCPPasswordKey]))
	gw, _ := a2aConnectAs(t, s.ClientURL(), "gateway", string(creds.Data["gateway-password"]))

	confirmSub, err := gw.SubscribeSync("chat.console.*.confirm")
	if err != nil {
		t.Fatal(err)
	}
	inSub, err := gw.SubscribeSync("chat.console.*.in")
	if err != nil {
		t.Fatal(err)
	}
	outSub, err := mcp.SubscribeSync("chat.console.tab-c.out")
	if err != nil {
		t.Fatal(err)
	}
	for _, nc := range []interface{ Flush() error }{gw, mcp} {
		if err := nc.Flush(); err != nil {
			t.Fatal(err)
		}
	}

	// Allowed: console-mcp's turn reaches the gateway's console adapter.
	if err := mcp.Publish("chat.console.tab-c.in", []byte(`{"messageId":"m1","text":"from mcp"}`)); err != nil {
		t.Fatal(err)
	}
	_ = mcp.Flush()
	if msg, err := inSub.NextMsg(2 * time.Second); err != nil {
		t.Fatalf("gateway did not receive console-mcp's message on chat.console.tab-c.in: %v", err)
	} else if string(msg.Data) != `{"messageId":"m1","text":"from mcp"}` {
		t.Fatalf("chat.console.tab-c.in from console-mcp delivered %q", msg.Data)
	}

	// Allowed: console-mcp reads the gateway's answer.
	if err := gw.Publish("chat.console.tab-c.out", []byte("answer")); err != nil {
		t.Fatal(err)
	}
	_ = gw.Flush()
	if _, err := outSub.NextMsg(2 * time.Second); err != nil {
		t.Fatalf("console-mcp did not receive on .out: %v (violations: %q)", err, log.subscriptionViolations(a2aConsoleMCPUser))
	}

	// Refused: console-mcp on the confirm door, either way, and on the
	// retired console's inbox.
	if err := mcp.Publish("chat.console.tab-c.confirm", []byte(`{"messageId":"c2","text":"open it"}`)); err != nil {
		t.Fatal(err)
	}
	_ = mcp.Flush()
	if !log.refusedPublish(a2aConsoleMCPUser, "chat.console.tab-c.confirm") {
		t.Error("no Publish Violation logged for console-mcp on chat.console.tab-c.confirm")
	}
	if msg, err := confirmSub.NextMsg(300 * time.Millisecond); err == nil {
		t.Errorf("console-mcp's confirm reached the gateway: %q", msg.Data)
	}
	for _, subject := range []string{"chat.console.*.confirm", "_INBOX.console.>"} {
		_, _ = mcp.SubscribeSync(subject)
		_ = mcp.Flush()
		if !log.refusedSubscribe(a2aConsoleMCPUser, subject) {
			t.Errorf("console-mcp could subscribe %s", subject)
		}
	}
}
