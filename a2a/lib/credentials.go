package lib

import (
	"fmt"
	"os"
	"strings"

	"github.com/nats-io/nats.go"
	"github.com/nats-io/nkeys"
)

// WithUserPassword authenticates as one of the deployment's static per-role
// users and pins the inbox prefix that user is granted.
//
// Both halves are required, and the second one is the trap: push delivery and
// every JetStream API request come back on an inbox subject, and the
// deployment gives each user its own prefix (_INBOX.<user>.>) precisely so
// that no agent can subscribe to another's replies. nats.go's default inbox is
// _INBOX.<nuid>, which that grant does not cover - so a client that sets only
// the password authenticates fine, publishes fine, and then hangs on the first
// reply with an authorization violation the server logs and the client sees as
// a timeout. Every component dials through here so none of them has to
// rediscover that.
//
// This is the static path, and it is no longer the only one: KSATokenNATSOptions
// below is what a workload with a projected ServiceAccount token dials through,
// and it is what the callout resolves. Both are live. What is the same across
// them is the deny-by-default subject lists and the per-user inbox prefix - the
// trap above is identical whichever credential got you in.
func WithUserPassword(user, password string) ClientOption {
	return func(o *clientOptions) {
		if user == "" {
			return
		}
		o.natsOpts = append(o.natsOpts,
			nats.UserInfo(user, password),
			nats.CustomInboxPrefix("_INBOX."+user),
		)
	}
}

// The bus token contract, as the deployment spec states it and as the operator
// renders it: a projected ServiceAccount token, audience-bound to the bus, at a
// fixed path. The spawner writes this contract onto session pods and the worker
// adapter reads it back, so both sides take it from here.
const (
	// BusTokenAudience is the audience the callout demands. A token minted
	// for any other audience — a pod's default token above all — is refused,
	// which is what stops every readable token in the cluster from being a
	// bus credential.
	BusTokenAudience = "a2a-bus"

	// BusTokenPath is where the projected volume delivers the token.
	BusTokenPath = "/var/run/secrets/a2a-bus/token" // #nosec G101 -- a path, not a credential

	// EnvBusTokenFile lets a client be pointed at a token somewhere else
	// (local runs, tests). Unset means BusTokenPath.
	EnvBusTokenFile = "A2A_BUS_TOKEN_FILE" // #nosec G101 -- an env var name, not a credential

	// EnvBusUser carries the principal name the operator authenticated this
	// container as, for a client whose inbox owner is a fixed user rather
	// than its own pod name. The agent container is that client: the callout
	// resolves its ServiceAccount to the `agent` identity and grants
	// _INBOX.agent.>, and a client that does not pin a matching prefix
	// authenticates fine and then times out on every JetStream call. Reading
	// the name back from the render is what keeps the two from drifting; the
	// operator cannot import this package, so the literal is duplicated and
	// the rendered-config fixture is what holds them equal.
	EnvBusUser = "A2A_BUS_USER"

	// EnvPodName carries the pod's own name by the downward API. Under the
	// callout a session's grants are derived from the pod name the API
	// server attests, and the client has to pin the matching inbox prefix
	// itself — so it reads the name the kubelet wrote, not one it was told.
	EnvPodName = "A2A_POD_NAME"
)

// WithKSAToken authenticates with a projected ServiceAccount token read from
// path, and pins the inbox prefix _INBOX.<inboxOwner> that the callout grants
// the resulting principal.
//
// The file is read on every connect and reconnect, never cached. The kubelet
// rotates the projected token, and the deployment spec calls a bus restart a
// routine operation — a client that presented its first read forever would
// fail exactly then, with an Authorization Violation that reads like a
// revoked identity. The read happens inside nats.go's connect path, so a file
// that goes missing later surfaces as a failed reconnect attempt (retried on
// the library's backoff) rather than a crash; a file missing at the first
// connect is checked here and named, because that one is a misconfiguration.
//
// inboxOwner must be a single subject token: it becomes part of every reply
// subject, and a dot would split it into tokens the grant does not cover.
// For a session pod it is the pod's own name (EnvPodName), which is also the
// addressee and the thing the callout derived the grant from.
func WithKSAToken(path, inboxOwner string) ClientOption {
	return func(o *clientOptions) {
		opts, err := KSATokenNATSOptions(path, inboxOwner)
		if err != nil {
			o.err = err
			return
		}
		o.natsOpts = append(o.natsOpts, opts...)
	}
}

// KSATokenNATSOptions is the same thing as raw nats.go options, for a caller
// that also opens a plain nats.Conn.
//
// The worker adapter is that caller: it holds a lib client for validated
// publishes and a raw JetStream handle for its consumers, and the two are one
// principal on the bus. Building the options once means the second connection
// cannot end up with the token and not the inbox prefix — a combination that
// authenticates fine and then times out on every JetStream call, which is the
// worst failure shape in this system to read from the outside.
func KSATokenNATSOptions(path, inboxOwner string) ([]nats.Option, error) {
	if path == "" {
		return nil, fmt.Errorf("bus token: no token path")
	}
	if !ValidSubjectToken(inboxOwner) {
		return nil, fmt.Errorf("bus token: inbox owner %q is not a single subject token", inboxOwner)
	}
	if _, err := readToken(path); err != nil {
		return nil, fmt.Errorf("bus token: %w", err)
	}
	return []nats.Option{
		nats.TokenHandler(func() string {
			tok, err := readToken(path)
			if err != nil {
				// No logger here and no error return; an empty token is
				// refused by the server and the reconnect loop tries
				// again, which is the right shape for a transient
				// rotation race.
				return ""
			}
			return tok
		}),
		nats.CustomInboxPrefix("_INBOX." + inboxOwner),
	}, nil
}

// TaskConsumerStem names a profile worker's task connection: its inbox
// (_INBOX.<stem>) and its consumers (<stem>-origin and the rest). It is
// taskcred.ConsumerStem, which the callout grants by; the two are held equal
// by a test, because lib can't import taskcred.
func TaskConsumerStem(pod, task string) string {
	return pod + "_" + task
}

// TaskCredentialNATSOptions dials a profile worker's task connection (#3889,
// contract addendum 8): the pod's bus token in the token field, re-read on
// every connect like KSATokenNATSOptions, and the dispatcher's task
// credential in the password. The callout matches the credential to the pod
// the token attests and grants that one task's subjects, under the stem
// TaskConsumerStem(pod, task). The credential isn't the JWT field, which the
// server would echo into advisories.
func TaskCredentialNATSOptions(path, credential, pod, task string) ([]nats.Option, error) {
	switch {
	case path == "":
		return nil, fmt.Errorf("task connection: no bus token path")
	case credential == "":
		return nil, fmt.Errorf("task connection: no task credential")
	case !ValidSubjectToken(pod) || !ValidSubjectToken(task):
		return nil, fmt.Errorf("task connection: pod %q and task %q must each be one subject token", pod, task)
	}
	if _, err := readToken(path); err != nil {
		return nil, fmt.Errorf("task connection: %w", err)
	}
	return []nats.Option{
		nats.TokenHandler(func() string {
			tok, err := readToken(path)
			if err != nil {
				return ""
			}
			return tok
		}),
		nats.UserInfo("", credential),
		nats.CustomInboxPrefix("_INBOX." + TaskConsumerStem(pod, task)),
	}, nil
}

// WorkerKeyNATSOption presents a profile worker's key at each connect and
// reconnect: kp's public key in CONNECT's nkey field and, in sig, the server's
// nonce signed with kp. The bus admits one key for each profile pod, so the
// worker makes one key pair at its start and gives this option to each of its
// connections, beside the pod's bus token.
//
// It is an option of its own, not part of KSATokenNATSOptions or
// TaskCredentialNATSOptions, which other components share: a client with it
// can't connect to a server that sends no nonce (nats.ErrNkeysNotSupported).
// kp must be a user key pair with its seed, as nkeys.CreateUser makes one.
func WorkerKeyNATSOption(kp nkeys.KeyPair) (nats.Option, error) {
	if kp == nil {
		return nil, fmt.Errorf("worker key: no key pair")
	}
	public, err := kp.PublicKey()
	if err != nil {
		return nil, fmt.Errorf("worker key: %w", err)
	}
	if !nkeys.IsValidPublicUserKey(public) {
		return nil, fmt.Errorf("worker key: the key pair is not a user's")
	}
	// A key pair made from a public key alone can't sign the nonce.
	if _, err := kp.Sign(nil); err != nil {
		return nil, fmt.Errorf("worker key: the key pair can't sign: %w", err)
	}
	return nats.Nkey(public, kp.Sign), nil
}

// readToken reads and trims a token file. The kubelet writes the token with no
// trailing newline; a hand-written one may carry it, and a newline inside a
// CONNECT frame is a protocol error rather than an auth failure.
func readToken(path string) (string, error) {
	raw, err := os.ReadFile(path) // #nosec G304 -- the bus token mount (BusTokenPath or A2A_BUS_TOKEN_FILE)
	if err != nil {
		return "", fmt.Errorf("reading the bus token: %w", err)
	}
	tok := strings.TrimSpace(string(raw))
	if tok == "" {
		return "", fmt.Errorf("reading the bus token: %s is empty", path)
	}
	return tok, nil
}
