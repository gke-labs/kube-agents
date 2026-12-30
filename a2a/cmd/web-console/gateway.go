// The checks a request takes when the install lists ingress gateway hosts
// (webConsole.gateway in the chart). With no host listed none of this runs:
// the peer address is not consulted and the Host check is the loopback one.
//
// Each kind of address is accepted only on its own kind of connection. A
// loopback name is accepted from 127.0.0.1 or ::1, where a port-forward
// arrives, and a listed host from any other peer, so an ingress gateway that
// rewrites the authority to localhost is refused and a port-forward cannot use
// the ingress gateway's name.
package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"net"
	"net/http"
	"net/url"
	"regexp"
	"sort"
	"strings"
)

const (
	// envGatewayHosts carries the listed hosts, comma-separated.
	envGatewayHosts       = "GATEWAY_HOSTS"
	gatewayHostsSeparator = ","
	// gatewayHostsMax is the chart schema's limit, held here too so a
	// Deployment edited outside the chart with more hosts fails at start.
	gatewayHostsMax = 4

	headerForwardedProto  = "X-Forwarded-Proto"
	forwardedProtoListSep = ","
	schemeHTTPS           = "https"
	schemeHTTP            = "http"
	// What the refusal log says of an X-Forwarded-Proto that is neither.
	forwardedProtoAbsent = "absent"
	forwardedProtoOther  = "other"
	headerHSTS           = "Strict-Transport-Security"
	// One day and no includeSubDomains: the pin lapses by itself after the
	// setting is removed.
	hstsOneDay = "max-age=86400"

	// refusedValueLogMax bounds a refused Host, Origin or header value in
	// the log line.
	refusedValueLogMax = 120

	loopbackPeerV4 = "127.0.0.1"
	loopbackPeerV6 = "::1"

	// envGatewaySignOutURL carries webConsole.gateway.signOutUrl: where the
	// page's "Sign out" link goes to end the ingress gateway's session.
	envGatewaySignOutURL = "GATEWAY_SIGN_OUT_URL"
	// gatewaySignOutURLMax is the chart schema's limit.
	gatewaySignOutURLMax = 2048

	// envGatewayAdminSubjects carries webConsole.gateway.adminSubjects as a
	// JSON list of verified token subjects permitted to call mutating
	// configuration routes over the ingress gateway. JSON rather than a
	// separated list: a subject may hold a comma (an X.509 or LDAP name).
	envGatewayAdminSubjects = "GATEWAY_ADMIN_SUBJECTS"
	// gatewayAdminSubjectsSetting is the setting's name in a refusal and a
	// log line.
	gatewayAdminSubjectsSetting = "webConsole.gateway.adminSubjects"
	// gatewayAdminRefusalDetail answers a configuration route on a listed
	// host that requireAdminOnGateway refuses, naming both settings.
	gatewayAdminRefusalDetail = "Configuration changes through the ingress gateway need " + identityTokenSetting +
		" and the signed-in subject listed in " + gatewayAdminSubjectsSetting + "."
	// gatewayAdminRefusalCode is the refusal's error code.
	gatewayAdminRefusalCode = "admin_required"
)

type subjectContextKeyType struct{}

var subjectContextKey = subjectContextKeyType{}

func withRequestSubject(ctx context.Context, subject string) context.Context {
	return context.WithValue(ctx, subjectContextKey, subject)
}

func requestSubject(ctx context.Context) string {
	s, _ := ctx.Value(subjectContextKey).(string)
	return s
}

func parseGatewayAdminSubjects(raw string) (map[string]bool, error) {
	if strings.TrimSpace(raw) == "" {
		return nil, nil
	}
	var entries []string
	if err := json.Unmarshal([]byte(raw), &entries); err != nil {
		return nil, fmt.Errorf("%s is not a JSON list of subjects: %w", envGatewayAdminSubjects, err)
	}
	admins := make(map[string]bool, len(entries))
	for _, entry := range entries {
		if entry == "" {
			return nil, fmt.Errorf("%s holds an empty subject", envGatewayAdminSubjects)
		}
		admins[entry] = true
	}
	if len(admins) == 0 {
		return nil, nil
	}
	return admins, nil
}

// gatewayHostPattern is one exact host name: lowercase DNS labels, no scheme,
// no path, no wildcard, no trailing dot, no port.
var gatewayHostPattern = regexp.MustCompile(`^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*$`)

// gatewaySignOutURLPattern is a path that starts with exactly one slash, or an
// https URL without user information: printable ASCII only, no space, no
// backslash and no dollar sign. The chart writes the value into the container
// env, where Kubernetes expands $(NAME) to another variable and $$ to $, so a
// value with a dollar sign could reach the console rewritten. The https URL's
// host is gatewayHostPattern's labels in either case, so a single label and
// an IPv4 address pass and a trailing dot does not; its port, if any, is 1 to
// 65535 with no leading zero. Each character class names its punctuation one
// by one, and \x60 is the backtick. The chart schema and the page hold the
// same pattern.
var gatewaySignOutURLPattern = regexp.MustCompile(`^(/([A-Za-z0-9!"#%&'()*+,.:;<=>?@\[\]^_\x60{|}~-][A-Za-z0-9!"#%&'()*+,./:;<=>?@\[\]^_\x60{|}~-]*)?|https://[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*(:([1-9][0-9]{0,3}|[1-5][0-9]{4}|6[0-4][0-9]{3}|65[0-4][0-9]{2}|655[0-2][0-9]|6553[0-5]))?([/?#][A-Za-z0-9!"#%&'()*+,./:;<=>?@\[\]^_\x60{|}~-]*)?)$`)

// parseGatewaySignOutURL returns the sign-out address, or none when the value
// is unset. A value the page may not link to is an error, and the console
// refuses to start on it as it does on a bad host list.
func parseGatewaySignOutURL(raw string) (string, error) {
	if raw == "" {
		return "", nil
	}
	if len(raw) > gatewaySignOutURLMax || !gatewaySignOutURLPattern.MatchString(raw) {
		return "", fmt.Errorf("%s=%q is not a path that starts with one / or an https:// URL, of at most %d characters and with no $",
			envGatewaySignOutURL, bounded(raw), gatewaySignOutURLMax)
	}
	return raw, nil
}

// parseGatewayHosts reads the listed hosts and refuses an entry that is not
// an exact host name, a loopback name or an IP address. The chart's schema
// and template are stricter on spellings (a short-form IPv4 address, a
// repeated entry, an entry's length).
func parseGatewayHosts(raw string) (map[string]bool, error) {
	entries := splitList(raw, gatewayHostsSeparator)
	if len(entries) == 0 {
		return nil, nil
	}
	if len(entries) > gatewayHostsMax {
		return nil, fmt.Errorf("%s lists %d hosts; at most %d", envGatewayHosts, len(entries), gatewayHostsMax)
	}
	hosts := make(map[string]bool, len(entries))
	for _, entry := range entries {
		switch {
		case loopbackHosts[hostOnly(entry)]:
			return nil, fmt.Errorf("%s entry %q is a loopback name", envGatewayHosts, entry)
		case net.ParseIP(entry) != nil:
			return nil, fmt.Errorf("%s entry %q is an IP address", envGatewayHosts, entry)
		case !gatewayHostPattern.MatchString(entry):
			return nil, fmt.Errorf("%s entry %q is not a plain lowercase host name without a port", envGatewayHosts, entry)
		}
		hosts[entry] = true
	}
	return hosts, nil
}

// listedHost reports whether the whole Host value, ignoring case, is a listed
// host. A Host that carries any port does not match.
func (s *server) listedHost(host string) bool {
	return s.cfg.GatewayHosts[strings.ToLower(host)]
}

// loopbackPeer reports whether the connection's peer is 127.0.0.1 or ::1,
// after an IPv4-mapped IPv6 address is unmapped. 127.0.0.6, where an Istio
// sidecar passes traffic on from, is not one of the two.
func loopbackPeer(remoteAddr string) bool {
	host, _, err := net.SplitHostPort(remoteAddr)
	if err != nil {
		host = remoteAddr
	}
	ip := net.ParseIP(host)
	if ip == nil {
		return false
	}
	if v4 := ip.To4(); v4 != nil {
		return v4.String() == loopbackPeerV4
	}
	return ip.String() == loopbackPeerV6
}

// forwardedProtoSeen names a refused X-Forwarded-Proto value for the log by
// one of three fixed words, so no header text reaches the log.
func forwardedProtoSeen(proto string) string {
	switch proto {
	case "":
		return forwardedProtoAbsent
	case schemeHTTP:
		return schemeHTTP
	}
	return forwardedProtoOther
}

// lastForwardedProto is the value the nearest proxy wrote, from the
// X-Forwarded-Proto header's values.
func lastForwardedProto(values []string) string {
	if len(values) == 0 {
		return ""
	}
	parts := strings.Split(values[len(values)-1], forwardedProtoListSep)
	return strings.ToLower(strings.TrimSpace(parts[len(parts)-1]))
}

// errOriginRefused is what checkGatewayOrigin returns; the caller answers
// with the same cross-origin refusal either way.
var errOriginRefused = errors.New("origin refused")

// checkGatewayOrigin holds a POST on a listed host to an https Origin for
// that host. A browser sends Origin on every POST a page makes.
func checkGatewayOrigin(origin, host string) error {
	if origin == "" {
		return errOriginRefused
	}
	u, err := url.Parse(origin)
	if err != nil || u.Scheme != schemeHTTPS || !strings.EqualFold(u.Host, host) {
		return errOriginRefused
	}
	return nil
}

// serveGateway is requireLocalHost with hosts listed.
func (s *server) serveGateway(w http.ResponseWriter, r *http.Request, next http.Handler) {
	fromLoopback := loopbackPeer(r.RemoteAddr)
	switch {
	case loopbackHosts[hostOnly(r.Host)]:
		if !fromLoopback {
			s.refuseGateway(w, r, "loopback_host_off_loopback", "host", r.Host,
				"A loopback name is answered on a port-forward only.")
			return
		}
		// A port-forward: served as with no host listed, and not logged.
		next.ServeHTTP(w, r)
	case s.listedHost(r.Host):
		// On every answer on a listed host, a refusal included.
		w.Header().Set(headerHSTS, hstsOneDay)
		if fromLoopback {
			s.refuseGateway(w, r, "listed_host_on_loopback", "host", r.Host,
				"This address is answered through the ingress gateway only. Use localhost on a port-forward.")
			return
		}
		if proto := lastForwardedProto(r.Header.Values(headerForwardedProto)); proto != schemeHTTPS {
			s.refuseGateway(w, r, "not_https", headerForwardedProto, forwardedProtoSeen(proto),
				"The web console answers this address over https only: the ingress gateway must set "+headerForwardedProto+" to https.")
			return
		}
		subject := ""
		if s.identity != nil {
			var err error
			if subject, err = s.identity.verify(r.Context(), r.Header.Get(s.identity.cfg.Header)); err != nil {
				s.refuseIdentity(w, r, err)
				return
			}
			r = r.WithContext(withRequestSubject(r.Context(), subject))
		}
		rec := &statusRecorder{ResponseWriter: w, status: http.StatusOK}
		next.ServeHTTP(rec, r)
		if s.identity != nil {
			log.Printf(logPrefix+"gateway request method=%s path=%q host=%q status=%d peer=%s subject=%q", // #nosec G706 -- the method is a token net/http parsed, the peer is the parsed remote address, and every other request value is %q-quoted
				r.Method, r.URL.Path, strings.ToLower(r.Host), rec.status, peerHost(r.RemoteAddr), bounded(subject))
			return
		}
		log.Printf(logPrefix+"gateway request method=%s path=%q host=%q status=%d peer=%s", // #nosec G706 -- the method is a token net/http parsed, the peer is the parsed remote address, and every other request value is %q-quoted
			r.Method, r.URL.Path, strings.ToLower(r.Host), rec.status, peerHost(r.RemoteAddr))
	default:
		s.refuseGateway(w, r, "host_not_allowed", "host", r.Host,
			"The web console answers on localhost through kubectl port-forward, and through the ingress gateway on: "+
				strings.Join(s.gatewayHostList(), ", ")+".")
	}
}

// requireAdminOnGateway enforces per-user authorization and audit logging on
// mutating configuration routes when reached through a listed ingress gateway
// host. Localhost port-forward requests bypass this check.
func (s *server) requireAdminOnGateway(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !s.listedHost(r.Host) {
			next.ServeHTTP(w, r)
			return
		}
		subject := requestSubject(r.Context())
		switch {
		case s.identity == nil:
			s.refuseGateway(w, r, gatewayAdminRefusalCode, "missing", identityTokenSetting, gatewayAdminRefusalDetail)
			return
		case len(s.cfg.GatewayAdminSubjects) == 0:
			s.refuseGateway(w, r, gatewayAdminRefusalCode, "missing", gatewayAdminSubjectsSetting, gatewayAdminRefusalDetail)
			return
		case subject == "" || !s.cfg.GatewayAdminSubjects[subject]:
			s.refuseGateway(w, r, gatewayAdminRefusalCode, "subject", subject, gatewayAdminRefusalDetail)
			return
		}
		log.Printf(logPrefix+"gateway mutation method=%s path=%q host=%q peer=%s subject=%q", // #nosec G706 -- method is a token net/http parsed, peer is parsed remote address, and all other values are %q-quoted
			r.Method, r.URL.Path, strings.ToLower(r.Host), peerHost(r.RemoteAddr), bounded(subject))
		next.ServeHTTP(w, r)
	})
}

// refuseGateway answers 403 and logs the refusal with the refused value,
// bounded in length.
func (s *server) refuseGateway(w http.ResponseWriter, r *http.Request, code, what, value, detail string) {
	log.Printf(logPrefix+"gateway refusal reason=%s method=%s path=%q %s=%q peer=%s", // #nosec G706 -- the method is a token net/http parsed, the peer is the parsed remote address, and every other request value is %q-quoted
		code, r.Method, r.URL.Path, strings.ToLower(what), bounded(value), peerHost(r.RemoteAddr))
	writeError(w, http.StatusForbidden, code, detail)
}

// refuseIdentity answers a request whose login token did not pass: 403 for a
// verdict against the token, 503 where no verdict could be reached. Either
// way nothing is served, the message names the setting, and the log line
// carries the reason and never the token.
func (s *server) refuseIdentity(w http.ResponseWriter, r *http.Request, err error) {
	status, code := http.StatusForbidden, "identity_token_refused"
	if errors.Is(err, errTokenUnchecked) {
		status, code = http.StatusServiceUnavailable, "identity_token_unchecked"
	}
	log.Printf(logPrefix+"gateway refusal reason=%s method=%s path=%q detail=%q peer=%s", // #nosec G706 -- the method is a token net/http parsed, the peer is the parsed remote address, and every other request value is %q-quoted
		code, r.Method, r.URL.Path, err.Error(), peerHost(r.RemoteAddr))
	writeError(w, status, code, "The web console checks the ingress gateway's login token ("+identityTokenSetting+"): "+err.Error()+".")
}

func (s *server) gatewayHostList() []string {
	hosts := make([]string, 0, len(s.cfg.GatewayHosts))
	for h := range s.cfg.GatewayHosts {
		hosts = append(hosts, h)
	}
	sort.Strings(hosts)
	return hosts
}

func bounded(v string) string {
	if len(v) > refusedValueLogMax {
		return v[:refusedValueLogMax]
	}
	return v
}

func peerHost(remoteAddr string) string {
	if host, _, err := net.SplitHostPort(remoteAddr); err == nil {
		return host
	}
	return remoteAddr
}

// statusRecorder keeps the status a handler wrote, for the request log line.
// Unwrap lets http.ResponseController reach the connection for a stream.
type statusRecorder struct {
	http.ResponseWriter
	status int
}

func (r *statusRecorder) WriteHeader(status int) {
	r.status = status
	r.ResponseWriter.WriteHeader(status)
}

func (r *statusRecorder) Unwrap() http.ResponseWriter { return r.ResponseWriter }

func callerSubject(r *http.Request) string {
	return requestSubject(r.Context())
}
