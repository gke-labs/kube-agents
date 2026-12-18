package gateway

import (
	"context"
	"log/slog"
	"testing"

	"github.com/bwmarrin/discordgo"
)

// Each adapter's marks of a channel or space and of an open one, which
// decide whether a conversation carries a title (#10221): a DM and a group
// DM never do, a channel not known to be open only with titlePrivateChannels
// on, and a conversation whose adapter can't tell is taken as the narrower
// case.

// placed is how a conversation with msg's marks is titled: at the default
// switch, and with private channels titled.
type placed struct{ channel, open, titled, titledPrivate bool }

func placedOf(msg InboundMessage) placed {
	rec := &SessionRecord{Kind: msg.Kind}
	noteChannel(rec, msg)
	return placed{msg.Channel, msg.Open, chatTitledAt(rec, false), chatTitledAt(rec, true)}
}

var (
	placedOpen    = placed{channel: true, open: true, titled: true, titledPrivate: true}
	placedPrivate = placed{channel: true, titledPrivate: true}
	placedDirect  = placed{}
)

func TestTheTitleSwitchIsOffByDefault(t *testing.T) {
	if titlePrivateChannels {
		t.Fatal("titlePrivateChannels is on: private channels' titles wait on a decision")
	}
}

func TestSlackPlacesChannelsAndOpenChannels(t *testing.T) {
	a := newTestSlackAdapter(&fakeSlackAPI{})
	for _, c := range []struct {
		name, channelType, channel, text string
		want                             placed
	}{
		{"im", "im", "D1", "hello", placedDirect},
		{"mpim", "mpim", "G1", "<@UBOT> hello", placedDirect},
		{"public channel", "channel", "C1", "<@UBOT> hello", placedOpen},
		{"private channel", "group", "G2", "<@UBOT> hello", placedPrivate},
		{"unknown channel type", "", "C2", "<@UBOT> hello", placedDirect},
	} {
		msg, ok := a.inbound(context.Background(), slackMsg(c.channelType, c.channel, "U1", c.text, "10.1", ""))
		if !ok {
			t.Fatalf("%s: not delivered", c.name)
		}
		if got := placedOf(msg); got != c.want {
			t.Errorf("%s: %+v, want %+v", c.name, got, c.want)
		}
	}
}

func TestGchatPlacesSpacesAndOpenSpaces(t *testing.T) {
	a := newTestGchatAdapter(t)
	space := func(id, access, audience string) *gchatEvent {
		ev := gchatMsg("spaces/"+id, "SPACE", "THREADED_MESSAGES", "spaces/"+id+"/threads/T9", "spaces/"+id+"/messages/M3", "@Kage x", " x", "u1@example.com", "HUMAN")
		ev.Space.AccessSettings.AccessState = access
		ev.Space.AccessSettings.Audience = audience
		return ev
	}
	legacyRoom := gchatMsg("spaces/R1", "", "", "spaces/R1/threads/T1", "spaces/R1/messages/M4", "@Kage x", " x", "u1@example.com", "HUMAN")
	legacyRoom.Space.Type = "ROOM"
	legacyRoom.Space.AccessSettings.AccessState = "DISCOVERABLE"
	legacyRoom.Space.AccessSettings.Audience = "audiences/default"
	groupChat := gchatMsg("spaces/G1", "GROUP_CHAT", "", "", "spaces/G1/messages/M2", "@Kage x", " x", "u1@example.com", "HUMAN")
	groupChat.Space.AccessSettings.AccessState = "DISCOVERABLE"
	groupChat.Space.AccessSettings.Audience = "audiences/default"
	for _, c := range []struct {
		name string
		ev   *gchatEvent
		want placed
	}{
		{"DIRECT_MESSAGE", gchatMsg("spaces/D1", "DIRECT_MESSAGE", "", "spaces/D1/threads/T1", "spaces/D1/messages/M1", "hi", "", "u1@example.com", "HUMAN"), placedDirect},
		{"GROUP_CHAT, even marked discoverable", groupChat, placedDirect},
		{"SPACE discoverable to the organization", space("S1", "DISCOVERABLE", "audiences/default"), placedOpen},
		{"SPACE discoverable to a target audience", space("S4", "DISCOVERABLE", "audiences/aud-123"), placedPrivate},
		{"SPACE discoverable to no audience named", space("S5", "DISCOVERABLE", ""), placedPrivate},
		{"private SPACE", space("S2", "PRIVATE", "audiences/default"), placedPrivate},
		{"SPACE with no access settings", space("S3", "", ""), placedPrivate},
		{"legacy ROOM (a space or a group chat)", legacyRoom, placedDirect},
	} {
		msg, reason := a.classify(c.ev)
		if reason != "" {
			t.Fatalf("%s: refused: %s", c.name, reason)
		}
		if got := placedOf(msg); got != c.want {
			t.Errorf("%s: %+v, want %+v", c.name, got, c.want)
		}
	}
}

// Teams: a channel, whatever kind its activity names, is never open; a
// group chat and a personal chat are direct.
func TestTeamsPlacesChannelsNeverOpen(t *testing.T) {
	a := newTestTeamsAdapter(t, "http://relay.invalid", testTeamsTenant)
	for i, c := range []struct {
		name, conversationType, conversation, channelType string
		want                                              placed
	}{
		{"standard channel", "channel", testTeamsChannel, "standard", placedPrivate},
		{"private channel", "channel", testTeamsChannel, "private", placedPrivate},
		{"shared channel", "channel", testTeamsChannel, "shared", placedPrivate},
		{"untyped channel", "channel", testTeamsChannel, "untyped", placedPrivate},
		{"channel with no type", "channel", testTeamsChannel, "", placedPrivate},
		{"groupChat", "groupChat", "19:groupchat0123@thread.v2", "", placedDirect},
		{"personal", "personal", testTeamsDM, "", placedDirect},
	} {
		act := testTeamsActivity("f:ch"+string(rune('a'+i)), "<at>Kage</at> hello")
		act["conversation"] = map[string]any{"id": c.conversation, "conversationType": c.conversationType, "tenantId": testTeamsTenant}
		cd := map[string]any{"tenant": map[string]any{"id": testTeamsTenant}}
		if c.channelType != "" {
			cd["channel"] = map[string]any{"id": "19:x@thread.tacv2", "type": c.channelType}
		}
		act["channelData"] = cd
		msg, reason := a.classify(decodeTeamsActivity(t, act))
		if reason != "" {
			t.Fatalf("%s: refused: %s", c.name, reason)
		}
		if got := placedOf(msg); got != c.want {
			t.Errorf("%s: %+v, want %+v", c.name, got, c.want)
		}
	}
}

// Discord: a message with a guild is in a guild channel or thread, never
// known to be open; one with none is a DM, a group DM included.
func TestDiscordPlacesGuildChannelsNeverOpen(t *testing.T) {
	s, err := discordgo.New("Bot test")
	if err != nil {
		t.Fatal(err)
	}
	s.State.User = &discordgo.User{ID: "BOT"}
	if err := s.State.GuildAdd(&discordgo.Guild{ID: "g1"}); err != nil {
		t.Fatal(err)
	}
	if err := s.State.ChannelAdd(&discordgo.Channel{ID: "th1", GuildID: "g1", Type: discordgo.ChannelTypeGuildPublicThread}); err != nil {
		t.Fatal(err)
	}
	d := &DiscordAdapter{s: s, log: slog.Default()}
	author := &discordgo.User{ID: "1001"}
	for _, c := range []struct {
		name, guild, channel string
		want                 placed
	}{
		{"guild thread", "g1", "th1", placedPrivate},
		{"DM", "", "dm1", placedDirect},
	} {
		msg, ok := d.inbound(s, &discordgo.MessageCreate{Message: &discordgo.Message{ID: "m-" + c.channel, GuildID: c.guild, ChannelID: c.channel, Author: author, Content: "hello"}})
		if !ok {
			t.Fatalf("%s: not delivered", c.name)
		}
		if got := placedOf(msg); got != c.want {
			t.Errorf("%s: %+v, want %+v", c.name, got, c.want)
		}
	}
}
