package hermesbridge

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"github.com/gke-labs/kube-agents/a2a/capability"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"strings"
	"syscall"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// The conversation route: before a task's first turn on the API executor, the bridge
// records which gateway conversation its Hermes session answers, in the
// pod's session-kv store (agents/platform/scripts/session_kv_server.py, PUT
// /v1/sessions/{id}/route). A kanban card the turn files subscribes to the
// API server and this session id; deploy/docker/patches/kanban_event_routing.py
// swaps in the recorded route, and the kanban notifier posts the card's report
// with `a2a notify --conversation`, which the gateway accepts only for the
// conversation whose session record carries this context id. Without the
// route the card's report reaches nobody once the turn has answered.
const (
	// DefaultRouteURL is the session-kv server, on loopback in the same pod.
	DefaultRouteURL = "http://127.0.0.1:8699"
	// RouteKeyEnv names the variable holding session-kv's bearer, which the
	// bridge sidecar inherits from the platform-agent container's env.
	RouteKeyEnv = "SESSION_KV_API_KEY"
	// routePathFormat is the route endpoint under the server.
	routePathFormat = "/v1/sessions/%s/route"
	// routeTimeout bounds the PUT: the turn waits on it, and the store is
	// local.
	routeTimeout = 5 * time.Second
	// routeErrorTailBytes bounds the server's refusal quoted in the log.
	routeErrorTailBytes = 200
	// routeMemoryMax bounds the sessions whose last recorded route the
	// bridge remembers; past it the memory is cleared, and a failed PUT is
	// then reported as lost, as it is after a restart.
	routeMemoryMax = 4096
	// routeMemoryTTL is how long a remembered record is trusted to still be
	// in the store. session-kv prunes a route row 14 days after its last
	// write (CLEANUP_TTL_DAYS in session_kv_server.py), and only a successful
	// PUT refreshes it, so a day leaves a wide margin.
	routeMemoryTTL = 24 * time.Hour
	// routeLostNote follows a completed answer whose route could not be
	// recorded, when the task filed a card (or the bridge, untraced, cannot
	// tell), so the user is told rather than left waiting for a card's
	// answer that cannot arrive. A chat turn ends at its acknowledgement and
	// the task may have filed several cards, hence "any"; a console turn
	// waits on its cards (waitsForCardsInTurn), so only one still running is
	// lost, hence "still running". It is user text (.agents/rules/chat_ux.md): it names no card
	// or route, and its next step needs no route, since a later turn answers
	// a question about the work from the board, and files no second card.
	routeLostNote = "\n\nI couldn't save this conversation's details, so the result of any work I started that's still running won't be posted here on its own. If you need it, ask me about it later."
)

// routePlatforms maps a gateway conversation key's prefix to the platform name
// the agent side spells it with (Hermes's, and lib's NotifyPlatform names).
// The inject door's route is recorded only on an eval install
// (injectRoutePrefix, routeForWith). A conversation on any other door (the A2A
// door, Discord) has no chat notify route; identityRouteFor records an identity-only route for
// doors that still carry speaker or audience context.
var routePlatforms = map[string]string{
	"gchat:":           lib.NotifyPlatformGchat,
	"slack:":           lib.NotifyPlatformSlack,
	"teams:":           lib.NotifyPlatformTeams,
	consoleRoutePrefix: lib.NotifyPlatformConsole,
}

// consoleRoutePrefix is the console conversation's key prefix, the one route
// that carries its task (conversationRoute.TaskID).
const consoleRoutePrefix = "console:"

// injectRoutePrefix is the eval harness's inject door's conversation key
// prefix (a2a/gateway/inject.go, injectKeyPrefix). Its route is recorded only
// on a bridge armed for it (Config.InjectRoute): an eval install, where the
// gateway serves chat.notify.inject. Like the console's it carries its turn's
// task, so a card's report names the turn and the gateway keeps it by root.
const injectRoutePrefix = "inject:"

// NotifyConversationsEnv is the operator's list of the platforms whose
// gateway conversations a card reports back to (A2A_NOTIFY_CONVERSATIONS,
// rendered on the agent container and inherited by the bridge). The operator
// names lib.NotifyPlatformInject in it only under its eval flag
// (A2A_INJECT_BACKEND), so InjectRouteFromEnv is that flag as the bridge
// sees it.
const NotifyConversationsEnv = "A2A_NOTIFY_CONVERSATIONS"

// InjectRouteFromEnv reports whether A2A_NOTIFY_CONVERSATIONS names the
// inject platform: the switch for recording inject conversations' routes.
func InjectRouteFromEnv() bool {
	for _, name := range strings.Split(os.Getenv(NotifyConversationsEnv), ",") {
		if strings.TrimSpace(name) == lib.NotifyPlatformInject {
			return true
		}
	}
	return false
}

// a2aDoorRoutePrefix is the gateway's A2A door's conversation key prefix
// (a2a/gateway/a2adoor.go, a2aKeyPrefix): a client calling message/send,
// which has no thread for a card's post and reads the task's answer.
const a2aDoorRoutePrefix = "a2a:"

// waitsForCardsInTurn reports whether a turn holds its task open while the
// Kanban cards it filed run (waitForKanbanCards): a console or MCP turn, or
// an A2A door turn (#5180), or a task the gateway minted on another task's
// delegation (#8909). Console and door clients read the task's answer and
// have no thread for a card's post. A delegated child's answer is what the
// gateway hands the session that delegated, as its wake: ended at its
// acknowledgement, it handed over no result, and the session answered
// before the cards reported. Every other turn ends at the acknowledgement,
// as before the in-turn wait (#5170). On a chat turn with a recorded route a
// card's answer comes back through the chat.notify route; on a turn whose
// route was not recorded it cannot (routeLostNote says so); the eval inject
// lane gets none from the bridge.
func waitsForCardsInTurn(env *lib.Envelope) bool {
	return isConsoleOrigin(env) || hasConversationPrefix(env, a2aDoorRoutePrefix) || isDelegatedChild(env)
}

// isDelegatedChild reports whether env is a task the gateway minted on a
// session's delegation and asked to wait for its cards: its authority's via
// names the parent task and session and says waitCards (capability.Via),
// which the gateway sets on a session's single child alone, not on a
// batch's (whose children share this executor's session, one turn at a
// time). The gateway alone writes the via: only it may publish to this
// bridge's task subjects (the subject is the identity, the operator's
// identities), so a via read here is the gateway's. A via missing either
// name is not one the gateway writes.
func isDelegatedChild(env *lib.Envelope) bool {
	if env == nil {
		return false
	}
	via, err := capability.ViaFromAuthority(env.Authority)
	return err == nil && via != nil && via.WaitCards &&
		strings.TrimSpace(via.TaskID) != "" && strings.TrimSpace(via.Session) != ""
}

// hasConversationPrefix reports whether env's authority names a
// conversation starting with prefix.
func hasConversationPrefix(env *lib.Envelope, prefix string) bool {
	if env == nil {
		return false
	}
	auth, err := parseRouteAuthority(env)
	if err != nil {
		return false
	}
	return strings.HasPrefix(strings.TrimSpace(auth.Audience.Conversation), prefix)
}

func isConsoleOrigin(env *lib.Envelope) bool {
	if env == nil {
		return false
	}
	auth, err := parseRouteAuthority(env)
	if err != nil {
		return false
	}
	return strings.HasPrefix(strings.TrimSpace(auth.Audience.Conversation), consoleRoutePrefix)
}

// errNoChatConversation is an authority that names no chat conversation the
// notify route serves; nothing is recorded and nothing is wrong.
var errNoChatConversation = errors.New("no chat conversation to route to")

// errRouteDisabled is a bridge configured with no route store (RouteURL).
var errRouteDisabled = errors.New("no route store configured")

// conversationRoute is the PUT's body. Ask is the kind of the task's ask,
// a mark.ask token (askKind in chat.go): the kanban notifier keeps it marked
// on the chat messages its cards send while they run. UserID and ChatType
// carry the gateway's requester principal (hmac:<32-hex>) and audience kind
// ("dm" or "group") so the memory provider can isolate personal memory per
// user and fail closed in shared threads.
//
// TaskID, on a console conversation's route only, is the gateway task the
// turn runs: a card the turn files snapshots it, and its report names it
// (a2a notify --reply-to), so a console client can join the report to the
// turn. A chat conversation's route leaves it out.
type conversationRoute struct {
	Platform     string `json:"platform"`
	Conversation string `json:"conversation"`
	ContextID    string `json:"context_id"`
	Ask          string `json:"ask,omitempty"`
	TaskID       string `json:"task_id,omitempty"`
	UserID       string `json:"user_id,omitempty"`
	ChatType     string `json:"chat_type,omitempty"`
}

type routeAuthority struct {
	Audience struct {
		Conversation string `json:"conversation"`
		Kind         string `json:"kind"`
	} `json:"audience"`
	Requester struct {
		Principal  string `json:"principal"`
		Backend    string `json:"backend"`
		VerifiedBy string `json:"verifiedBy"`
	} `json:"requester"`
}

func parseRouteAuthority(env *lib.Envelope) (routeAuthority, error) {
	var auth routeAuthority
	if len(env.Authority) > 0 {
		if err := json.Unmarshal(env.Authority, &auth); err != nil {
			return routeAuthority{}, fmt.Errorf("authority unreadable: %w", err)
		}
	}
	return auth, nil
}

// routeFor reads the conversation the gateway's authority block names
// (audience.conversation, its session-record key), the platform it is on, and
// the speaker identity and audience kind for memory scoping.
func routeFor(env *lib.Envelope) (conversationRoute, error) {
	return routeForWith(env, false)
}

// routeForWith is routeFor with the inject door's conversations among the
// routed ones when inject is set (Config.InjectRoute), and never otherwise.
func routeForWith(env *lib.Envelope, inject bool) (conversationRoute, error) {
	auth, err := parseRouteAuthority(env)
	if err != nil {
		return conversationRoute{}, err
	}
	key := strings.TrimSpace(auth.Audience.Conversation)
	userID := strings.TrimSpace(auth.Requester.Principal)
	// A console route is recorded so its cards post back, but the console
	// door's credential is shared, so its principal is not a person.
	if hasSharedPrincipal(key, auth) {
		userID = ""
	}
	chatType := strings.TrimSpace(auth.Audience.Kind)
	for prefix, platform := range routePlatforms {
		if strings.HasPrefix(key, prefix) && len(key) > len(prefix) && env.ContextID != "" {
			route := conversationRoute{
				Platform:     platform,
				Conversation: key,
				ContextID:    env.ContextID,
				UserID:       userID,
				ChatType:     chatType,
			}
			if prefix == consoleRoutePrefix {
				route.TaskID = env.TaskID
			}
			return route, nil
		}
	}
	if inject && strings.HasPrefix(key, injectRoutePrefix) && len(key) > len(injectRoutePrefix) && env.ContextID != "" {
		return conversationRoute{
			Platform:     lib.NotifyPlatformInject,
			Conversation: key,
			ContextID:    env.ContextID,
			UserID:       userID,
			ChatType:     chatType,
			TaskID:       env.TaskID,
		}, nil
	}
	return conversationRoute{}, errNoChatConversation
}

// hasSharedPrincipal reports whether the gateway conversation or requester
// uses a shared credential across multiple callers (the console door's
// nats:console grant, or the inject and A2A static bearer-token doors where any
// token holder can self-assert an author/caller name). Personal memory must
// stay off for shared credentials so one caller's private memories never pool
// with or become readable by another's.
func hasSharedPrincipal(key string, auth routeAuthority) bool {
	if strings.HasPrefix(key, "console:") || strings.HasPrefix(key, "inject:") {
		return true
	}
	switch strings.TrimSpace(auth.Requester.Backend) {
	case "console", "inject", "a2a":
		return true
	}
	switch strings.TrimSpace(auth.Requester.VerifiedBy) {
	case "nats-grant", "inject-bearer", "a2a-bearer":
		return true
	}
	return false
}

// identityRouteFor extracts an identity-only record for doors without a chat
// notify route (such as the Google- or Entra-token A2A door, or Discord) when the gateway
// supplies a non-shared requester principal. Doors whose credential is shared
// across callers (console, inject, and static-token A2A) clear userID and do
// not record a user route, since any a2a-* session without a stored user_id
// already fails closed as an unattributable interactive conversation.
func identityRouteFor(env *lib.Envelope) (conversationRoute, bool) {
	auth, err := parseRouteAuthority(env)
	if err != nil {
		return conversationRoute{}, false
	}
	key := strings.TrimSpace(auth.Audience.Conversation)
	userID := strings.TrimSpace(auth.Requester.Principal)
	chatType := strings.TrimSpace(auth.Audience.Kind)
	if hasSharedPrincipal(key, auth) || key == "" || userID == "" || env.ContextID == "" {
		return conversationRoute{}, false
	}
	return conversationRoute{
		Conversation: key,
		ContextID:    env.ContextID,
		UserID:       userID,
		ChatType:     chatType,
	}, true
}

// recordRoute records env's conversation route against sessionID. It returns
// errNoChatConversation when there is none to record, and an error when the
// store refused or could not be reached, unless an earlier task of the same
// session recorded the same route: the store still holds it, so nothing is
// lost.
func (b *Bridge) recordRoute(ctx context.Context, sessionID string, env *lib.Envelope) error {
	if b.cfg.RouteURL == "" {
		return errRouteDisabled
	}
	route, err := routeForWith(env, b.cfg.InjectRoute)
	if err != nil {
		if errors.Is(err, errNoChatConversation) {
			if idRoute, ok := identityRouteFor(env); ok && b.recordedRoute(sessionID) != idRoute {
				if putErr := b.putRoute(ctx, sessionID, idRoute); putErr != nil {
					b.cfg.Logger.Warn("conversation identity PUT failed", "session", sessionID, "err", putErr)
				} else {
					b.rememberRoute(sessionID, idRoute)
				}
			}
		}
		return err
	}
	prompt, _ := promptFromMessage(env.Payload)
	route.Ask = askKind(prompt)
	if err := b.putRoute(ctx, sessionID, route); err != nil {
		// The ask is a reaction's kind, not what a card needs to report
		// back: an earlier record of the same conversation still routes it.
		// In a group conversation, the requester principal varies by speaker
		// while personal memory is disabled regardless, so an earlier group
		// record of the same conversation still holds.
		// A console route's task is not: a card filed now would report
		// naming the earlier turn, which its client cannot join to this one,
		// so a console route differing only in its task is lost, and the
		// answer says the card's report may not arrive.
		earlier := b.recordedRoute(sessionID)
		earlier.Ask = route.Ask
		if route.ChatType == "group" {
			earlier.UserID = route.UserID
		}
		if earlier == route {
			b.cfg.Logger.Warn("conversation route PUT failed; the session's earlier record of the same route stands",
				"session", sessionID, "err", err)
			return nil
		}
		return err
	}
	b.rememberRoute(sessionID, route)
	return nil
}

// rememberedRoute is a route this process recorded and when it did.
type rememberedRoute struct {
	route conversationRoute
	at    time.Time
}

// routeNow is the clock route memory is aged by; tests replace it.
var routeNow = time.Now

// recordedRoute is the route sessionID last recorded in this process within
// routeMemoryTTL, or the zero route.
func (b *Bridge) recordedRoute(sessionID string) conversationRoute {
	b.routesMu.Lock()
	defer b.routesMu.Unlock()
	r, ok := b.routes[sessionID]
	if !ok || routeNow().Sub(r.at) >= routeMemoryTTL {
		return conversationRoute{}
	}
	return r.route
}

// rememberRoute notes route as sessionID's recorded route, as of now.
func (b *Bridge) rememberRoute(sessionID string, route conversationRoute) {
	b.routesMu.Lock()
	defer b.routesMu.Unlock()
	if b.routes == nil || len(b.routes) >= routeMemoryMax {
		b.routes = make(map[string]rememberedRoute)
	}
	b.routes[sessionID] = rememberedRoute{route: route, at: routeNow()}
}

// putRoute writes route against sessionID in the store.
func (b *Bridge) putRoute(ctx context.Context, sessionID string, route conversationRoute) error {
	return b.putSessionRecord(ctx, fmt.Sprintf(routePathFormat, url.PathEscape(sessionID)), route)
}

// storeStatusError is a non-2xx answer from the session-kv store.
type storeStatusError struct {
	status int
	detail string
}

func (e *storeStatusError) Error() string {
	return fmt.Sprintf("HTTP %d: %s", e.status, e.detail)
}

// putSessionRecord PUTs body as JSON to path under the session-kv store.
func (b *Bridge) putSessionRecord(ctx context.Context, path string, body any) error {
	if strings.TrimSpace(b.cfg.RouteKey) == "" {
		return fmt.Errorf("%s is not set", RouteKeyEnv)
	}
	raw, err := json.Marshal(body)
	if err != nil {
		return err
	}
	target := strings.TrimRight(b.cfg.RouteURL, "/") + path
	resp, cancel, err := b.storeDo(ctx, routeTimeout, func(ctx context.Context) (*http.Request, error) {
		req, err := http.NewRequestWithContext(ctx, http.MethodPut, target, bytes.NewReader(raw))
		if err != nil {
			return nil, err
		}
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("Authorization", "Bearer "+b.cfg.RouteKey)
		return req, nil
	})
	if err != nil {
		return err
	}
	defer cancel()
	defer resp.Body.Close()
	if resp.StatusCode < 200 || resp.StatusCode > 299 {
		tail, _ := io.ReadAll(io.LimitReader(resp.Body, routeErrorTailBytes))
		return &storeStatusError{status: resp.StatusCode, detail: strings.TrimSpace(string(tail))}
	}
	return nil
}

// storeDo sends a session-kv request that build makes for each attempt,
// each under its own timeout, and retries a refused connection every
// apiConnectRetryInterval for up to Config.APIConnectRetry while ctx lasts
// (#7226). The store runs in the platform-agent container: a task the bridge
// takes before it listens (one queued while the pod rolled, or one taken
// while that container restarts) would otherwise lose its route, origin and
// pushed report at the first refusal, while the turn itself waits for the
// API server under the same rule (sendAPI). A refused connection never
// reached the store, so retrying it writes nothing twice; any other error,
// a timeout included, is returned at once. A store refused for a whole
// window is marked down (Bridge.storeDown), and requests then try once until
// one reaches it, so a store that has died while the container runs on
// costs one window rather than one per task; while the API server refuses
// as well, the container is restarting and the retry goes on as before
// (apiServerRefusing). The caller closes the body and
// then calls the returned cancel.
func (b *Bridge) storeDo(ctx context.Context, timeout time.Duration, build func(context.Context) (*http.Request, error)) (*http.Response, context.CancelFunc, error) {
	giveUp := time.Now().Add(b.cfg.APIConnectRetry)
	for {
		attemptCtx, cancel := context.WithTimeout(ctx, timeout)
		req, err := build(attemptCtx)
		if err != nil {
			cancel()
			return nil, nil, err
		}
		resp, err := b.routeClient.Do(req)
		if err == nil {
			if b.storeDown.Swap(false) {
				b.cfg.Logger.Info("the session store is answering again")
			}
			return resp, cancel, nil
		}
		cancel()
		if !errors.Is(err, syscall.ECONNREFUSED) {
			return nil, nil, err
		}
		if b.storeDown.Load() {
			if !b.apiServerRefusing() {
				return nil, nil, err
			}
			// The API server, which starts after the store in the same
			// container, refuses too: the container is restarting, so the
			// store is coming back, not dead.
			b.storeDown.Store(false)
			b.cfg.Logger.Info("the agent container is restarting; retrying the session store")
		}
		if time.Now().After(giveUp) {
			// Marked down only with the API server up: a container still
			// restarting gets the full retry on its next request too.
			if b.apiServerRefusing() {
				b.cfg.Logger.Info("the session store refused connections for the whole retry window while the agent container restarts; the next request retries in full",
					"window", b.cfg.APIConnectRetry, "err", err)
			} else {
				b.storeDown.Store(true)
				b.cfg.Logger.Warn("the session store refused connections for the whole retry window; later requests try once until it answers",
					"window", b.cfg.APIConnectRetry, "err", err)
			}
			return nil, nil, err
		}
		select {
		case <-ctx.Done():
			return nil, nil, err
		case <-time.After(apiConnectRetryInterval):
		}
	}
}

// apiDefaultPorts are the ports an API URL without one names, by scheme.
var apiDefaultPorts = map[string]string{apiURLSchemeHTTP: "80", apiURLSchemeHTTPS: "443"}

// apiDialAddr is the host:port an API URL is served on, its scheme's
// default port when it names none.
func apiDialAddr(apiURL string) (string, bool) {
	u, err := url.Parse(apiURL)
	if err != nil || u.Hostname() == "" {
		return "", false
	}
	port := u.Port()
	if port == "" {
		port = apiDefaultPorts[u.Scheme]
	}
	if port == "" {
		return "", false
	}
	return net.JoinHostPort(u.Hostname(), port), true
}

// apiServerRefusing reports whether a connection to the API server is
// refused, which tells a restarting agent container (the store and the API
// server both down) from a session-kv process that died while the container
// runs on (the API server up). Anything else, an unparsable URL included,
// reads as not refusing.
func (b *Bridge) apiServerRefusing() bool {
	addr, ok := apiDialAddr(b.cfg.APIURL)
	if !ok {
		return false
	}
	conn, err := net.DialTimeout("tcp", addr, apiConnectRetryInterval)
	if err == nil {
		_ = conn.Close()
		return false
	}
	return errors.Is(err, syscall.ECONNREFUSED)
}

// The session's origin (docs/designs/proposal-origin.md §2.1): before a task's
// first turn the bridge records which door opened the session, once, under
// PUT /v1/sessions/{id}/origin; session-kv answers 409 when the session
// already has a record, as a resumed session does. The origin values are the
// Session KV server's ORIGINS (agents/platform/scripts/session_kv_server.py),
// held to it by TestBackendOriginsArePinnedToTheSessionKVServer.
const (
	originPathFormat = "/v1/sessions/%s/origin"
	originChat       = "chat"
	originConsole    = "console"
	originAPI        = "api"

	// The gateway's door names (a2a/gateway: gchatBackend, slackBackend, ...).
	backendGchat     = "gchat"
	backendSlack     = "slack"
	backendTeams     = "teams"
	backendDiscord   = "discord"
	backendConsole   = "console"
	backendA2A       = "a2a"
	backendA2AGoogle = "a2a-google"
	backendA2AEntra  = "a2a-entra"
	backendInject    = "inject"

	// originPlatformGooglechat is gchat's origin platform in the chat metrics
	// label vocabulary (agents/chat/defaults/plugins/chat_metrics/metrics.py
	// HERMES_PLATFORM_LABELS), the one every origin writer uses.
	originPlatformGooglechat = "googlechat"
)

// errOriginExists is a session that already has its origin record.
var errOriginExists = errors.New("the session already has an origin record")

// sessionOrigin is the origin PUT's body.
type sessionOrigin struct {
	Origin   string `json:"origin"`
	Platform string `json:"platform,omitempty"`
}

// backendOrigins maps the gateway door a task came through
// (authority.requester.backend) to the session's origin. A chat door's
// platform is the ledger's platform label: Google Chat, Slack and Teams are
// spelled as the chat metrics labels spell them (HERMES_PLATFORM_LABELS has
// teams as teams), and Discord, which has no chat metrics label, keeps its
// backend name.
var backendOrigins = map[string]sessionOrigin{
	backendGchat:     {Origin: originChat, Platform: originPlatformGooglechat},
	backendSlack:     {Origin: originChat, Platform: backendSlack},
	backendTeams:     {Origin: originChat, Platform: backendTeams},
	backendDiscord:   {Origin: originChat, Platform: backendDiscord},
	backendConsole:   {Origin: originConsole},
	backendA2A:       {Origin: originAPI},
	backendA2AGoogle: {Origin: originAPI},
	backendA2AEntra:  {Origin: originAPI},
	backendInject:    {Origin: originAPI},
}

// putOrigin writes the session's origin record; errOriginExists when it has one.
func (b *Bridge) putOrigin(ctx context.Context, sessionID, origin, platform string) error {
	err := b.putSessionRecord(ctx, fmt.Sprintf(originPathFormat, url.PathEscape(sessionID)),
		sessionOrigin{Origin: origin, Platform: platform})
	var status *storeStatusError
	if errors.As(err, &status) && status.status == http.StatusConflict {
		return errOriginExists
	}
	return err
}

// recordOrigin records the origin env's door implies against sessionID. Best
// effort: a door with no mapping records nothing, an existing record is left,
// and a failed write is logged and ignored.
func (b *Bridge) recordOrigin(ctx context.Context, sessionID string, env *lib.Envelope) {
	if b.cfg.RouteURL == "" {
		return
	}
	auth, err := parseRouteAuthority(env)
	if err != nil {
		return
	}
	origin, ok := backendOrigins[strings.TrimSpace(auth.Requester.Backend)]
	if !ok {
		return
	}
	switch err := b.putOrigin(ctx, sessionID, origin.Origin, origin.Platform); {
	case errors.Is(err, errOriginExists):
		b.cfg.Logger.Debug("session origin already recorded", "session", sessionID)
	case err != nil:
		b.cfg.Logger.Warn("session origin not recorded", "session", sessionID, "err", err)
	}
}

// routeConversationOf is the conversation env's authority names, for a log
// line; "" when the authority names none or can't be read.
func routeConversationOf(env *lib.Envelope) string {
	auth, err := parseRouteAuthority(env)
	if err != nil {
		return ""
	}
	return strings.TrimSpace(auth.Audience.Conversation)
}
