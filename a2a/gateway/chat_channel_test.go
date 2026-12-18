package gateway

import (
	"context"
	"log/slog"
	"testing"

	"github.com/bwmarrin/discordgo"
)

// Each adapter's mark of a channel or space, which alone lets a conversation
// carry a title (#10221): a DM and a group DM never do, and neither does a
// conversation whose adapter can't tell.

func TestSlackMarksOnlyChannelsAsChannels(t *testing.T) {
	a := newTestSlackAdapter(&fakeSlackAPI{})
	for _, c := range []struct {
		name, channelType, channel, text string
		want                             bool
	}{
		{"im", "im", "D1", "hello", false},
		{"mpim", "mpim", "G1", "<@UBOT> hello", false},
		{"public channel", "channel", "C1", "<@UBOT> hello", true},
		{"private channel", "group", "G2", "<@UBOT> hello", true},
		{"unknown channel type", "", "C2", "<@UBOT> hello", false},
	} {
		msg, ok := a.inbound(context.Background(), slackMsg(c.channelType, c.channel, "U1", c.text, "10.1", ""))
		if !ok {
			t.Fatalf("%s: not delivered", c.name)
		}
		if msg.Channel != c.want {
			t.Errorf("%s: Channel = %v, want %v", c.name, msg.Channel, c.want)
		}
	}
}

func TestGchatMarksOnlySpacesAsChannels(t *testing.T) {
	a := newTestGchatAdapter(t)
	legacyRoom := gchatMsg("spaces/R1", "", "", "spaces/R1/threads/T1", "spaces/R1/messages/M4", "@Kage x", " x", "u1@example.com", "HUMAN")
	legacyRoom.Space.Type = "ROOM"
	for _, c := range []struct {
		name string
		ev   *gchatEvent
		want bool
	}{
		{"DIRECT_MESSAGE", gchatMsg("spaces/D1", "DIRECT_MESSAGE", "", "spaces/D1/threads/T1", "spaces/D1/messages/M1", "hi", "", "u1@example.com", "HUMAN"), false},
		{"GROUP_CHAT", gchatMsg("spaces/G1", "GROUP_CHAT", "", "", "spaces/G1/messages/M2", "@Kage x", " x", "u1@example.com", "HUMAN"), false},
		{"SPACE", gchatMsg("spaces/S1", "SPACE", "THREADED_MESSAGES", "spaces/S1/threads/T9", "spaces/S1/messages/M3", "@Kage x", " x", "u1@example.com", "HUMAN"), true},
		{"legacy ROOM (a space or a group chat)", legacyRoom, false},
	} {
		msg, reason := a.classify(c.ev)
		if reason != "" {
			t.Fatalf("%s: refused: %s", c.name, reason)
		}
		if msg.Channel != c.want {
			t.Errorf("%s: Channel = %v, want %v", c.name, msg.Channel, c.want)
		}
	}
}

func TestTeamsMarksOnlyChannelsAsChannels(t *testing.T) {
	a := newTestTeamsAdapter(t, "http://relay.invalid", testTeamsTenant)
	for i, c := range []struct {
		name, conversationType, conversation string
		want                                 bool
	}{
		{"channel", "channel", testTeamsChannel, true},
		{"groupChat", "groupChat", "19:groupchat0123@thread.v2", false},
		{"personal", "personal", testTeamsDM, false},
	} {
		act := testTeamsActivity("f:ch"+string(rune('0'+i)), "<at>Kage</at> hello")
		act["conversation"] = map[string]any{"id": c.conversation, "conversationType": c.conversationType, "tenantId": testTeamsTenant}
		msg, reason := a.classify(decodeTeamsActivity(t, act))
		if reason != "" {
			t.Fatalf("%s: refused: %s", c.name, reason)
		}
		if msg.Channel != c.want {
			t.Errorf("%s: Channel = %v, want %v", c.name, msg.Channel, c.want)
		}
	}
}

// Discord: a message with a guild is in a guild channel or thread; one with
// none is a DM, a group DM included.
func TestDiscordMarksOnlyGuildChannelsAsChannels(t *testing.T) {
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
		want                 bool
	}{
		{"guild thread", "g1", "th1", true},
		{"DM", "", "dm1", false},
	} {
		msg, ok := d.inbound(s, &discordgo.MessageCreate{Message: &discordgo.Message{ID: "m-" + c.channel, GuildID: c.guild, ChannelID: c.channel, Author: author, Content: "hello"}})
		if !ok {
			t.Fatalf("%s: not delivered", c.name)
		}
		if msg.Channel != c.want {
			t.Errorf("%s: Channel = %v, want %v", c.name, msg.Channel, c.want)
		}
	}
}
