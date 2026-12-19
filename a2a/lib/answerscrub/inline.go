package answerscrub

import (
	"regexp"
	"slices"
	"sort"
	"strings"
	"unicode"
)

const (
	// lineQuotes counts four kinds of quote: " and ', plain and escaped.
	// The escaped kinds follow the plain ones.
	escapedQuoteKinds = 2
	quoteKinds        = 2 * escapedQuoteKinds
	// kvSeparators are the bytes inlineKVSecretPattern takes between a key
	// and its value.
	kvSeparators = "=:"
	// gluedKeyMaxLen bounds how long a key glued onto a token may be: the
	// credential keys text writes are well under it, and it bounds the key
	// tests run per token.
	gluedKeyMaxLen = 40
	// gluedKeyValueStops are the bytes that cannot start the value after a
	// glued key's separator (gluedKeySeparatorAt).
	gluedKeyValueStops = " \t\r\n=:"
)

var (
	// gluedKeyStems are the stems every strong key (strongSecretKey) holds, in
	// lower case: hasGluedKeyStem gates gluedKeyStart's key tests on them.
	gluedKeyStems = []string{"token", "secret", "pass", "authorization", "cookie", "key", "credential", "cred", "id_rsa", "id_ed25519", "id_ecdsa", "dockercfg", "dockerconfigjson", "certificate", "pem", "crt", "p12", "pfx", "dsn", "private"}

	inlineTokenValuePattern = regexp.MustCompile(`(?:gh[pousr]_[A-Za-z0-9_]{12,}|github_pat_[A-Za-z0-9_]{16,}|ya29\.[A-Za-z0-9._-]{16,}|1//[0-9A-Za-z_-]{20,}|AIza[A-Za-z0-9_-]{20,}|xox[abposr]-[A-Za-z0-9-]{10,}|(?:AKIA|ASIA)[A-Z0-9]{12,}|glpat-[A-Za-z0-9_-]{12,}|sk-[A-Za-z0-9_-]{16,}|r8_[A-Za-z0-9]{20,}|npm_[A-Za-z0-9]{20,}|pypi-[A-Za-z0-9_-]{20,}|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{5,})`)
	// A private-key armour header ends in "PRIVATE KEY-----" (PEM, OpenSSH,
	// PKCS#8, EC, RSA, DSA) or "PRIVATE KEY BLOCK-----" (PGP).
	pemPrivateKeyBlockPattern     = regexp.MustCompile(`(?is)-----BEGIN [A-Z0-9 _-]*PRIVATE KEY(?: BLOCK)?-----.*?-----END [A-Z0-9 _-]*PRIVATE KEY(?: BLOCK)?-----`)
	pemPrivateKeyOpenPattern      = regexp.MustCompile(`(?is)-----BEGIN [A-Z0-9 _-]*PRIVATE KEY(?: BLOCK)?-----.*`)
	inlineAuthSchemePrefixPattern = regexp.MustCompile(`(?i)^(Bearer|Basic|Token|ApiKey|Api-Key|Digest|Negotiate|AWS4-HMAC-SHA256|Mutual|OAuth)([ \t]+)`)
	// A credential after an HTTP auth scheme word wherever the word stands
	// (a header value, a curl -H argument, a JSON map, a header list's
	// value, a table row, prose), as authSchemeCredentialRedacted says.
	// Where an Authorization key stands in front, the key=value rule owns
	// the pair and redacts the value whatever its shape
	// (authHeaderKVLeadPattern).
	authSchemeCredentialPattern = regexp.MustCompile(`(?i)\b(Bearer|Basic|Token|ApiKey|Api-Key|Digest|Negotiate|NTLM|OAuth|Hawk|AWS4-HMAC-SHA256|Mutual)[ \t]+([^\s"'\x60,;)\]}>|]+)`)
	authHeaderKVLeadPattern     = regexp.MustCompile(`(?i)authorization\\?["']?[ \t]*[:=][ \t]*\\?["']?[ \t]*$`)
	// "Authorization", "<scheme> <credential>": a header setter call or a
	// header pair in code, the credential redacted whatever its shape.
	authHeaderPairPattern = regexp.MustCompile(`(?i)\b(?:proxy-)?authorization\\?["'][ \t]*,[ \t]*(?:\r?\n[ \t]*)?\\?["'](?:(?:Bearer|Basic|Token|ApiKey|Api-Key|Digest|Negotiate|NTLM|OAuth|Hawk|AWS4-HMAC-SHA256|Mutual)[ \t]+)?([^"'\\\r\n]+)`)
	// A URL's password is the userinfo by shape: everything between
	// scheme://user: and the @ a host follows, whatever bytes it holds (a
	// sub-delimiter, a path character, a raw @), to the last such @ in the
	// unbroken run. A URL with an @ later in its path after a port is
	// over-redacted, the safe side.
	inlineURLCredPattern = regexp.MustCompile(`([a-zA-Z][a-zA-Z0-9+.-]*://[^/\s:@"'\x60]*:)([^\s"\x60<>]+)@(?:\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9](?:[A-Za-z0-9._~%-]*[A-Za-z0-9])?)`)
	// A libpq password file entry, host:port:database:user:password, a
	// colon in a field escaped with a backslash. pgpassEntryRedacted tells
	// one from a timestamp or an IPv6 address.
	pgpassEntryPattern = regexp.MustCompile(`(?:^|[\s"'\x60=(])(\*|\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9_.-]+):(?:\*|[0-9]{1,5}):((?:[A-Za-z0-9_.$*-]|\\.)+):((?:[A-Za-z0-9_.$*-]|\\.)+):((?:[^\s"'\x60\\]|\\.)+)`)
	// The host field of an RFC 3339 timestamp, which a time range in an
	// answer (2026-10-28T03:56:05Z-03:59:15Z) puts where a host would be.
	timestampHostPattern    = regexp.MustCompile(`^[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt ][0-9]{2}$`)
	cliUserPassPattern      = regexp.MustCompile(`(?i)(\b(?:curl|wget|mysql|mysqldump|mariadb|mysqladmin|(?:docker|helm)\s+login)\b[^\r\n]*?\s(?:-u|--user)(?:=|[ \t]+)?)(["']?)([^"'\s:]+):([^"'\s]+)(["']?)`)
	cliAttachedPassPattern  = regexp.MustCompile(`(?i)(\b(?:mysql|mysqldump|mariadb|mysqladmin|sshpass|mongosh|mongo)\b[^\r\n]*?\s-p)("[^"\r\n]*"|'[^'\r\n]*'|[^\s"';|&]+)`)
	cliSpacedPassPattern    = regexp.MustCompile(`(?i)(\b(?:mysql|mysqldump|mariadb|mysqladmin|sshpass|mongosh|mongo|redis-cli|az\s+login|(?:docker|helm)\s+login)\b[^\r\n]*?\s-[pa][ \t]+)("[^"\r\n]*"|'[^'\r\n]*'|[^-\s"';|&][^\s"';|&]*)`)
	cliLDAPPassPattern      = regexp.MustCompile(`(?i)(\bldap(?:search|modify|add|delete|whoami|passwd|compare|exop|modrdn)\b[^\r\n]*?\s-w[ \t]+)("[^"\r\n]*"|'[^'\r\n]*'|[^-\s"';|&][^\s"';|&]*)`)
	cliPassphraseArgPattern = regexp.MustCompile(`(?i)(\s-pass(?:in|out|word)?[ \t]+pass:)([^\s"';|&]+)`)
	// A flag's unquoted value never starts with a dash, so a flag with no
	// value of its own does not take the next flag as its value and hide
	// that flag's; a value after = or : that does start with one is read
	// by the Dashed patterns, which take no spaced value.
	cliLongSecretFlagPattern       = regexp.MustCompile(`(--([A-Za-z0-9_.-]+)(=|[ \t]+))("[^"\r\n]*"|'[^'\r\n]*'|[^-\s"';|&][^\s"';|&]*)`)
	cliLongSecretFlagDashedPattern = regexp.MustCompile(`(--([A-Za-z0-9_.-]+)(=))(-[^\s"';|&]*)`)
	// A single-dash long flag (-password x, -Password x, -token=x), the
	// spelling Go's flag package, Java tools and PowerShell take.
	cliSingleDashSecretFlagPattern       = regexp.MustCompile(`(?:^|[\s"'(\[,])(-([A-Za-z][A-Za-z0-9_.-]{2,})(=|:|[ \t]+))("[^"\r\n]*"|'[^'\r\n]*'|[^-\s"';|&][^\s"';|&]*)`)
	cliSingleDashSecretFlagDashedPattern = regexp.MustCompile(`(?:^|[\s"'(\[,])(-([A-Za-z][A-Za-z0-9_.-]{2,})(=|:))(-[^\s"';|&]*)`)
	// A flag and its value as separate items of an argument list: JSON or
	// Python strings ("--db-password", "x", on one line or on two as
	// kubectl's -o json prints a list) or YAML items (- --db-password
	// then - x on the next line), as a container's args carry them. A value
	// never starts with a dash, so a flag with no value of its own does not
	// take the next flag as its value and hide that flag's.
	cliArgListJSONPattern = regexp.MustCompile(`["']--?([A-Za-z][A-Za-z0-9_.-]*)["'][ \t]*,[ \t]*(?:\r?\n[ \t]*)?["']((?:[^-"'\r\n][^"'\r\n]*)?)["']`)
	cliArgListYAMLPattern = regexp.MustCompile(`(?m)^[ \t]*-[ \t]+["']?--?([A-Za-z][A-Za-z0-9_.-]*)["']?[ \t]*\r?\n[ \t]*-[ \t]+["']?([^-"'\r\n#\s](?:[^"'\r\n#]*[^"'\r\n#\s])?)`)
	// Prose that states a secret: "the password is hunter2", "password for
	// admin is hunter2", "the password in secret app-db is hunter2", "the
	// password key decodes to hunter2", "the token was abc", "the password
	// is now hunter2", "the secret is set to abc", "the password is:
	// hunter2", "the password for user admin is hunter2". The verb, and each
	// qualifier after it (now, currently, still, just, simply, set to, equal
	// to), may be followed by a colon or by whitespace, none of which is the
	// value. proseValueRedacted keeps
	// a state word: "the token is expired" states no secret.
	proseSecretPattern          = regexp.MustCompile(`(?i)\b((?:the\s+)?(?:[A-Za-z0-9_.-]+\s+)?(?:password|passwd|passphrase|secret|token|api[ _-]?key|credential)[*_]*\s+(?:(?:key|value|field|entry)\s+)?(?:(?:for|in|of|from)\s+(?:(?:the|secret|kubernetes)\s+){0,2}[^\s,.;:!?)'"\]]+(?:\s+[^\s,.;:!?)'"\]]+)?\s+)?(?:is|was|=|will\s+be|should\s+be|has\s+been\s+set\s+to|decodes\s+(?:to|as)|decoded\s+(?:to|as)|is\s+decoded\s+as)(?:\s*:\s*|\s+)(?:(?:now|currently|still|just|simply|also|again)(?:\s*:\s*|\s+))*(?:(?:set|equal|changed|updated|reset)\s+to(?:\s*:\s*|\s+))?)("[^"\r\n]*"|'[^'\r\n]*'|[^\s,.;:!?)'"\]]+)`)
	inlineKVSecretPattern       = regexp.MustCompile(`((?:\\?["'])?)([A-Za-z0-9_.-]+)((?:\\?["'])?)([ \t*_]*([=:])[ \t]*)`) // a * or _ left as text may precede the separator (#6182)
	inlineExtraSecretKeyPattern = regexp.MustCompile(`(?i)(?:^|[_.-])(?:pass|pwd|auth|apikey|access[_-]?key|secret[_-]?key|privatekey|id_rsa|id_ed25519|id_ecdsa|dockercfg|dockerconfigjson|client[_-]?certificate[_-]?data)(?:$|[_.-])|\.(?:key|pem|crt|p12|pfx|dockercfg|dockerconfigjson)$`)
	// An all-caps env-style key whose last component says it holds a key,
	// credentials, a DSN or private material (ENCRYPTION_KEY, STRIPE_KEY,
	// AWS_CREDS, DB_DSN, RSA_PRIVATE): the spelling is the credential's,
	// whatever the first component names. Case-sensitive on purpose, so a
	// prose "primary key" or a JSON "sort_key" is not blanked.
	allCapsSecretSuffixKeyPattern = regexp.MustCompile(`^[A-Z][A-Z0-9_]*_(?:KEY|KEYS|CREDS|DSN|PRIVATE)$`)
	leadingEqAssignmentPattern    = regexp.MustCompile(`^([A-Za-z_][A-Za-z0-9_.-]*)=[^\s=]`)
	allCapsEnvKeyPattern          = regexp.MustCompile(`^[A-Z_][A-Z0-9_]+$`)
	base64PaddingTokenPattern     = regexp.MustCompile(`^[A-Za-z0-9+/_-]+={1,2}(?:[\s,;)\]}>]|\\?["'](?:\s|$)|$)`)
	yamlSecretBlockHeaderPattern  = regexp.MustCompile(`^([ \t]*)(?:data|stringData)[ \t]*:[ \t]*(?:#.*)?$`)
	yamlBlockEntryPattern         = regexp.MustCompile(`^([ \t]+[-A-Za-z0-9_./]+[ \t]*:[ \t]*)([^\r\n#]+?)([ \t]*(?:#.*)?)$`)
)

// inlineKVSecretAtStartPattern is inlineKVSecretPattern at the start of the
// text only, with the same groups.
var inlineKVSecretAtStartPattern = regexp.MustCompile(`^(?:` + inlineKVSecretPattern.String() + `)`)

// pairValueEndBytes end the first word of an unquoted value that
// pairValueSpan reads; quotedPairValueEndBytes end it behind an opening
// quote.
const (
	pairValueEndBytes       = " \t\r\n\f\"',)}]>;"
	quotedPairValueEndBytes = " \t\r\n\f\"'"
)

var (
	// A key is secret-looking when one of the words is a whole component of
	// it (access_token, AWS_SECRET_ACCESS_KEY, api-key, private_key, and in camelCase
	// accessToken, clientSecret, dbPassword), not a substring (tokenizer,
	// secretName): the latter are names, and blanking them would put
	// "[redacted]" where the worker adapter's trace carries the value.
	// A count or a path that ends in the word (max_tokens, credentials_file,
	// accessTokenExpiry) is blanked too; that is the accepted price of
	// catching SECRET_KEY. The camelCase form is case-sensitive: the word
	// starts a component when any letter or digit precedes its capital (so
	// an acronym prefix counts: AWSSecretAccessKey, DBPassword, IDToken), and
	// ends one at the end, a separator or the next capital. A key that opens
	// with the word is handled apart (redactedCamelHeadPattern below).
	redactedKeyPattern = regexp.MustCompile(`(?i)(?:^|[_.-])(?:token|secret|password|passwd|passphrase|authorization|cookie|set-cookie|api[_-]?key|private[_-]?key|ssh[_-]?key|signing[_-]?key|key[_-]?data|credential)s?(?:$|[_.-])`)
	// An all-caps key with the word as an unseparated suffix (PGPASSWORD,
	// DBPASSWORD, MYSQLPASSWORD): the libpq spelling, not an exotic one.
	redactedUpperSuffixPattern = regexp.MustCompile(`[A-Z0-9](?:TOKEN|SECRET|PASSWORD|PASSWD|PASSPHRASE|COOKIE|CREDENTIAL)S?$`)
	redactedCamelKeyPattern    = regexp.MustCompile(`[A-Za-z0-9](?:Token|Secret|Password|Passwd|Passphrase|Authorization|Cookie|Api[_-]?Key|APIKey|Private[_-]?Key|Ssh[_-]?Key|SSHKey|Signing[_-]?Key|Key[_-]?Data|Credential)s?(?:$|[_.-]|[A-Z])`)
	// A camelCase key that opens with the word and goes on in another
	// component (secretAccessKey, SecretKey, tokenValue, passwordHash) is a
	// credential unless the next component says it is a name, a reference
	// or a location of one: secretName, SecretRef, tokenPath, credentialsFile,
	// passwordId stay.
	redactedCamelHeadPattern = regexp.MustCompile(`^(?i:token|secret|password|passwd|passphrase|authorization|cookie|api[_-]?key|private[_-]?key|ssh[_-]?key|signing[_-]?key|key[_-]?data|credential)s?[A-Z]`)
	camelHeadNamePattern     = regexp.MustCompile(`^(?i:token|secret|password|passwd|passphrase|authorization|cookie|api[_-]?key|private[_-]?key|ssh[_-]?key|signing[_-]?key|key[_-]?data|credential)s?(?:Name|Names|Ref|Refs|Path|Paths|File|Files|Id|Ids)?$`)
)

// SecretLookingKey says whether a value under this key never goes on the
// bus: a secret word as a whole component in any spelling, or a camelCase
// key that opens with the word and goes on in something other than a name.
func SecretLookingKey(k string) bool {
	if redactedKeyPattern.MatchString(k) || redactedCamelKeyPattern.MatchString(k) || redactedUpperSuffixPattern.MatchString(k) {
		return true
	}
	return redactedCamelHeadPattern.MatchString(k) && !camelHeadNamePattern.MatchString(k)
}

// inlineSecretKey says whether a key seen inside text (a key=value pair, a
// --flag, a YAML entry) names a credential: the bus-wide SecretLookingKey
// rule, the extra spellings text uses (pass, pwd, auth, a key file's
// extension), and the all-caps env-style suffixes.
func inlineSecretKey(k string) bool {
	return SecretLookingKey(k) || inlineExtraSecretKeyPattern.MatchString(k) || allCapsSecretSuffixKeyPattern.MatchString(k) || qualifiedSecretKey(k)
}

// qualifiedSecretKey says whether a key's credential word is followed only
// by a digit suffix (password_2, PASSWORD2, password1) or by qualifiers
// that still name the credential's own value (password_hash,
// DB_PASSWORD_VALUE, tokenValue, passwordConfirm, db_password_b64): the
// value under it is the credential, or a form of it. An _id, _name, _file,
// _ttl or _ref after the word names something else and is not one.
func qualifiedSecretKey(k string) bool {
	return qualifiedSecretKeyPattern.MatchString(snakeKey(k))
}

var qualifiedSecretKeyPattern = regexp.MustCompile(`(?i)(?:^|_)(?:token|secret|password|passwd|passphrase|api_?key|private_?key|access_?key|secret_?key|credential)s?(?:_?[0-9]+|_(?:value|val|hash|hashed|confirm|confirmation|b64|base64|enc|encoded|plain|plaintext|raw|hex|str|string|text|bytes|data|old|new|current|prev|previous|literal))+$`)

// snakeKey spells a key with underscores between its components: a dot or
// hyphen becomes one, and one goes between a camelCase key's words
// (tokenValue, APIKeyHash). A digit stays joined to the word before it.
func snakeKey(k string) string {
	var sb strings.Builder
	for i := 0; i < len(k); i++ {
		c := k[i]
		if c == '.' || c == '-' {
			sb.WriteByte('_')
			continue
		}
		if i > 0 && c >= 'A' && c <= 'Z' {
			p := k[i-1]
			nextLower := i+1 < len(k) && k[i+1] >= 'a' && k[i+1] <= 'z'
			if p >= 'a' && p <= 'z' || p >= '0' && p <= '9' || (p >= 'A' && p <= 'Z' && nextLower) {
				sb.WriteByte('_')
			}
		}
		sb.WriteByte(c)
	}
	return sb.String()
}

// The value policy under a key inlineSecretKey accepts depends on what the
// key names (secretKeyClassOf):
//
//   - a strong key names the credential itself: its last component is the
//     credential word (db_password, accessToken, X-Api-Key, Authorization,
//     PGPASSWORD, AWS_CREDS, tls.key), or the word is followed only by a
//     digit suffix or a qualifier naming its value (qualifiedSecretKey:
//     password_2, passwordConfirm, DB_PASSWORD_VALUE). Its value is redacted
//     unless it is plainly not a value (valueNotASecret), a passphrase or
//     any other plain word included;
//   - an ambiguous key is one of the short words ordinary text also uses as
//     a label (pass, pwd, auth). Its value is redacted unless it is plainly
//     not a value, a path, prose (more than one word, or a lower-case word
//     the sentence runs on from: "Fix auth: redirect loop"); one of six or
//     more bytes holding a digit is redacted whatever follows it;
//   - any other accepted key carries the credential word somewhere other
//     than last (token-minter, credential-proxy,
//     binaryAuthorization.evaluationMode, token-ttl): it names something
//     else, a container, a proxy, a field, a setting, and its value is
//     redacted only when token-shaped (valueTokenShaped).
type secretKeyClass int

const (
	otherSecretKey secretKeyClass = iota
	ambiguousSecretKey
	strongSecretKeyClass
)

func secretKeyClassOf(k string) secretKeyClass {
	switch {
	case strongSecretKey(k):
		return strongSecretKeyClass
	case ambiguousSecretKeyPattern.MatchString(k) && !SecretLookingKey(k):
		return ambiguousSecretKey
	}
	return otherSecretKey
}

// strongSecretKey says whether a key's last component is the credential
// word (secretKeyClass).
func strongSecretKey(k string) bool {
	return strongSecretKeyEndPattern.MatchString(k) || strongSecretCamelEndPattern.MatchString(k) ||
		redactedUpperSuffixPattern.MatchString(k) || allCapsSecretSuffixKeyPattern.MatchString(k) || qualifiedSecretKey(k)
}

var (
	strongSecretKeyEndPattern   = regexp.MustCompile(`(?i)(?:^|[_.-])(?:token|secret|password|passwd|passphrase|authorization|cookie|api[_-]?key|apikey|private[_-]?key|privatekey|ssh[_-]?key|signing[_-]?key|key[_-]?data|access[_-]?key|secret[_-]?key|credential|id_rsa|id_ed25519|id_ecdsa|dockercfg|dockerconfigjson|client[_-]?certificate[_-]?data)s?$|\.(?:key|pem|crt|p12|pfx|dockercfg|dockerconfigjson)$`)
	strongSecretCamelEndPattern = regexp.MustCompile(`[A-Za-z0-9](?:Token|Secret|Password|Passwd|Passphrase|Authorization|Cookie|Api[_-]?Key|APIKey|Private[_-]?Key|Ssh[_-]?Key|SSHKey|Signing[_-]?Key|Key[_-]?Data|Access[_-]?Key|Secret[_-]?Key|Credential)s?$`)
	ambiguousSecretKeyPattern   = regexp.MustCompile(`(?i)(?:^|[_.-])(?:pass|pwd|auth)(?:$|[_.-])`)
	// A value that stands for a secret rather than being one: an
	// environment reference, a command substitution, a <placeholder>.
	secretPlaceholderPattern = regexp.MustCompile(`^(?:\$\{?[A-Za-z_][A-Za-z0-9_]*\}?|\$\(.*\)|<[^<>]+>)$`)
)

// credentialStateWords are what text says a credential is, or what a
// credential key is set to, that is not a value: a literal, a switch, a
// state. A short list on purpose: after an explicit credential word any
// other value is redacted.
var credentialStateWords = map[string]bool{
	"true": true, "false": true, "null": true, "nil": true, "none": true, "yes": true, "no": true,
	"on": true, "off": true, "enabled": true, "disabled": true, "set": true, "unset": true,
	"empty": true, "blank": true, "required": true, "optional": true, "n/a": true,
	// A progressive auxiliary, never a value: "the password is currently
	// being reset".
	"being":   true,
	"mounted": true, "rotated": true, "expired": true, "revoked": true, "valid": true, "invalid": true,
	"stored": true, "missing": true, "present": true, "absent": true, "configured": true,
	"unconfigured": true, "unchanged": true, "changed": true, "correct": true, "incorrect": true,
	"wrong": true, "encoded": true, "encrypted": true, "hashed": true, "redacted": true,
	"masked": true, "hidden": true, "available": true, "unavailable": true, "unknown": true,
	"stale": true, "used": true, "unused": true, "needed": true, "not": true, "a": true, "an": true,
	"the": true, "managed": true, "generated": true, "provided": true, "injected": true,
	"exposed": true, "leaked": true, "compromised": true, "only": true, "same": true, "different": true,
	"declared": true,
}

// credentialWholeValueWords are more values that are not a value, matched
// only as the whole value, never as part of a phrase.
var credentialWholeValueWords = map[string]bool{
	"base64": true, "base64-encoded": true, "plaintext": true, "read-only": true, "write-only": true,
	"not-set": true,
}

// statePhraseQualifiers are the words a plain hyphenated state phrase may
// open with (plainHyphenatedStatePhrase).
var statePhraseQualifiers = map[string]bool{
	"now": true, "still": true, "already": true, "not": true, "never": true,
}

// trimValueEdges strips what wraps a value in text and is not part of it:
// quotes, backticks, and the sentence punctuation or closing bracket that
// follows it.
func trimValueEdges(v string) string {
	v = strings.TrimSpace(v)
	v = strings.TrimRight(v, ".,;:!?)]}`*")
	if len(v) >= 2 && (v[0] == '"' || v[0] == '\'') && v[len(v)-1] == v[0] {
		v = v[1 : len(v)-1]
	}
	return strings.Trim(v, "`\"'")
}

// markerPrefix says whether s starts with a redaction marker in any letter
// case: this package's Redacted, or the "[REDACTED]" the credential broker
// writes into a tool result an answer may quote. A value rule's character
// class stops before "]", so without this check it would read "[REDACTED" as
// a value and leave the marker's "]" behind (#8920).
func markerPrefix(s string) bool {
	return len(s) >= len(Redacted) && strings.EqualFold(s[:len(Redacted)], Redacted)
}

// markerGluedEnd returns, for s starting with a marker (markerPrefix), the
// length of the marker and the text glued straight onto it: the run up to a
// blank, a line end, a quote, a backtick, a , ; ) } ] >, or where another
// marker, a query's next parameter or an escaped line's key starts
// (markerGlueEndsAt), less the sentence punctuation or emphasis that ends it
// (#9090). A
// run that ends in a credential key and its separator ends before that key
// (markerGlueKeyStart) and the punctuation before it, so the key-value rule
// reads the pair. A run with no
// letter or digit in it is not glued text, so the marker's own length comes
// back.
func markerGluedEnd(s string) int {
	n := len(Redacted)
	end := n
	for end < len(s) && !markerGlueEndsAt(s, end) {
		end++
	}
	if k := markerGlueKeyStart(s[n:end]); k >= 0 {
		// The joiners and punctuation before the key ("|", "/", "\\") stay
		// with the key.
		end = n + k
		for end > n && !isWordByte(s[end-1]) {
			end--
		}
	}
	run := strings.TrimRight(s[n:end], ".:!?*")
	if !hasAlnum(run) {
		return n
	}
	return n + len(run)
}

// markerGlueKeyStart returns where a credential key and its separator start
// in a run of glued text, or -1: the first one that opens the run or follows
// a field joiner ("|", "#", "?", "&", an escape), or one that ends the run
// ("<value>/token=" before a quoted value). The key and its value are left
// for the key-value rule. A key inside a value ("a/token=b", "ab.pass=1")
// is not cut there, so the value is not split. Each byte of the run is read
// a bounded number of times.
func markerGlueKeyStart(run string) int {
	for p := 0; p < len(run); p++ {
		// A key opens the run, follows a field joiner, or follows an escape
		// whose letter it then starts with ("\tAPI_TOKEN" reads as
		// "tAPI_TOKEN", as the key-value rule reads it).
		// Its bytes are letters, digits and "_" only, so a value with a dot
		// or dash in it ("<value>.pass=1") is not read as a key.
		if p > 0 && strings.IndexByte("|#?&\\", run[p-1]) < 0 || !markerGlueWordByte(run[p]) {
			continue
		}
		q := p
		for q < len(run) && markerGlueWordByte(run[q]) {
			q++
		}
		if q < len(run) && (run[q] == '=' || run[q] == ':') && inlineSecretKey(run[p:q]) {
			return p
		}
		p = q - 1
	}
	j := len(run)
	if j == 0 || run[j-1] != '=' && run[j-1] != ':' {
		return -1
	}
	j--
	k := j
	for k > 0 && markerGlueKeyByte(run[k-1]) {
		k--
	}
	if k == j || !inlineSecretKey(run[k:j]) {
		return -1
	}
	// The run ends in a key, so its value is past the run and none of it is
	// split by a cut here. The first credential key in the run, after any
	// byte that is not a letter, digit or "_", is where the pairs start
	// ("-API_TOKEN=<value>-secret:" cuts before API_TOKEN).
	for p := 0; p < k; p++ {
		if p > 0 && markerGlueWordByte(run[p-1]) || !markerGlueWordByte(run[p]) {
			continue
		}
		q := p
		for q < len(run) && markerGlueWordByte(run[q]) {
			q++
		}
		if q < len(run) && (run[q] == '=' || run[q] == ':') && inlineSecretKey(run[p:q]) {
			return p
		}
		p = q - 1
	}
	// A value joined to the end key by "." or "-" ("<value>-token=") is read
	// back as part of the key. The longest credential key after a "." or "-"
	// in the last markerGlueKeyWindow bytes of the end key ends the value
	// there, when what comes before it in the end key is token-shaped, so
	// "db.password=" keeps its key whole. A joiner with nothing in front of
	// it ("-<value>-token=") is passed over. A key is read by its ending, so
	// in "<a>-<b>-token=" the cut is before "<b>-token" and only <a> goes.
	for m := max(k+1, j-markerGlueKeyWindow); m < j; m++ {
		if (run[m-1] == '.' || run[m-1] == '-') && markerGlueWordByte(run[m]) && inlineSecretKey(run[m:j]) {
			front := run[k : m-1]
			if valueTokenShaped(trimValueEdges(front)) {
				return m
			}
			if hasAlnum(front) {
				break
			}
		}
	}
	return k
}

// markerGlueWordByte says whether c is a letter, digit or "_".
func markerGlueWordByte(c byte) bool {
	return isWordByte(c) || c == '_'
}

// markerGlueKeyByte says whether c can be part of a key in glued text.
func markerGlueKeyByte(c byte) bool {
	return c >= 'a' && c <= 'z' || c >= 'A' && c <= 'Z' || c >= '0' && c <= '9' || c == '_' || c == '.' || c == '-'
}

// markerGlueEndsAt says whether text glued onto a marker ends at s[i]: a
// byte of markerGlueStops, a "[" that opens another marker, an "&" that
// opens a query's next parameter ("&name="), or an escaped line
// break before another key and its separator. The key patterns read at most
// markerGlueKeyWindow bytes, so a long run costs time in proportion to its
// length.
func markerGlueEndsAt(s string, i int) bool {
	switch s[i] {
	case '[':
		return markerPrefix(s[i:])
	case '&':
		return markerGlueQueryParamPattern.MatchString(s[i+1 : min(len(s), i+1+markerGlueKeyWindow)])
	case '\\':
		// An escaped line break before another key and its separator
		// (`\nDB_HOST=`): the key is not glued text. Elsewhere the escape
		// may be part of the value.
		return i+1 < len(s) && (s[i+1] == 'n' || s[i+1] == 'r') &&
			markerGlueEscapedKeyPattern.MatchString(s[i+2:min(len(s), i+2+markerGlueKeyWindow)])
	}
	return strings.IndexByte(markerGlueStops, s[i]) >= 0
}

// markerGlueKeyWindow bounds how far the key patterns of markerGlueEndsAt
// read: far more than a key and its separator take. markerIsWholeValue gives
// its pattern the same window first.
const markerGlueKeyWindow = 128

// markerGlueStops are the bytes that end text glued onto a marker.
const markerGlueStops = " \t\r\n\"'`,;)}]>"

// markerGlueQueryParamPattern is a query parameter's name and "=", as it
// follows an "&".
var markerGlueQueryParamPattern = regexp.MustCompile(`^[A-Za-z_][A-Za-z0-9_.\-]*=`)

// markerGlueEscapedKeyPattern is a key and its separator after an escaped
// line break: what is left of the escape ("\r\n" leaves "\n"), then
// "API_TOKEN=" or "token:".
var markerGlueEscapedKeyPattern = regexp.MustCompile(`^(?:\\n)?[A-Za-z_][A-Za-z0-9_.\-]*["']?[ \t]*[=:]`)

// markerIsWholeValue says whether rest, the text after a key and its
// separator, starts with a marker that is the whole value: after it the line
// holds nothing but closing quotes, brackets or sentence punctuation, or,
// when laterPair is set, another key and its separator. Text after the marker
// that is not a pair may be a value glued on or written after it, so the
// rule's own value handling reads it as before. laterPair is unset for a
// line-leading "key: value", whose rule reads the rest of the line as the
// value, so a pair after the marker gives it no bound there.
//
// It reads rest only as far as its answer needs: the marks and blanks after
// the marker, then one key and its separator. No mark, blank or byte of a
// key is a line break, so the read ends at the line's end at the latest, and
// rest is not cut to the line first.
//
// The pattern of the later pair gets the first markerGlueKeyWindow bytes of
// that text. In front of its separator, a pair holds blanks only as its last
// bytes, and it holds no line break. So a pair can end behind the window only
// when the window, less the blanks at its end, holds neither: the pattern
// then gets the whole text, and each answer is that of the whole text.
func markerIsWholeValue(rest string, laterPair bool) bool {
	if !markerPrefix(rest) {
		return false
	}
	tail := rest[len(Redacted):]
	tail = strings.TrimLeft(tail, "\"'`)]}.,;!?")
	next := strings.TrimLeft(tail, " \t")
	if next == "" || next[0] == '\r' || next[0] == '\n' {
		return true
	}
	if !laterPair || len(next) == len(tail) {
		return false
	}
	window := next[:min(len(next), markerGlueKeyWindow)]
	if len(window) < len(next) && !strings.ContainsAny(strings.TrimRight(window, laterKeyBlanks), laterKeyBlanksAndBreaks) {
		window = next
	}
	return inlineKVLaterKeyAtStartPattern.MatchString(window)
}

// laterKeyBlanks are the blanks that a later pair holds around its separator.
// laterKeyBlanksAndBreaks adds the line breaks, which no pair holds.
const (
	laterKeyBlanks          = " \t"
	laterKeyBlanksAndBreaks = laterKeyBlanks + "\r\n"
)

// valueNotASecret says a value after an explicit credential word is plainly
// not a value: no letter or digit in it (a line continuation, "{",
// markdown), a marker already placed, a placeholder, a state word, a plain
// hyphenated phrase ending in one (plainHyphenatedStatePhrase), or a short
// number (max_tokens: 4096).
func valueNotASecret(v string) bool {
	if !hasAlnum(v) || strings.Contains(v, Redacted) || secretPlaceholderPattern.MatchString(v) {
		return true
	}
	lower := strings.ToLower(v)
	if credentialStateWords[lower] || credentialWholeValueWords[lower] {
		return true
	}
	if plainHyphenatedStatePhrase(v) {
		return true
	}
	return len(v) <= 5 && isAllDigits(v)
}

// plainHyphenatedStatePhrase says whether v is a qualifier and a state word
// joined by hyphens, at most three words, each lower-case letters only: one
// of statePhraseQualifiers first, a state word of four letters or more last
// (now-expired, still-mounted, not-yet-rotated). Anything else hyphenated,
// a lower-case passphrase or a value with a digit, a capital or a symbol in
// it, is not one and stays redacted.
func plainHyphenatedStatePhrase(v string) bool {
	parts := strings.Split(v, "-")
	if len(parts) < 2 || len(parts) > 3 || !statePhraseQualifiers[parts[0]] {
		return false
	}
	for _, p := range parts {
		if !isLowerWord(p) {
			return false
		}
	}
	last := parts[len(parts)-1]
	return len(last) > 3 && credentialStateWords[last] && !valueTokenShaped(v)
}

// keyedValueRedacted says whether the value under a key inlineSecretKey
// accepts is redacted, as its secretKeyClass says. followedByWord says the
// text after the value runs on as a sentence (a space, then a lower-case
// word), which only the ambiguous keys read.
func keyedValueRedacted(key, value string, followedByWord bool) bool {
	return classValueRedacted(secretKeyClassOf(key), value, followedByWord)
}

func classValueRedacted(class secretKeyClass, value string, followedByWord bool) bool {
	v := trimValueEdges(value)
	if valueNotASecret(v) {
		return false
	}
	switch class {
	case strongSecretKeyClass:
		return true
	case ambiguousSecretKey:
		if strings.HasPrefix(v, "/") || strings.HasPrefix(v, "~/") || strings.HasPrefix(v, "./") || strings.Contains(v, "://") {
			return false
		}
		if len(v) >= 6 && strings.ContainsAny(v, "0123456789") {
			return true
		}
		if strings.ContainsAny(v, " \t") {
			return false
		}
		return !(followedByWord && isLowerWord(v))
	}
	return valueTokenShaped(v)
}

// proseValueRedacted is the prose rule's test: after an explicit credential
// word and a verb ("the password is ..."), the value is redacted unless it
// is plainly not one (valueNotASecret) or a word too short to be one.
func proseValueRedacted(value string) bool {
	v := trimValueEdges(value)
	return !valueNotASecret(v) && len(v) >= 3
}

// runsOnAsSentence says whether rest (the text after a value) continues a
// sentence: a space, then a lower-case letter.
func runsOnAsSentence(rest string) bool {
	return len(rest) >= 2 && rest[0] == ' ' && rest[1] >= 'a' && rest[1] <= 'z'
}

// valueTokenShaped says whether a value looks like a credential rather than
// a word: at least 8 bytes with no space, not a URL or a path, and holding
// a symbol a word does not (!@#$%^&*+=~\|?<>), all three of lower case,
// upper case and digits, a run of 8 or more letters and digits holding two
// digits (hunter301, AKIA...), or the case churn of base62 (three or more
// lower-to-upper or letter-digit changes). A dictionary word, a DNS name
// (kube-agents-evals-31, us-central1), an enum (PROJECT_SINGLETON_POLICY)
// and a camelCase field (httpGet) are not.
func valueTokenShaped(v string) bool {
	if len(v) < 8 || strings.ContainsAny(v, " \t\r\n") || strings.Contains(v, "://") ||
		strings.HasPrefix(v, "/") || strings.HasPrefix(v, "~/") || strings.HasPrefix(v, "./") {
		return false
	}
	if strings.ContainsAny(v, "!@#$%^&*+=~\\|?<>") && hasAlnum(v) {
		return true
	}
	var lower, upper, digit bool
	changes := 0
	prev := byte(0)
	for i := 0; i < len(v); i++ {
		c := v[i]
		switch {
		case c >= 'a' && c <= 'z':
			lower = true
			if prev == 'd' {
				changes++
			}
			prev = 'l'
		case c >= 'A' && c <= 'Z':
			upper = true
			if prev == 'l' || prev == 'd' {
				changes++
			}
			prev = 'u'
		case c >= '0' && c <= '9':
			digit = true
			if prev == 'l' || prev == 'u' {
				changes++
			}
			prev = 'd'
		default:
			prev = 0
		}
	}
	if lower && upper && digit || changes >= 3 {
		return true
	}
	for _, seg := range strings.FieldsFunc(v, func(r rune) bool { return r == '-' || r == '.' || r == ':' || r == '/' }) {
		digits, letters := 0, 0
		for i := 0; i < len(seg); i++ {
			switch c := seg[i]; {
			case c >= '0' && c <= '9':
				digits++
			case c >= 'a' && c <= 'z' || c >= 'A' && c <= 'Z':
				letters++
			}
		}
		if len(seg) >= 8 && letters > 0 && digits >= 2 {
			return true
		}
	}
	return false
}

func hasAlnum(s string) bool {
	for i := 0; i < len(s); i++ {
		if c := s[i]; c >= '0' && c <= '9' || c >= 'a' && c <= 'z' || c >= 'A' && c <= 'Z' {
			return true
		}
	}
	return false
}

func isAllDigits(s string) bool {
	for i := 0; i < len(s); i++ {
		if s[i] < '0' || s[i] > '9' {
			return false
		}
	}
	return s != ""
}

// secretSink receives a value a shape rule redacts when the text in front
// of it names a credential outright (keyClearlyNamesSecret, a password,
// passphrase, token or api key noun) or the rule's own shape is a
// credential's (a token prefix, a URL's password, a password flag, an
// Authorization header pair; a wrapped token, as its head, as the token
// joined without its line breaks, and as each of its lines that is a whole
// token by its own shape; a credential after an auth scheme word wrapped
// past its line, joined when token-shaped, and each prefixed token in it),
// so the seen-values set can track what a tool's result held; nil drops
// them. The other rules hand it nothing: a value caught after an auth
// scheme word on one line, a pgpass line, a YAML data block
// or a weak or ambiguous key may be an ordinary word, which the set would
// redact everywhere in the answer.
type secretSink func(value string)

func (sink secretSink) emit(v string) {
	if sink != nil && v != "" && !strings.Contains(v, Redacted) {
		sink(v)
	}
}

var (
	clearSecretKeyEndPattern   = regexp.MustCompile(`(?i)(?:^|[_.-])(?:password|passwd|passphrase|secret|token|api[_-]?key|apikey)$`)
	clearSecretCamelEndPattern = regexp.MustCompile(`[A-Za-z0-9](?:Password|Passwd|Passphrase|Secret|Token|Api[_-]?Key|APIKey)$`)
	clearSecretUpperEndPattern = regexp.MustCompile(`[A-Z0-9](?:PASSWORD|PASSWD|PASSPHRASE|SECRET|TOKEN)$`)
	// secretReferenceKeyPattern is a key that names a Secret object, not a
	// credential: existingSecret, imagePullSecret, tls_secret.
	secretReferenceKeyPattern = regexp.MustCompile(`(?i)(?:existing|external|pull|tls|ref|reference|source|target|mountable|default)[_.-]?secret$`)
	clearSecretNounPattern    = regexp.MustCompile(`(?i)\b(?:password|passwd|passphrase|token|api[ _-]?key)_*\b`)
)

// keyClearlyNamesSecret says whether a key's last component is password,
// passwd, passphrase, secret, token or api key, singular: the value under
// it is a credential whatever it looks like. A *_KEY or *_ID name, a key
// carrying the word elsewhere (but for qualifiedSecretKey's digit and value
// qualifiers), the ambiguous pass, pwd and auth, a plural
// (Mountable secrets, Tokens), the bare word secret and a key naming a
// Secret object (existingSecret) do not.
func keyClearlyNamesSecret(k string) bool {
	if strings.EqualFold(k, "secret") || secretReferenceKeyPattern.MatchString(k) {
		return false
	}
	return clearSecretKeyEndPattern.MatchString(k) || clearSecretCamelEndPattern.MatchString(k) || clearSecretUpperEndPattern.MatchString(k) ||
		qualifiedSecretKey(k)
}

// inlineScrubRule is one step of ScrubInline, in order.
type inlineScrubRule struct {
	name string
	fn   func(s string, sink secretSink) string
}

// inlineScrubRules are ScrubInline's steps, in the order they run; the
// listing rule (scrubTextListings) runs after them, from scrubInlineTo.
// The names are for tests and the evidence tooling, which attribute a
// redaction to the step that made it.
var inlineScrubRules = []inlineScrubRule{
	{"pem-private-key", func(s string, _ secretSink) string {
		s = redactSubmatch(pemPrivateKeyBlockPattern, s, 0, nil)
		return redactSubmatch(pemPrivateKeyOpenPattern, s, 0, nil)
	}},
	// Before every rule that reads a value within one line, so none of them
	// redacts a wrapped value's head and leaves its rest behind.
	{"token-wrapped", scrubWrappedTokens},
	{"auth-scheme-wrapped", scrubWrappedAuthSchemeCredentials},
	{"yaml-secret-block", func(s string, _ secretSink) string { return scrubYAMLSecretBlocks(s) }},
	{"token-prefix", scrubPrefixedTokens},
	{"auth-header-pair", func(s string, sink secretSink) string {
		return redactSubmatchTo(authHeaderPairPattern, s, 1, nil, sink)
	}},
	{"auth-scheme", func(s string, _ secretSink) string { return scrubAuthSchemeCredentials(s) }},
	{"url-userinfo", func(s string, sink secretSink) string {
		return redactSubmatchTo(inlineURLCredPattern, s, 2, nil, sink)
	}},
	{"pgpass-entry", func(s string, _ secretSink) string {
		return redactSubmatch(pgpassEntryPattern, s, 4, pgpassEntryRedacted)
	}},
	{"cli-flag", scrubCLISecretFlags},
	{"prose", scrubProseSecrets},
	{"env-name-value", scrubEnvNameValuePairs},
	{"markdown-table", scrubMarkdownTables},
	{"key-value", scrubInlineKVSecrets},
	// After the key-value rule, which takes a credential key's whole value
	// (an Authorization or token line's rest, a marker in it included) before
	// this rule could cut it at the marker.
	{"auth-scheme-marker", func(s string, _ secretSink) string { return scrubAuthSchemeMarkerValues(s) }},
	{"marker-tail", func(s string, _ secretSink) string { return scrubMarkerTails(s) }},
}

// flagWordValueStart returns where the value starts in a command-line flag
// word: after the "=" of "--name=value" or "-n=value", or after the letter
// of a one-letter flag with its value glued on ("-pvalue"); -1 for a bare
// flag.
func flagWordValueStart(w string) int {
	if i := strings.IndexByte(w, '='); i > 0 {
		return i + 1
	}
	if len(w) > 2 && w[1] != '-' {
		return 2
	}
	return -1
}

// scrubMarkerTails redacts a value that follows a redaction marker in any
// position, as the last step: text glued straight onto the marker, and a
// token-shaped word after it on the same line. A marker another rule left
// for a value it did not take whole, or one the answer quotes, is the same
// to it.
//
//   - Glued text (markerGluedEnd) goes with the marker when it is
//     token-shaped. After this package's own marker it is read only when it
//     starts with a letter or digit: a rule's marker ends at a delimiter, so
//     a "|" or "/" after it is the text that followed the value.
//   - After the marker (or the glued text taken), a word is read past
//     blanks, or straight after one "," or ">" or an opening quote. A
//     token-shaped word is redacted, and the marker written for it is read
//     the same way, so a run of such words goes in one pass and a second
//     pass finds nothing new. A key whose value is a marker, a key=value
//     word, markup and an email address end the run. After
//     this package's own marker, which the tracked-value pass also writes
//     in the middle of prose, words are read only when the marker is a value
//     (markerIsKeyedValue).
//   - A command-line flag keeps its name; only a token-shaped value in it,
//     after "=" or glued onto a one-letter flag, is redacted.
//
// Each byte is read a bounded number of times, so the step is linear in the
// length of s.
func scrubMarkerTails(s string) string {
	var b strings.Builder
	i, last := 0, 0
	redact := func(lo, hi int) {
		b.WriteString(s[last:lo])
		b.WriteString(Redacted)
		last = hi
	}
	table := markerTable{s: s}
	keptEnd := -1
	for i < len(s) {
		j := strings.IndexByte(s[i:], '[')
		if j < 0 {
			break
		}
		start := i + j
		if !markerPrefix(s[start:]) {
			i = start + 1
			continue
		}
		at := start + len(Redacted)
		if g := start + markerGluedEnd(s[start:]); g > at {
			run := s[at:g]
			own := strings.HasPrefix(s[start:], Redacted)
			if (own && !isWordByte(run[0])) || !valueTokenShaped(trimValueEdges(run)) {
				i = g
				continue
			}
			if start < last {
				// Already inside text this pass replaced.
				i = g
				continue
			}
			redact(start, g)
			at = g
		}
		// A word a table row's marker kept (markerTable.keptFields) stands
		// where a marker would otherwise be, so a marker after it is read as
		// one after a marker.
		afterKept := keptEnd >= 0 && markerLeadEnd(s, start) == keptEnd
		if at > start+len(Redacted) || !strings.HasPrefix(s[start:], Redacted) || afterKept || markerIsKeyedValue(s, start) {
			var kept func(lo, hi int) bool
			if at == start+len(Redacted) {
				if f := table.keptFields(start, afterKept); f != nil {
					kept = func(lo, hi int) bool {
						if f(lo, hi) {
							keptEnd = hi
							return true
						}
						return false
					}
				}
			}
			at = scrubMarkerTailWords(s, at, kept, redact)
		}
		i = max(at, start+1)
	}
	if last == 0 {
		return s
	}
	b.WriteString(s[last:])
	return b.String()
}

// ScrubMarkerBracketRuns reads out, the output of Scrub or ScrubInline, for
// this package's marker with a "]" straight after it (markerWithBracket).
// Where a token-shaped run of letters and digits is glued onto that "]",
// the marker takes the "]" and the run, and any further "]" and run glued
// on after it. Then it settles the text: with a run gone, ScrubInline can
// read words or punctuation the run had hidden, the separator step can read
// a pair it moved, and one scrub pass can leave a value a second pass takes,
// so it runs ScrubInline, ScrubKeySeparatorForms and the step again until
// nothing changes, at most markerBracketRounds times. A caller that passes
// Scrub's output gets ScrubInline, with no seen set, on the later rounds;
// the seen values are masked by then.
// When it settles within the bound, its output is a fixed point of the whole
// chain after a last scrub (ScrubInline, ScrubKeySeparatorForms, this step),
// which both executors and the gateway's pass over a child's result (#9807)
// run, so a record sealed over an executor's output survives that pass
// (#9847). A text that needs more rounds stops at the bound, having masked
// no less than any earlier round; a caller that needs a settled text runs
// the chain once more and refuses a text it changes.
//
// It is a step for a text that is not scrubbed again: a caller that scrubs
// a text, changes it and scrubs it again calls the step after its last
// scrub only. Each round reads each byte a bounded number of times, and a
// text that changes nothing costs one extra ScrubInline pass.
func ScrubMarkerBracketRuns(out string) string {
	out = scrubMarkerBracketRunsOnce(out)
	for range markerBracketRounds {
		next := scrubMarkerBracketRunsOnce(ScrubKeySeparatorForms(ScrubInline(out)))
		if next == out {
			break
		}
		out = next
	}
	return out
}

// markerBracketRounds bounds ScrubMarkerBracketRuns' rounds. Each round only
// adds markers, so a text cut off at the bound masks no less than one that
// settled; a seal over it is refused instead (#9847).
const markerBracketRounds = 8

func scrubMarkerBracketRunsOnce(out string) string {
	var b strings.Builder
	last := 0
	for i := 0; i < len(out); {
		j := strings.Index(out[i:], markerWithBracket)
		if j < 0 {
			break
		}
		bracket := i + j + len(Redacted)
		// The runs glued on after the marker, each after a "]": the chain is
		// taken through its last token-shaped run, so a run that is not one
		// (a short word) doesn't stop it short of a token after it.
		end, take := bracket, -1
		for end < len(out) && out[end] == ']' {
			next := end + 1
			for next < len(out) && isWordByte(out[next]) {
				next++
			}
			if next == end+1 {
				break
			}
			if valueTokenShaped(out[end+1 : next]) {
				take = next
			}
			end = next
		}
		if take < 0 {
			i = max(end, bracket+1)
			continue
		}
		end = take
		// A run that ends in a credential key glued onto its separator
		// (key->, key: , key=) hid that key's value from the rules: the
		// value after the separator is taken with the run. No byte of the
		// run is given back.
		end = gluedKeyValueEnd(out, bracket, end)
		b.WriteString(out[last:bracket])
		last = end
		i = end
	}
	if last == 0 {
		return out
	}
	b.WriteString(out[last:])
	return b.String()
}

// gluedKeys are the credential key words gluedKeyValueEnd reads for. A run
// holds letters and digits only, so a key with an underscore can't end one.
var gluedKeys = []string{"password", "passwd", "passphrase", "apikey", "secret", "token", "credential"}

// gluedKeyValueEnd is where the masking of a run at out[bracket:end] ends:
// end itself, or, when the run ends in a credential key (gluedKeys, in any
// letter case) glued onto a separator (an arrow, a colon or an equals sign,
// after blanks) and one unquoted token follows on the same line, the end of
// that token. A token that is itself a key (it holds a colon or an equals
// sign, or a separator follows it), or that a quote or a backslash cuts
// short, is not taken, so the next pair, or another quoted value, stays for
// the rules to read; nor is a quoted value, whose opening and closing quotes
// a forward read can't tell apart, or a value on another line. The token
// also ends at a joiner (a comma, a semicolon or an ampersand) that a key
// and its separator follow, so a pair joined on after it stays for the
// rules, while a value holding a joiner is still taken whole; it has no other length bound, so
// a long word (a URL, a path) after a glued key is masked whole. It reads
// only the run's last bytes and the token, so each run costs time linear in
// what it reads.
func gluedKeyValueEnd(out string, bracket, end int) int {
	key := false
	for _, k := range gluedKeys {
		if end-len(k) > bracket+1 && strings.EqualFold(out[end-len(k):end], k) {
			key = true
			break
		}
	}
	if !key {
		return end
	}
	i := skipBlanks(out, end)
	n := separatorLen(out[i:])
	if n == 0 {
		return end
	}
	j := skipBlanks(out, i+n)
	v := j
	firstJoiner := -1
	for v < len(out) && !strings.ContainsRune(" \t\r\n\"'`:=\\", rune(out[v])) {
		// A joiner ends the value only where a key and its separator follow
		// it, so a value that holds a joiner is still taken whole.
		if strings.ContainsRune(",;&", rune(out[v])) {
			if keyAndSeparatorAt(out, v+1) {
				break
			}
			if firstJoiner < 0 {
				firstJoiner = v
			}
		}
		v++
	}
	// A token cut short by a quote or a backslash may be part of another
	// quoted value, whose quotes only the rules can pair, and one a
	// separator follows is a key: neither is taken. Where the read went past
	// a joiner to get there, the value up to that joiner is still taken, so
	// reading on never masks less than stopping at the joiner would.
	if v == j || (v < len(out) && strings.ContainsRune("\"'`\\", rune(out[v]))) || separatorLen(out[skipBlanks(out, v):]) > 0 {
		if firstJoiner > j {
			return firstJoiner
		}
		return end
	}
	return v
}

// keyAndSeparatorAt says whether a key word (a letter or underscore, then
// letters, digits, underscores, dots or hyphens) and a separator, after
// blanks, start at s[i:].
func keyAndSeparatorAt(s string, i int) bool {
	j := i
	if j >= len(s) || !(s[j] == '_' || (s[j] >= 'a' && s[j] <= 'z') || (s[j] >= 'A' && s[j] <= 'Z')) {
		return false
	}
	for j < len(s) && (s[j] == '_' || s[j] == '.' || s[j] == '-' || (s[j] >= 'a' && s[j] <= 'z') || (s[j] >= 'A' && s[j] <= 'Z') || (s[j] >= '0' && s[j] <= '9')) {
		j++
	}
	return separatorLen(s[skipBlanks(s, j):]) > 0
}

func skipBlanks(s string, i int) int {
	for i < len(s) && (s[i] == ' ' || s[i] == '\t') {
		i++
	}
	return i
}

// separatorLen is the length of the key/value separator at the start of s,
// or 0: an arrow, a colon or an equals sign.
func separatorLen(s string) int {
	for _, sep := range []string{"->", "=>", "→", "⇒", ":", "="} {
		if strings.HasPrefix(s, sep) {
			return len(sep)
		}
	}
	return 0
}

// scrubMarkerTailWords reads the words after a marker that ends at at, as
// scrubMarkerTails says, calls redact for each one taken, and returns where
// it stopped. A word for which kept, when not nil, says true is read past
// but not redacted (markerTable.keptFields).
func scrubMarkerTailWords(s string, at int, kept func(lo, hi int) bool, redact func(lo, hi int)) int {
	for {
		k := at
		for k < len(s) && s[k] == '*' {
			k++ // emphasis that closes around the marker
		}
		bare := k
		for k < len(s) && (s[k] == ' ' || s[k] == '\t') {
			k++
		}
		if k == bare && k < len(s) && (s[k] == ',' || s[k] == '>') {
			k++
			for k < len(s) && (s[k] == ' ' || s[k] == '\t') {
				k++
			}
		}
		if k < len(s) && (s[k] == '"' || s[k] == '\'' || s[k] == '`') {
			k++
		}
		for k < len(s) && s[k] == '*' {
			k++ // markdown emphasis around the word
		}
		if k == at || k >= len(s) {
			return at
		}
		n := k
		for n < len(s) && !markerGlueEndsAt(s, n) {
			n++
		}
		if n < len(s) && s[n] == '[' && markerPrefix(s[n:]) {
			// A key whose value is a marker ("api_key=[redacted]").
			return at
		}
		w := strings.TrimRight(s[k:n], ".:!?*")
		if w != "" && w[0] == '-' {
			v := flagWordValueStart(w)
			if v < 0 || !valueTokenShaped(trimValueEdges(w[v:])) {
				return at
			}
			k += v
			w = w[v:]
		}
		if w == "" || strings.ContainsAny(w, "\\{}$") || emailShapedPattern.MatchString(w) || markerTailPairPattern.MatchString(w) || !valueTokenShaped(trimValueEdges(w)) {
			// A LaTeX or template word ("2\text{K}$", "${VAR}") is markup,
			// an email address names someone, and a key=value word is the
			// next pair, the key-value rule's to read.
			return at
		}
		if kept == nil || !kept(k, k+len(w)) {
			redact(k, k+len(w))
		}
		at = k + len(w)
	}
}

// markerTable reads, for scrubMarkerTails, the plain-text table a marker
// stands in: lines whose cells are split by a tab or two or more spaces,
// as a command prints its listing. A block is a run of non-blank lines with
// the same number of cells, at least two, and its first line is the
// header. Markers are read left to right, so each line is split at most
// twice, and the step stays linear.
type markerTable struct {
	s string
	// next is where the next line to fold into the block starts.
	next int
	// header is the current block's header cells, nil when the block's
	// first line is no header (markerTableHeader); count is its cells.
	header [][2]int
	count  int
	// credential[c] and neutral[c] say whether header cell c names a
	// credential (tableSecretKeyClass) or is neutral
	// (markerTableNeutralHeader).
	credential []bool
	neutral    []bool
	// other[c] counts the header cells before c that are neither: a
	// field under one of them, masked or not, ends what a marker before
	// it keeps, so a marker written there on a later scrub changes
	// nothing.
	other []int
	// indent is the header's indent: a row with another indent has
	// shifted cells and keeps nothing.
	indent int
	// line and cells are the last line folded in and its cells.
	line  int
	cells [][2]int
}

// keptFields returns, for the marker at start, a test that says whether a
// word is the whole of a later cell of the marker's row that sits under a
// neutral column header (markerTableNeutralHeader), with only credential
// or neutral columns between, and reads as a resource's name
// (markerTableResourceName), or nil.
// It is not nil only when the marker is a whole cell of a row under a
// header, at the header's indent, its own column's header names a
// credential (tableSecretKeyClass), and neither its own cell nor the cell
// before it, however far before, keys it (markerTableKeyed,
// markerTableCellKeys; a word kept there, afterKept, does not). Once the
// run redacts a word that is not a whole cell under a credential header,
// the test keeps nothing more. A cell under a
// neutral header is one of the row's other fields, not the value's rest;
// every other word is read as before.
func (t *markerTable) keptFields(start int, afterKept bool) func(lo, hi int) bool {
	s := t.s
	for t.next <= start {
		t.fold()
	}
	if t.header == nil || t.cells[0][0]-t.line != t.indent || (!afterKept && markerTableKeyed(s, start)) {
		return nil
	}
	cells, credential, neutral, other := t.cells, t.credential, t.neutral, t.other
	k := sort.Search(len(cells), func(c int) bool { return cells[c][0] >= start })
	if k == len(cells) || cells[k] != [2]int{start, start + len(Redacted)} || !credential[k] || (!afterKept && k > 0 && markerTableCellKeys(s, cells[k-1])) {
		return nil
	}
	// Once the run redacts a word that is not a whole cell under a
	// credential header, it keeps nothing more: the marker that word
	// leaves would, on a second scrub, start a read with no keep test.
	done := false
	return func(lo, hi int) bool {
		if done {
			return false
		}
		c := sort.Search(len(cells), func(c int) bool { return cells[c][1] > lo })
		whole := c < len(cells) && cells[c] == [2]int{lo, hi}
		if c > k && whole && neutral[c] && other[c] == other[k+1] && markerTableResourceName(s[lo:hi]) {
			return true
		}
		if !whole || !credential[c] {
			done = true
		}
		return false
	}
}

// markerTableCellKeys says whether a cell keys the marker in the cell after
// it (markerIsKeyedValue, read on the cell's own text, so a wide gap does
// not hide it). A marker there does not count (markerTableKeyed).
func markerTableCellKeys(s string, cell [2]int) bool {
	text := s[cell[0]:cell[1]]
	if strings.HasSuffix(text, "]") && len(text) >= len(Redacted) && markerPrefix(text[len(text)-len(Redacted):]) {
		return false
	}
	t := text + " " + Redacted
	return markerIsKeyedValue(t, len(t)-len(Redacted))
}

// fold reads the line at t.next into the block state.
func (t *markerTable) fold() {
	s := t.s
	lo := t.next
	hi := strings.IndexByte(s[lo:], '\n')
	if hi < 0 {
		hi = len(s)
	} else {
		hi += lo
	}
	t.next = hi + 1
	t.line, t.cells = lo, markerTableCells(s, lo, hi)
	switch {
	case len(t.cells) < 2:
		t.header, t.count = nil, 0
	case len(t.cells) == t.count && !markerTableHeader(s, t.cells):
		// The block goes on under its header, if it has one.
	default:
		// A new cell count, or a header line inside a block (a second
		// listing straight after the first), starts a block. A line inside
		// a block can be a data row of upper-case words, so a header there
		// marks a column credential or neutral only where the header before
		// it does too: it can narrow what the block keeps, never widen it.
		inBlock := len(t.cells) == t.count
		prevHeader, prevCredential, prevNeutral := t.header, t.credential, t.neutral
		t.count = len(t.cells)
		t.header = nil
		if markerTableHeader(s, t.cells) && (!inBlock || prevHeader != nil) {
			t.header = t.cells
			t.indent = t.cells[0][0] - lo
			t.credential = make([]bool, t.count)
			t.neutral = make([]bool, t.count)
			t.other = make([]int, t.count+1)
			for c, cell := range t.header {
				_, t.credential[c] = tableSecretKeyClass(s[cell[0]:cell[1]])
				t.neutral[c] = markerTableNeutralHeader(s, cell)
				if inBlock {
					t.credential[c] = t.credential[c] && prevCredential[c]
					t.neutral[c] = t.neutral[c] && prevNeutral[c]
				}
				t.other[c+1] = t.other[c]
				if !t.credential[c] && !t.neutral[c] {
					t.other[c+1]++
				}
			}
		}
	}
}

// markerTableCells splits s[lo:hi], one line, into cells at each tab or
// run of two or more spaces, its indent and line end trimmed away.
func markerTableCells(s string, lo, hi int) [][2]int {
	for hi > lo && (s[hi-1] == '\r' || s[hi-1] == ' ' || s[hi-1] == '\t') {
		hi--
	}
	for lo < hi && (s[lo] == ' ' || s[lo] == '\t') {
		lo++
	}
	var cells [][2]int
	open := lo
	for i := lo; i < hi; {
		if s[i] != ' ' && s[i] != '\t' {
			i++
			continue
		}
		j := i
		for j < hi && (s[j] == ' ' || s[j] == '\t') {
			j++
		}
		if j-i >= 2 || strings.IndexByte(s[i:j], '\t') >= 0 {
			cells = append(cells, [2]int{open, i})
			open = j
		}
		i = j
	}
	if open < hi {
		cells = append(cells, [2]int{open, hi})
	}
	return cells
}

// markerTableHeader says whether a line's cells are a header: each one an
// upper-case label (markerTableLabelPattern) with at least one letter, none of them nor any
// of their words token-shaped, and no marker among them.
func markerTableHeader(s string, cells [][2]int) bool {
	for _, c := range cells {
		cell := s[c[0]:c[1]]
		if !markerTableLabelPattern.MatchString(cell) || !strings.ContainsAny(cell, "ABCDEFGHIJKLMNOPQRSTUVWXYZ") || valueTokenShaped(cell) {
			return false
		}
		for _, w := range strings.Fields(cell) {
			if valueTokenShaped(w) {
				return false
			}
		}
	}
	return true
}

// markerTableLabelPattern is a header cell as a command prints it: upper
// case, digits, blanks and _ . ( ) / -. A row of plain lower-case words is
// not a header.
var markerTableLabelPattern = regexp.MustCompile(`^[A-Z0-9_.()/ -]+$`)

// markerTableNeutralHeader says whether a header cell names a column of a
// listing that holds a resource's name or state, not free text or a
// credential: each of its words is in markerTableNeutralHeaderWords, and it
// is no credential key (tableSecretKeyClass) and no column of values
// (tableHeaderIsValue). A header with any other word is not.
func markerTableNeutralHeader(s string, cell [2]int) bool {
	words := tableHeaderWords(s, cell)
	if len(words) == 0 {
		return false
	}
	for _, w := range words {
		if !markerTableNeutralHeaderWords[w] {
			return false
		}
	}
	_, key := tableSecretKeyClass(s[cell[0]:cell[1]])
	return !key && !tableHeaderIsValue(s, cell)
}

// markerTableNeutralHeaderWords are the header words of a command's
// listing whose column holds a resource's name, place or state. Columns
// of counts, ages, ports and addresses are left out: the marker step does
// not mask what they hold, and a word such as CURRENT can label a
// credential.
var markerTableNeutralHeaderWords = map[string]bool{
	"name": true, "names": true, "namespace": true, "namespaces": true, "pod": true, "pods": true,
	"node": true, "nodes": true, "nominated": true, "cluster": true, "clusters": true, "zone": true,
	"region": true, "status": true, "state": true, "phase": true,
}

// markerTableResourceNamePattern is a resource's name or address as a
// listing prints it: lower-case letters, digits, "-" and ".", a letter or
// digit at each end (a DNS-1123 name, an IPv4 address).
var markerTableResourceNamePattern = regexp.MustCompile(`^[a-z0-9](?:[-a-z0-9.]*[a-z0-9])?$`)

// markerTableUUIDPattern is a UUID, a form some credentials take.
var markerTableUUIDPattern = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)

// markerTableResourceNameMaxPart bounds each part of a resource's name
// between its joiners: a generated suffix or a word, not a token's run.
const markerTableResourceNameMaxPart = 12

// markerTableResourceName says whether a word reads as a resource's name
// (markerTableResourceNamePattern) and not as a token: at most 253 bytes,
// at least one "-" or "." in it, no part between them longer than
// markerTableResourceNameMaxPart, and not a UUID.
func markerTableResourceName(w string) bool {
	if len(w) > 253 || !markerTableResourceNamePattern.MatchString(w) || !strings.ContainsAny(w, "-.") || markerTableUUIDPattern.MatchString(w) {
		return false
	}
	for _, part := range strings.FieldsFunc(w, func(r rune) bool { return r == '-' || r == '.' }) {
		if len(part) > markerTableResourceNameMaxPart {
			return false
		}
	}
	return true
}

// markerLeadEnd returns where the text before the marker at start ends,
// past the blanks, quotes and emphasis markerIsKeyedValue reads over.
func markerLeadEnd(s string, start int) int {
	j := start
	for j > 0 && strings.IndexByte(" \t\"'`*", s[j-1]) >= 0 {
		j--
	}
	return j
}

// markerTableKeyed says whether a marker that is a whole cell is keyed by
// the cell before it (markerIsKeyedValue). A marker in the cell before
// does not count: it is the row's last field, and a value this step
// redacted there leaves one.
func markerTableKeyed(s string, start int) bool {
	j := start
	for j > 0 && (s[j-1] == ' ' || s[j-1] == '\t') {
		j--
	}
	if j > 0 && s[j-1] == ']' && j >= len(Redacted) && markerPrefix(s[j-len(Redacted):]) {
		return false
	}
	return markerIsKeyedValue(s, start)
}

// markerIsKeyedValue says whether the marker at s[start:] is a value: past
// blanks, quotes and emphasis, a credential key and its separator
// ("token: "), a scheme word ("Bearer "), a command-line flag ("--key ") or
// another marker stands before it on its line. A label ("Pod: "), a list
// bullet ("- ") or the word "token" in a sentence does not. Only
// markerKeyedLeadWindow bytes before it are read.
func markerIsKeyedValue(s string, start int) bool {
	lo := max(0, start-markerKeyedLeadWindow)
	j := start
	for j > lo && strings.IndexByte(" \t\"'`*", s[j-1]) >= 0 {
		j--
	}
	if j == lo {
		return false
	}
	sep := false
	switch s[j-1] {
	case '=', ':':
		sep = true
		j--
		for j > lo && strings.IndexByte(" \t\"'`*", s[j-1]) >= 0 {
			j--
		}
	case ']':
		return j-len(Redacted) >= 0 && markerPrefix(s[j-len(Redacted):])
	}
	k := j
	for k > lo && (isWordByte(s[k-1]) || s[k-1] == '-' || s[k-1] == '_' || s[k-1] == '.') {
		k--
	}
	w := s[k:j]
	switch {
	case w == "":
		return false
	case sep:
		return inlineSecretKey(strings.TrimLeft(w, "-"))
	case w[0] == '-':
		f := strings.TrimLeft(w, "-")
		return f != "" && isWordByte(f[0])
	case w == "token":
		return false // a sentence's "the token [redacted]"; a header writes "Token"
	}
	return authSchemeWords[strings.ToLower(w)]
}

// markerKeyedLeadWindow bounds how far before a marker markerIsKeyedValue
// reads.
const markerKeyedLeadWindow = 64

// authSchemeWords are authSchemeCredentialPattern's scheme words, lower
// case.
var authSchemeWords = map[string]bool{
	"bearer": true, "basic": true, "token": true, "apikey": true, "api-key": true, "digest": true,
	"negotiate": true, "ntlm": true, "oauth": true, "hawk": true, "aws4-hmac-sha256": true, "mutual": true,
}

// markerTailPairPattern is a word that opens with a key and its separator.
var markerTailPairPattern = regexp.MustCompile(`^[A-Za-z_][A-Za-z0-9_.\-]*[=:]`)

// emailShapedPattern is an email address, as a word after a marker may be.
var emailShapedPattern = regexp.MustCompile(`^[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+$`)

// wrappedTokenPattern is a token-shaped value, any spaces or tabs, a line
// break, the next line's indent, and the run that starts that line (#8092):
// a value an answer wrapped. Blanks before the break are still the line's
// end, as wrappedTokenNextLine reads them on every later line (#9003). The
// whole match, line break included, becomes one marker, but only where
// wrappedTokenRedacted says the run is the value's rest.
var wrappedTokenPattern = regexp.MustCompile(`(` + inlineTokenValuePattern.String() + `)[ \t]*\r?\n[ \t]*([A-Za-z0-9][` + wrappedRunBytes + `]*)`)

// wrappedRunBytes is the bytes of a wrapped value's run past its first: the
// union of the classes a token's body takes in inlineTokenValuePattern, and
// what a rest line holds (wrappedTokenPattern, wrappedContinuationPattern).
const wrappedRunBytes = `A-Za-z0-9_.-`

// wrappedRunByte says whether a byte is in wrappedRunBytes.
var wrappedRunByte = func() (in [256]bool) {
	re := regexp.MustCompile(`^[` + wrappedRunBytes + `]$`)
	for b := 0; b < 256; b++ {
		in[b] = re.MatchString(string([]byte{byte(b)}))
	}
	return in
}()

// wrappedRestProsePattern is proseSecretPattern anchored at the run's
// start, the noun led by no word but one joined to it ("db.password",
// "x-token"): a run read as a wrapped token's rest that holds a prose
// secret's noun, with its verb on the line below, is a label, not the
// token's rest, and taking it would hide the noun from the prose rule,
// which reads across line breaks. A word on its own line before the noun
// ("db", then "password is ..." on the next line) is still the rest: the
// prose rule reads the noun either way. The check reads as far as the
// prose rule would; it ends within the line the value is on (a quoted
// value never crosses a line break), so the spans of two candidates do not
// overlap and a long answer stays linear.
var wrappedRestProsePattern = regexp.MustCompile(`^[A-Za-z0-9_.-]*?(?:` + proseSecretAtNoun() + `)`)

// proseSecretAtNoun is proseSecretPattern without the words it allows
// before the noun.
func proseSecretAtNoun() string {
	const lead = `(?:the\s+)?(?:[A-Za-z0-9_.-]+\s+)?`
	p := proseSecretPattern.String()
	if strings.Count(p, lead) != 1 {
		panic("answerscrub: proseSecretPattern lost the lead words wrappedRestProsePattern drops")
	}
	return strings.Replace(p, lead, "", 1)
}

// wrappedTokenJoiners are the characters a wrapped token's head may end in:
// the ones a token's own alphabet holds besides letters and digits.
const wrappedTokenJoiners = "-_."

// wrappedTokenEnds is what may follow a wrapped value's rest on its line,
// besides the line's end: a closing bracket. Not a quote, backtick or
// emphasis mark: those also close a key whose opening mark is missing or on
// the line before (`password": ...`), and taking that key as the rest would
// hide its value from the key rules. A wrapped value inside quotes therefore
// keeps its rest, as before this rule. Not a comma: "Afterwards, restart"
// starts a sentence.
const wrappedTokenEnds = ")]}>"

// wrappedTokenRedacted says whether a match is a wrapped value: its head
// ends in a joiner, and its run is the whole of what its line holds up to
// the line's end or a closing bracket (wrappedTokenEnds). A whole token
// may end in a joiner itself (a base64url value does about one time in
// 32), so a run followed by anything else is the answer's own next line and
// is not taken: a key with its separator after it, close, spaced or past a
// closing mark ("client_secret = ...", `password": ...`), whose value the
// key rules then judge; a quoted or emphasised value's rest; a sentence;
// a command; a URL; a list item. A value wrapped in the middle of a
// sentence or inside quotes keeps its rest, as before this rule.
func wrappedTokenRedacted(s string, m []int) bool {
	if m[3] <= m[2] || strings.IndexByte(wrappedTokenJoiners, s[m[3]-1]) < 0 {
		return false
	}
	return wrappedRestTaken(s, m[4], m[5])
}

// wrappedRestTaken says whether the run s[start:end], read as a wrapped
// value's rest, is one: it holds no prose secret's noun with its verb on a
// later line (wrappedRestProsePattern), and it is the whole of what its line
// holds up to the line's end or a closing bracket (wrappedTokenEnds) that is
// not a key's.
func wrappedRestTaken(s string, start, end int) bool {
	if wrappedRestProsePattern.MatchString(s[start:]) {
		return false
	}
	rest := s[end:]
	// Spaces or tabs trailing the run before its line's end are still the
	// line's end: the line holds nothing but the value's rest.
	if eol := strings.TrimLeft(rest, " \t"); eol == "" || eol[0] == '\n' || eol[0] == '\r' {
		return true
	}
	if strings.IndexByte(wrappedTokenEnds, rest[0]) < 0 {
		return false
	}
	// A bracket then a separator is a key, not a value's rest: taking the
	// run would hide the value from the key rules.
	after := strings.TrimLeft(rest, wrappedTokenEnds)
	after = strings.TrimLeft(after, " \t")
	return after == "" || (after[0] != ':' && after[0] != '=')
}

// wrappedContinuationPattern reads the next line's run after a wrapped
// value's rest that ends in a joiner alone on its line (wrappedTokenNextLine).
var wrappedContinuationPattern = regexp.MustCompile(`\A\r?\n[ \t]*([A-Za-z0-9][` + wrappedRunBytes + `]*)`)

// wrappedTokenNextLine extends a wrapped value past its rest when the value
// was wrapped more than once: the rest, ending at end, ends in a joiner and
// is alone on its line (no closing bracket after it), and the next line's
// run is a rest by the same rule (wrappedRestTaken). It returns where the
// next run starts and ends, or -1 when the value stops here. There is no
// cap: a value wrapped across any number of lines, each line one run ending
// in a joiner, is read whole.
//
// What this may swallow: after a wrapped credential, a line that is a single
// word ending in a joiner and nothing else ("pre-", "foo_", "v1.") is read
// as more of the value, and so is the line after it by the same rule, up to
// the first line that is not one run alone or does not end in a joiner. That
// line, if it is a lone run (a word, "Thanks", a bare key such as
// "client_secret" whose separator is on the line after), is taken as the
// value's last part. A whole token that happens to end in a joiner (a
// base64url value does about one time in 32) starts such a chain too. Prose rarely
// stacks words ending in a hyphen one per line, and a false positive redacts
// text rather than leaking a secret.
//
// What this does not join: a value folded at a fixed width (base64 wrapped
// at 64 or 76 characters) breaks wherever the width falls, usually not after
// a joiner, so its lines after the first are not read as its rest. That is a
// documented limit, not a rule this follows.
func wrappedTokenNextLine(s string, end int) (int, int) {
	if end <= 0 || strings.IndexByte(wrappedTokenJoiners, s[end-1]) < 0 {
		return -1, -1
	}
	nl := end + len(s[end:]) - len(strings.TrimLeft(s[end:], " \t"))
	m := wrappedContinuationPattern.FindStringSubmatchIndex(s[nl:])
	if m == nil {
		return -1, -1
	}
	start, stop := nl+m[2], nl+m[3]
	if !wrappedRestTaken(s, start, stop) {
		return -1, -1
	}
	return start, stop
}

// wrappedRestEnd is where a value ending at end stops when it is a wrapped
// value's head: past each line that is its rest (wrappedTokenNextLine) when
// a line break follows the head at once, as wrappedTokenPattern reads a
// head, else end. Seen.Redact reads a tracked value's rest with it.
func wrappedRestEnd(s string, end int) int {
	// Blanks before the break are still the line's end (#9003), as
	// wrappedTokenPattern and wrappedTokenNextLine read them.
	nl := end + len(s[end:]) - len(strings.TrimLeft(s[end:], " \t"))
	if nl >= len(s) || (s[nl] != '\n' && s[nl] != '\r') {
		return end
	}
	for {
		start, stop := wrappedTokenNextLine(s, end)
		if start < 0 {
			return end
		}
		end = stop
	}
}

// scrubWrappedTokens redacts each wrapped token (wrappedTokenPattern) whole,
// and hands sink the token's head and the token joined without its break.
// A match that is no wrap (wrappedTokenRedacted) is not taken, and the
// search resumes at the end of its head, not of the match: the run it read
// as a continuation may start the next token, wrapped too.
func scrubWrappedTokens(s string, sink secretSink) string {
	var sb strings.Builder
	last, pos := 0, 0
	for pos < len(s) {
		m := wrappedTokenPattern.FindStringSubmatchIndex(s[pos:])
		if m == nil {
			break
		}
		for i := range m {
			if m[i] >= 0 {
				m[i] += pos
			}
		}
		if !wrappedTokenRedacted(s, m) {
			pos = m[3]
			continue
		}
		sb.WriteString(s[last:m[0]])
		sb.WriteString(Redacted)
		var joined strings.Builder
		joined.WriteString(s[m[2]:m[3]])
		joined.WriteString(s[m[4]:m[5]])
		// A line that is a whole token by its own shape is tracked on its own
		// too, not only inside the joined value: the first continuation line
		// here, each later one in the loop below.
		emitWholeTokenLine(sink, s[m[4]:m[5]])
		end := m[1]
		// A value wrapped more than once: each further line that is one run
		// alone on its line, after a rest ending in a joiner, is more of it.
		// A builder, not string concatenation: a value over many lines would
		// otherwise copy itself once per line.
		for {
			start, stop := wrappedTokenNextLine(s, end)
			if start < 0 {
				break
			}
			joined.WriteString(s[start:stop])
			emitWholeTokenLine(sink, s[start:stop])
			end = stop
		}
		sink.emit(s[m[2]:m[3]])
		sink.emit(joined.String())
		last, pos = end, end
	}
	if last == 0 {
		return s
	}
	sb.WriteString(s[last:])
	return sb.String()
}

// emitWholeTokenLine tracks one line of a wrapped value on its own when the
// line is a whole token by its own shape (#8321).
func emitWholeTokenLine(sink secretSink, run string) {
	if inlineTokenValuePattern.FindString(run) == run {
		sink.emit(run)
	}
}

// ScrubInline is the defence in depth on the text an executor
// publishes that a model wrote: the identifier a step title names (a
// cluster, a file's tail, a search query, a card's title), a settled card's
// report, and the answer itself (Scrub). Tool arguments, results,
// error messages and model reasoning never reach the bus, because they are
// not published at all (the executor note in the hermes-bridge's
// activity.go); a scrubber is a net, not a contract.
func ScrubInline(s string) string {
	if s == "" || s == Redacted {
		return s
	}
	return scrubGluedAuthorizationLast(scrubInlineJoinedJWTs(s), lastStepParts(s))
}

// scrubInlineJoinedJWTs is ScrubInline as it stands without the glued
// Authorization step: the rules, then the joined JWT parts' last step.
func scrubInlineJoinedJWTs(s string) string {
	return scrubLastStepOf(scrubInlineTo(s, nil), lastStepTexts{parts: jwtJoinedParts(s)})
}

// scrubGluedAuthorizationLast is the glued Authorization step on out, a
// scrub's whole output: it only adds markers to it. Where an Authorization
// key glued onto a value was found (t.gluedAuth), the key already stands
// inside the key-value rule's marker in out, so the auth-scheme rule no
// longer leaves the credential to that rule: the rules read out once more
// and take the credential with their own grammar. Then the credentials t
// holds are redacted where they are left (redactLastStep), the two read
// again until they change nothing, at most glueAuthorizationRounds times, so
// a second scrub changes nothing (#9536).
func scrubGluedAuthorizationLast(out string, t lastStepTexts) string {
	if !t.gluedAuth {
		return out
	}
	creds := lastStepTexts{creds: t.creds}
	// The rules and the credentials, read until they change nothing: the
	// markers this step adds stand where the rules' own read put none, and
	// a second scrub must change nothing. The rules only add markers.
	for range glueAuthorizationRounds {
		next := redactLastStep(scrubInlineTo(out, nil), creds)
		if next == out {
			break
		}
		out = next
	}
	return out
}

// scrubLastStepOf redacts the texts of t left in out (redactLastStep).
// Where that changes out, the rules read it once more, then the texts
// again: a marker where a text stood can make a rule take the value beside
// it, and a second scrub must change nothing.
func scrubLastStepOf(out string, t lastStepTexts) string {
	next := redactLastStep(out, t)
	if next == out {
		return out
	}
	return redactLastStep(scrubInlineTo(next, nil), t)
}

// scrubInlineTo is ScrubInline, handing the values it redacts to sink as
// secretSink says.
func scrubInlineTo(s string, sink secretSink) string {
	if s == "" || s == Redacted {
		return s
	}
	s = scrubInlineRules(s, sink)
	if sink != nil {
		// A sink takes the values and its caller drops the text (the
		// tool-result collector): the listing rule tracks no value, so it
		// has nothing to add there.
		return s
	}
	// The listing rule reads the text the rules above have finished, so
	// each of their results stands. When it changes the text, they read it
	// once more, and then it does: a second scrub must change nothing.
	for round := 0; round < textListingRounds; round++ {
		listed := scrubTextListings(s)
		if listed == s {
			break
		}
		s = scrubInlineRules(listed, nil)
	}
	return s
}

// scrubInlineRules runs inlineScrubRules over s, handing the values they
// redact to sink.
func scrubInlineRules(s string, sink secretSink) string {
	// When the marker step changes the text, the rules read it once more: a
	// value it cut away from a marker can leave a word that an earlier rule
	// then takes whole ("--password abc[REDACTED]<value>"), and a second
	// scrub must change nothing.
	for round := 0; round < 2; round++ {
		var beforeTail string
		for _, r := range inlineScrubRules {
			if r.name == "marker-tail" {
				beforeTail = s
			}
			s = r.fn(s, sink)
		}
		if s == beforeTail {
			break
		}
	}
	return s
}

// scrubPrefixedTokens redacts each match of inlineTokenValuePattern and
// hands it to sink. A token's body may end in letters, so a credential key
// glued straight onto a token ("<token>password=<value>") is read as part
// of it (#9310). Where gluedKeyStart finds such a key, only the token
// before the key is redacted and handed to sink; the key and its separator
// stay in the text for the key-value rule, which then reads the value.
func scrubPrefixedTokens(s string, sink secretSink) string {
	ms := inlineTokenValuePattern.FindAllStringIndex(s, -1)
	if ms == nil {
		return s
	}
	var sb strings.Builder
	last := 0
	for _, m := range ms {
		lo, hi := m[0], m[1]
		if s[lo:hi] == Redacted {
			continue
		}
		if k := gluedKeyStart(s, lo, hi); k > lo {
			hi = k
		}
		sb.WriteString(s[last:lo])
		sb.WriteString(Redacted)
		sink.emit(s[lo:hi])
		last = hi
	}
	sb.WriteString(s[last:])
	return sb.String()
}

// hasGluedKeyStem says whether s holds one of gluedKeyStems, ignoring case.
func hasGluedKeyStem(s string) bool {
	l := strings.ToLower(s)
	for _, w := range gluedKeyStems {
		if strings.Contains(l, w) {
			return true
		}
	}
	return false
}

// gluedKeyStart returns where a credential key glued onto the end of the
// token s[lo:hi] starts, or -1. The key is read as the key-value rule reads
// one (letters, digits, "_", "." and "-", trailing "_" trimmed) from inside
// the token on to a separator and a value (gluedKeySeparatorAt), and may
// run past hi where the token's alphabet stops short of a key byte. It is
// the shortest strong key (secretKeyClassOf) ending there, which may start
// with a "." or "_" (".key", ".pem"); a start inside the token counts only when the bytes before it are
// still a whole token by their own shape. A key starting at or past hi
// leaves the token whole. At most gluedKeyMaxLen starts are read, behind a
// hasGluedKeyStem gate, so a match costs time in proportion to its length.
func gluedKeyStart(s string, lo, hi int) int {
	// The key may run past the token's end when the token's alphabet stops
	// short of a key byte ("_" after an npm_ or AKIA body): read it on to the
	// separator.
	e := hi
	for e < len(s) && e-hi < gluedKeyMaxLen && (markerGlueWordByte(s[e]) || s[e] == '.' || s[e] == '-') {
		e++
	}
	if !gluedKeySeparatorAt(s, e) {
		return -1
	}
	// A cheap gate before the key tests: a strong key holds one of these
	// stems, so a tail without one is no glued key.
	if !hasGluedKeyStem(s[max(lo, e-gluedKeyMaxLen):e]) {
		return -1
	}
	// The shortest strong key ending at e is the key: bytes before it are
	// not part of it ("E_token" is "token" with a token's last byte in
	// front). One starting at or past hi leaves the token whole, and the
	// key-value rule reads the key after it.
	for k := e - 1; k > lo && k >= e-gluedKeyMaxLen; k-- {
		if k < hi {
			if c := s[k]; !(markerGlueWordByte(c) || c == '.' || c == '-') {
				return -1
			}
		}
		// Only a strong key (secretKeyClassOf): the key-value rule then masks
		// its value whatever it is, so the cut never shows token bytes beside
		// a value that stays.
		key := strings.TrimRight(s[k:e], "_")
		if key == "" || !inlineSecretKey(key) || secretKeyClassOf(key) != strongSecretKeyClass {
			continue
		}
		if k >= hi {
			return -1
		}
		if tok := s[lo:k]; inlineTokenValuePattern.FindString(tok) == tok {
			return k
		}
	}
	return -1
}

// gluedKeySeparatorAt says whether a key's separator and a value start at
// s[i]: blanks (or a "*" or "_" left as text, as the key-value rule allows),
// a "=" or ":", then a byte that is not a blank, a line break, "=" or ":".
// Blanks may come between a ":" and the value, and between a "=" and the
// value when blanks came before the "=" too. A "=" with nothing, a blank or
// another "=" straight after it is not read as a separator, so a token
// ending in a key-like word and base64 padding ("<body>key==") is redacted
// whole.
func gluedKeySeparatorAt(s string, i int) bool {
	blankBefore := false
	for i < len(s) && (s[i] == ' ' || s[i] == '\t' || s[i] == '*' || s[i] == '_') {
		blankBefore = blankBefore || s[i] == ' ' || s[i] == '\t'
		i++
	}
	if i >= len(s) || s[i] != '=' && s[i] != ':' {
		return false
	}
	sep := s[i]
	i++
	if sep == ':' || blankBefore {
		for i < len(s) && (s[i] == ' ' || s[i] == '\t') {
			i++
		}
	}
	return i < len(s) && strings.IndexByte(gluedKeyValueStops, s[i]) < 0
}

// redactSubmatch replaces group of each match of re in s with the marker,
// where keep (nil for always) says so.
func redactSubmatch(re *regexp.Regexp, s string, group int, keep func(s string, m []int) bool) string {
	return redactSubmatchTo(re, s, group, keep, nil)
}

// redactSubmatchTo is redactSubmatch, handing each value it redacts to
// sink.
func redactSubmatchTo(re *regexp.Regexp, s string, group int, keep func(s string, m []int) bool, sink secretSink) string {
	return redactNamedSubmatch(re, s, group, -1, keep, sink)
}

// redactNamedSubmatch is redactSubmatchTo handing a value to sink only
// where the key in keyGroup names a credential outright
// (keyClearlyNamesSecret); keyGroup -1 hands every value.
func redactNamedSubmatch(re *regexp.Regexp, s string, group, keyGroup int, keep func(s string, m []int) bool, sink secretSink) string {
	return redactNamedSubmatchSpan(re, s, group, keyGroup, keep, sink, false)
}

// redactNamedSubmatchSpan is redactNamedSubmatch that, with codeSpan, gives
// a code span's closing backtick back to the text (closingBacktickOutside).
// Only the command-line flag rules pass it: their value runs to whitespace,
// so it alone takes a span's closing backtick.
func redactNamedSubmatchSpan(re *regexp.Regexp, s string, group, keyGroup int, keep func(s string, m []int) bool, sink secretSink, codeSpan bool) string {
	ms := re.FindAllStringSubmatchIndex(s, -1)
	if ms == nil {
		return s
	}
	var sb strings.Builder
	last := 0
	for _, m := range ms {
		lo, hi := m[2*group], m[2*group+1]
		if lo < last || hi <= lo || s[lo:hi] == Redacted || (keep != nil && !keep(s, m)) {
			continue
		}
		if codeSpan {
			hi = closingBacktickOutside(s, lo, hi)
		}
		sb.WriteString(s[last:lo])
		sb.WriteString(Redacted)
		if keyGroup < 0 || keyClearlyNamesSecret(s[m[2*keyGroup]:m[2*keyGroup+1]]) {
			sink.emit(s[lo:hi])
		}
		last = hi
	}
	if last == 0 {
		return s
	}
	sb.WriteString(s[last:])
	return sb.String()
}

// closingPunctuation is what may follow a code span's closing backtick and
// still be handed back to the text with it (closingBacktickOutside).
const closingPunctuation = ").,;:!?]}"

// closingBacktickOutside gives the text back from the backtick that closes
// a markdown code span the value sits in: an unquoted value inside an open
// span (an odd count of backticks earlier on its line) ends at its last
// backtick, and that backtick and whatever the value rule took after it
// (closingPunctuation only) stay in the text. Everything before it is still
// redacted, a backtick inside the value included. Outside a code span, or
// for a quoted value, the span is unchanged.
func closingBacktickOutside(s string, lo, hi int) int {
	if hi-lo < 2 || s[lo] == '"' || s[lo] == '\'' {
		return hi
	}
	k := strings.LastIndexByte(s[lo:hi], '`')
	if k < 1 || strings.Trim(s[lo+k+1:hi], closingPunctuation) != "" {
		// No backtick, or one with more of the value after it than
		// closing punctuation: the value's own, redacted whole.
		return hi
	}
	// The closing delimiter is the whole run of backticks the value ends
	// in (a span may open with two, "``--password=x``"), and a span is open
	// before the value when an odd number of backtick runs precede it on
	// the line.
	for k > 0 && s[lo+k-1] == '`' {
		k--
	}
	if k < 1 {
		return hi
	}
	line := strings.LastIndexByte(s[:lo], '\n') + 1
	if backtickRuns(s[line:lo])%2 == 1 {
		return lo + k
	}
	return hi
}

// backtickRuns counts the maximal runs of backticks in s.
func backtickRuns(s string) int {
	runs := 0
	for i := 0; i < len(s); i++ {
		if s[i] == '`' && (i == 0 || s[i-1] != '`') {
			runs++
		}
	}
	return runs
}

// scrubWrappedAuthSchemeCredentials redacts a credential after an auth
// scheme word that was wrapped past its line (#8409), whole, under the
// wrapped-value rule: it ends in a joiner alone on its line, and each line
// after it is a rest (wrappedTokenNextLine) until one doesn't end in a
// joiner, with no cap on the lines. It runs before the rules that read a
// value within one line (a key's, the scheme word's own), which would take
// the first line and leave the rest; they then find the marker and pass
// over it. A credential after a scheme word needn't be token-shaped, so the
// token-wrapped rule doesn't take it. After an authorization key (the
// key/value rule redacts what follows the scheme word whatever its shape)
// the joined credential is taken as it is; elsewhere it is judged as the
// scheme word's rule judges one (authSchemeCredentialLooksReal), and after
// Bearer or Basic, pieces that are each a plain word are prose ("Basic
// auth-" then "entication"). One that isn't wrapped is left to the other
// rules. A joined credential that is token-shaped goes to sink, as the
// token-wrapped rule hands over the values it joins, and so does each
// prefixed token in any of its pieces.
func scrubWrappedAuthSchemeCredentials(s string, sink secretSink) string {
	ms := authSchemeCredentialPattern.FindAllStringSubmatchIndex(s, -1)
	if ms == nil {
		return s
	}
	var sb strings.Builder
	last := 0
	for _, m := range ms {
		lo, hi := m[4], m[5]
		if lo < last || hi <= lo {
			continue
		}
		var joined strings.Builder
		joined.WriteString(s[lo:hi])
		plain := isPlainWord(strings.TrimRight(s[lo:hi], wrappedTokenJoiners))
		end := hi
		for {
			start, stop := wrappedTokenNextLine(s, end)
			if start < 0 {
				break
			}
			joined.WriteString(s[start:stop])
			plain = plain && isPlainWord(strings.TrimRight(s[start:stop], wrappedTokenJoiners))
			end = stop
		}
		if end == hi {
			continue
		}
		cred := joined.String()
		if !afterAuthorizationKeyMarked(s, m[0]) {
			scheme := strings.ToLower(s[m[2]:m[3]])
			if (scheme == "bearer" || scheme == "basic") && plain {
				continue
			}
			if !authSchemeCredentialLooksReal(scheme, cred) {
				continue
			}
		}
		sb.WriteString(s[last:lo])
		sb.WriteString(Redacted)
		if valueTokenShaped(trimValueEdges(cred)) {
			sink.emit(cred)
		}
		// A prefixed token in any piece goes to sink on its own, as the
		// token-prefix rule, which no longer sees the span, would hand it
		// over (the pattern matches within a line only).
		for _, tok := range inlineTokenValuePattern.FindAllString(s[lo:end], -1) {
			sink.emit(tok)
		}
		last = end
	}
	if last == 0 {
		return s
	}
	sb.WriteString(s[last:])
	return sb.String()
}

// authSchemeCredentialRedacted says whether a credential after a scheme
// word is redacted here: not where an Authorization key leads it on its
// line (the key=value rule takes the whole value there, a Digest's
// parameters included). After Bearer or Basic, as before this rule had
// value shapes, any credential of 8 bytes or more is redacted unless it is
// one of the dictionary words prose puts after either, in lower case or
// capitalised ("basic monitoring", "Basic Authentication",
// authSchemeProseWords): an all-letter credential is redacted. After the
// other scheme words, which are ordinary English too (a token, a digest),
// only a token-shaped one.
func authSchemeCredentialRedacted(s string, m []int) bool {
	if afterAuthorizationKey(s, m[0]) {
		return false
	}
	// A rule that ran first (a wrapped token) left its placeholder here, or
	// the answer quotes the broker's marker; the value stops before its "]",
	// so taking it would leave a stray one. A value glued on is
	// scrubAuthSchemeMarkerValues's, and one written after the marker is
	// scrubMarkerTails's; both run after the key-value rule.
	if markerPrefix(s[m[4]:]) {
		return false
	}
	return authSchemeCredentialLooksReal(s[m[2]:m[3]], s[m[4]:m[5]])
}

// scrubAuthSchemeCredentials redacts the credential after a scheme word
// (authSchemeCredentialRedacted). A credential that runs into a marker
// ("Bearer <value>[REDACTED]") stops before the marker's "]", since the
// value class does: it is judged as read, and when it is redacted the
// marker goes with it, so no stray "]" is left.
func scrubAuthSchemeCredentials(s string) string {
	ms := authSchemeCredentialPattern.FindAllStringSubmatchIndex(s, -1)
	if ms == nil {
		return s
	}
	var b strings.Builder
	last := 0
	for _, m := range ms {
		lo, hi := m[4], m[5]
		if lo < last || s[lo:hi] == Redacted || !authSchemeCredentialRedacted(s, m) {
			continue
		}
		if i := strings.IndexByte(s[lo:hi], '['); i > 0 && markerPrefix(s[lo+i:]) {
			hi = lo + i + len(Redacted)
		}
		b.WriteString(s[last:lo])
		b.WriteString(Redacted)
		last = hi
	}
	if last == 0 {
		return s
	}
	b.WriteString(s[last:])
	return b.String()
}

// afterAuthorizationKey says whether an authorization key and its separator
// lead the scheme word at s[at:] on its line (authHeaderKVLeadPattern). Only
// a bounded tail of the line is read: reading back to the line's start for
// every match made a long single line (minified JSON) cost the square of its
// length.
func afterAuthorizationKey(s string, at int) bool {
	tail := s[max(0, at-authHeaderLeadWindow):at]
	if i := strings.LastIndexByte(tail, '\n'); i >= 0 {
		tail = tail[i+1:]
	}
	return authHeaderKVLeadPattern.MatchString(tail)
}

// authHeaderKVLeadNormalizedPattern is authHeaderKVLeadPattern for a tail
// that normalizeMarkdown has read: a lone emphasis or code mark may still
// stand before the separator, as round 2's raw check allowed, and a mark that
// opens after the separator stays lone too, since its pair lies past the
// tail ("Authorization: *Bearer ...").
var authHeaderKVLeadNormalizedPattern = regexp.MustCompile("(?i)authorization[*_`]*\\\\?[\"']?[ \t*_`]*[:=][ \t*_`]*\\\\?[\"']?[ \t*_`]*$")

// afterAuthorizationKeyMarked is afterAuthorizationKey read through the
// markdown the key/value rule reads through (normalizeMarkdown: paired
// emphasis and code marks, a short parenthetical before the colon, an arrow
// for a separator): the wrapped rule stands in for that rule after such a
// key, so it reads the same text that rule reads.
func afterAuthorizationKeyMarked(s string, at int) bool {
	tail := s[max(0, at-authHeaderLeadWindow):at]
	if i := strings.LastIndexByte(tail, '\n'); i >= 0 {
		tail = tail[i+1:]
	}
	n, _ := normalizeMarkdown(tail)
	return authHeaderKVLeadNormalizedPattern.MatchString(n)
}

// authSchemeCredentialLooksReal is authSchemeCredentialRedacted's judgement
// of the credential itself, after the scheme word scheme.
func authSchemeCredentialLooksReal(scheme, credential string) bool {
	cred := trimValueEdges(credential)
	switch strings.ToLower(scheme) {
	case "bearer", "basic":
		return len(cred) >= 8 && !(isPlainWord(cred) && authSchemeProseWords[strings.ToLower(cred)])
	}
	return valueTokenShaped(cred)
}

// scrubAuthSchemeMarkerValues redacts text glued straight onto a marker
// after a scheme word ("Bearer [REDACTED]<value>", #9090): it goes with the
// marker. The auth-scheme rule's value class stops at the marker's "]", so
// it reads none of it. It runs after the key-value rule, so a value that
// rule takes whole (an Authorization line's rest) is already one marker
// here. This package's own marker is an earlier rule's, whose value is
// already gone, so the text after it is left to scrubMarkerTails. A word
// written after the marker is scrubMarkerTails's too.
func scrubAuthSchemeMarkerValues(s string) string {
	ms := authSchemeCredentialPattern.FindAllStringSubmatchIndex(s, -1)
	if ms == nil {
		return s
	}
	var b strings.Builder
	last := 0
	for _, m := range ms {
		// This package's own marker is an earlier rule's, written for a
		// value it already took: what follows it is read as written.
		if m[4] < last || !markerPrefix(s[m[4]:]) || strings.HasPrefix(s[m[4]:], Redacted) {
			continue
		}
		lo, hi := m[4], m[4]+markerGluedEnd(s[m[4]:])
		if hi == m[4]+len(Redacted) {
			// Nothing glued on: a word after the marker is scrubMarkerTails's.
			continue
		}
		b.WriteString(s[last:lo])
		b.WriteString(Redacted)
		last = hi
	}
	if last == 0 {
		return s
	}
	b.WriteString(s[last:])
	return b.String()
}

// authHeaderLeadWindow bounds how far before a scheme word the
// authorization key is looked for: far more than the key, its quotes and
// separator take.
const authHeaderLeadWindow = 256

// authSchemeProseWords are the dictionary words of eight letters or more
// that prose puts after Bearer or Basic as an adjective. A shorter word is
// never redacted there (the eight-byte floor).
var authSchemeProseWords = map[string]bool{
	"authentication": true, "authenticated": true, "authenticating": true, "authorization": true,
	"authorisation": true, "authorized": true, "credential": true, "credentials": true, "password": true,
	"passwords": true, "username": true, "usernames": true, "security": true, "protocol": true,
	"protocols": true, "challenge": true, "challenges": true, "settings": true, "configuration": true,
	"configured": true, "information": true, "knowledge": true, "understanding": true,
	"troubleshooting": true, "monitoring": true, "networking": true, "functionality": true,
	"connectivity": true, "operations": true, "operation": true, "commands": true, "workloads": true,
	"workflow": true, "workflows": true, "validation": true, "verification": true, "scheduling": true,
	"observability": true, "permissions": true, "principal": true, "principals": true, "requests": true,
	"response": true, "responses": true, "required": true, "optional": true, "enabled": true,
	"disabled": true, "supported": true, "features": true, "endpoint": true, "endpoints": true,
	"mechanism": true, "mechanisms": true, "strategy": true, "approach": true, "examples": true,
	"scenario": true, "scenarios": true, "guidance": true, "overview": true, "concepts": true,
	"metrics": true, "logging": true, "alerting": true, "policies": true, "template": true,
	"templates": true, "structure": true, "standard": true, "requirements": true, "properties": true,
	"principle": true, "principles": true, "checklist": true, "constraints": true, "privileges": true,
	"identity": true, "identities": true, "accounts": true, "resources": true, "services": true,
}

// isPlainWord says whether w is letters only, in lower case after an
// optional capital: a dictionary word's spelling, not a token's.
func isPlainWord(w string) bool {
	if w == "" {
		return false
	}
	start := 0
	if w[0] >= 'A' && w[0] <= 'Z' {
		start = 1
	}
	return start < len(w) && isLowerWord(w[start:])
}

// pgpassEntryRedacted tells a password file entry from a timestamp or an
// IPv6 address with as many colons: the host names a host (a letter or a
// dot in it, or the * wildcard, and not a timestamp's date and hour), and
// the database or user field holds something a run of hex digits does not.
func pgpassEntryRedacted(s string, m []int) bool {
	host := s[m[2]:m[3]]
	if timestampHostPattern.MatchString(host) {
		return false
	}
	if host != "*" && !strings.ContainsAny(host, ".abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ") {
		return false
	}
	for _, f := range []string{s[m[4]:m[5]], s[m[6]:m[7]]} {
		for i := 0; i < len(f); i++ {
			c := f[i]
			if !(c >= '0' && c <= '9' || c >= 'a' && c <= 'f' || c >= 'A' && c <= 'F') {
				return true
			}
		}
	}
	return false
}

func scrubCLISecretFlags(s string, sink secretSink) string {
	notAFlag := func(group int) func(s string, m []int) bool {
		return func(s string, m []int) bool { return !strings.HasPrefix(s[m[2*group]:m[2*group+1]], "-") }
	}
	s = redactNamedSubmatchSpan(cliUserPassPattern, s, 4, -1, nil, sink, true)
	s = redactNamedSubmatchSpan(cliSpacedPassPattern, s, 2, -1, notAFlag(2), sink, true)
	s = redactNamedSubmatchSpan(cliAttachedPassPattern, s, 2, -1, nil, sink, true)
	s = redactNamedSubmatchSpan(cliLDAPPassPattern, s, 2, -1, notAFlag(2), sink, true)
	s = redactNamedSubmatchSpan(cliPassphraseArgPattern, s, 2, -1, nil, sink, true)
	// A flag whose name is a credential key (flagValueRedacted).
	flagValue := func(s string, m []int) bool {
		return flagValueRedacted(s[m[4]:m[5]], s[m[6]:m[7]], s[m[8]:m[9]])
	}
	// A flag's value is handed to sink only under a name that names a
	// credential outright.
	s = redactNamedSubmatchSpan(cliLongSecretFlagPattern, s, 4, 2, flagValue, sink, true)
	s = redactNamedSubmatchSpan(cliLongSecretFlagDashedPattern, s, 4, 2, flagValue, sink, true)
	s = redactNamedSubmatchSpan(cliSingleDashSecretFlagPattern, s, 4, 2, flagValue, sink, true)
	s = redactNamedSubmatchSpan(cliSingleDashSecretFlagDashedPattern, s, 4, 2, flagValue, sink, true)
	argListValue := func(s string, m []int) bool {
		return flagValueRedacted(s[m[2]:m[3]], " ", s[m[4]:m[5]])
	}
	s = redactNamedSubmatchSpan(cliArgListJSONPattern, s, 2, 1, argListValue, sink, true)
	return redactNamedSubmatchSpan(cliArgListYAMLPattern, s, 2, 1, argListValue, sink, true)
}

// flagValueRedacted says whether a flag's value is redacted: the flag's
// name is a credential key, a spaced value is not the next flag, and the
// value passes keyedValueRedacted (so --token-ttl 30m and --password-file
// /path stay, and --include-secrets followed by a line continuation does).
func flagValueRedacted(name, sep, value string) bool {
	if !inlineSecretKey(name) {
		return false
	}
	if sep != "=" && sep != ":" && strings.HasPrefix(value, "-") {
		return false
	}
	return keyedValueRedacted(name, value, false)
}

func scrubYAMLSecretBlocks(s string) string {
	if !strings.Contains(s, "data:") && !strings.Contains(s, "stringData:") {
		return s
	}
	lines := strings.Split(s, "\n")
	inSecretBlock := false
	blockIndent := 0
	for i, line := range lines {
		trimmedLine := strings.TrimRight(line, "\r")
		if m := yamlSecretBlockHeaderPattern.FindStringSubmatch(trimmedLine); m != nil {
			inSecretBlock = true
			blockIndent = len(m[1])
			continue
		}
		if !inSecretBlock {
			continue
		}
		if strings.TrimSpace(trimmedLine) == "" || strings.HasPrefix(strings.TrimSpace(trimmedLine), "#") {
			continue
		}
		indent := len(trimmedLine) - len(strings.TrimLeft(trimmedLine, " \t"))
		if indent <= blockIndent {
			inSecretBlock = false
			if m := yamlSecretBlockHeaderPattern.FindStringSubmatch(trimmedLine); m != nil {
				inSecretBlock = true
				blockIndent = len(m[1])
			}
			continue
		}
		if em := yamlBlockEntryPattern.FindStringSubmatch(trimmedLine); em != nil {
			val := strings.TrimSpace(em[2])
			if val != "" && val != "{}" && val != "[]" && val != "|" && val != ">" && val != "|-" && val != ">-" && val != Redacted {
				cr := ""
				if strings.HasSuffix(line, "\r") {
					cr = "\r"
				}
				lines[i] = em[1] + Redacted + em[3] + cr
			}
		}
	}
	return strings.Join(lines, "\n")
}

// scrubProseSecrets redacts the value of prose that states a secret
// (proseSecretPattern), as proseValueRedacted says, matched with the
// markdown around the noun and the value normalised away ("the
// **password** is `x`").
// proseMarkedAssignmentPattern is a prose label that ends in a key, a mark
// left against it, and "=": an assignment. Its group is the key.
var proseMarkedAssignmentPattern = regexp.MustCompile(`([A-Za-z0-9_.-]+)[*_]+\s*=\s*$`)

// keyValueOwnsProseLabel says whether the key/value rule takes a prose
// label's value instead: an assignment whose key it classifies as a secret
// key redacts whole there, while the prose value stops at punctuation
// (#6201). Any other label keeps the prose redaction.
func keyValueOwnsProseLabel(label string) bool {
	m := proseMarkedAssignmentPattern.FindStringSubmatch(label)
	return m != nil && inlineSecretKey(strings.TrimRight(m[1], "_"))
}

// pairKeyAt reads the text at lo in n as the key of a pair: a key, a = or :
// and the pair's value. For a prose value n[lo:hi] it holds that the value
// ends at or before the pair's value, or has only the backslash of the pair
// value's escaped opening quote. It returns the key and where the pair's
// value starts.
func pairKeyAt(n string, lo, hi int) (key string, valueAt int, ok bool) {
	loc := inlineKVSecretAtStartPattern.FindStringSubmatchIndex(n[lo:])
	if loc == nil {
		return "", 0, false
	}
	valueAt = lo + loc[1]
	if valueAt < hi && !(valueAt+1 == hi && escapedQuoteLen(n[valueAt:]) > 0) {
		return "", 0, false
	}
	return strings.TrimRight(n[lo+loc[4]:lo+loc[5]], "_"), valueAt, true
}

// escapedQuoteLen is the length of the escaped quote that s starts with, a
// backslash and " or ', or 0.
func escapedQuoteLen(s string) int {
	if strings.HasPrefix(s, `\"`) || strings.HasPrefix(s, `\'`) {
		return len(`\"`)
	}
	return 0
}

// pairValueSpan is the span of the first word of the value that starts at
// at in s: behind the value's opening quote, plain or escaped, the run up
// to a blank, a line end or a quote; with no quote, the run up to a byte of
// pairValueEndBytes. The backslash of an escaped quote behind the run is no
// part of it.
func pairValueSpan(s string, at int) (lo, hi int) {
	ends := pairValueEndBytes
	if q := escapedQuoteLen(s[at:]); q > 0 {
		at, ends = at+q, quotedPairValueEndBytes
	} else if at < len(s) && (s[at] == '"' || s[at] == '\'') {
		at, ends = at+1, quotedPairValueEndBytes
	}
	end := strings.IndexAny(s[at:], ends)
	if end < 0 {
		end = len(s) - at
	}
	if end > 0 && s[at+end-1] == '\\' && escapedQuoteLen(s[at+end-1:]) > 0 {
		end--
	}
	return at, at + end
}

// leadingEscapesLen is the length of the backslash escapes of a line break,
// a carriage return or a tab that s starts with, each with the backslashes
// in front of its own (the escapes that escapesWrittenOut writes out), or 0.
func leadingEscapesLen(s string) int {
	at := 0
	for {
		i := at
		for i < len(s) && s[i] == '\\' {
			i++
		}
		if _, ok := escapeAt(s, i); i == at || !ok {
			return at
		}
		at = i + 1
	}
}

// scrubProseSecrets also reads the pair at its value. A prose value can be
// the key of a pair ("the token is API_TOKEN='x'", "the password is:" and
// "password: x" on the next line):
//
//   - Each pair of the key/value rule whose key a span of this rule reaches
//     is redacted here, as that rule redacts it in the text
//     (kvSpansBehind).
//   - Where a redacted prose value is a key that is no secret key
//     (pairKeyAt), also straight after the backslash escape of a
//     line break or a tab, the first word of the pair's value is redacted
//     when it is token-shaped (valueTokenShaped), unless it starts a pair
//     with a secret key, which stays whole for the key/value rule.
func scrubProseSecrets(s string, sink secretSink) string {
	return scrubNormalized(s, sink, func(n string, code [][2]int, rec func(lo, hi int, named bool)) {
		// The spans that this rule redacts in n, in the order of the text:
		// the prose values, and the first words of the pairs' values.
		var taken, values, words [][2]int
		take := func(lo, hi int, named bool) {
			taken = append(taken, [2]int{lo, hi})
			values = append(values, [2]int{lo, hi})
			rec(lo, hi, named)
		}
		for _, m := range proseSecretPattern.FindAllStringSubmatchIndex(n, -1) {
			lo, hi := m[4], m[5]
			if strings.HasPrefix(n[lo:], Redacted) {
				// An earlier rule's marker: the value class stops before
				// "]", so it would read "[redacted" as a value (#8092).
				continue
			}
			if markerPrefix(n[lo:]) {
				// A marker in another letter case, such as the broker's, is
				// skipped the same way, unless a code span holds it with more
				// text: that span is the value, and is read as one (#8920).
				// Text glued straight onto it goes with it, when that text
				// reads as the value (#9090).
				if end, ok := codeSpanEnd(code, lo); !ok || strings.EqualFold(n[lo:end], Redacted) {
					if g := lo + markerGluedEnd(n[lo:]); g > lo+len(Redacted) && proseValueRedacted(n[lo+len(Redacted):g]) {
						take(lo, g, clearSecretNounPattern.MatchString(n[m[2]:m[3]]))
					}
					continue
				}
			}
			if end, ok := codeSpanEnd(code, lo); ok && n[lo:end] != Redacted && proseValueRedacted(n[lo:end]) {
				hi = end // a code-spanned value ends at its closing backtick
			}
			if keyValueOwnsProseLabel(n[m[2]:m[3]]) {
				continue
			}
			if n[lo:hi] == Redacted || !proseValueRedacted(n[lo:hi]) {
				continue
			}
			named := clearSecretNounPattern.MatchString(n[m[2]:m[3]])
			take(lo, hi, named)
			key, valueAt, ok := pairKeyAt(n, lo+leadingEscapesLen(n[lo:hi]), hi)
			if !ok || inlineSecretKey(key) {
				continue
			}
			vlo, vhi := pairValueSpan(n, valueAt)
			if inner, _, ok := pairKeyAt(n, vlo, vlo); ok && inlineSecretKey(inner) {
				continue
			}
			if valueTokenShaped(n[vlo:vhi]) {
				taken = append(taken, [2]int{vlo, vhi})
				words = append(words, [2]int{vlo, vhi})
				rec(vlo, vhi, named)
			}
		}
		if len(taken) > 0 {
			kvSpansBehind(n, code, taken, values, words, rec)
		}
	})
}

// kvSpan is a span that the key/value rule redacts, and whether its key
// names a credential outright.
type kvSpan struct {
	lo, hi int
	named  bool
}

// kvSpansBehind reports, through rec, the spans of the key/value rule for
// the pairs that the spans of the prose rule reach. taken is each span of
// the prose rule: its values, and the first words of pairs' values (words).
// It reads n two times:
//
//   - As it is: the spans of each pair whose key a span of taken reaches.
//     The key of a pair is the text from where the pair starts to its first
//     span.
//   - With the prose values written over (proseValuesMasked): the spans of
//     each pair that an added span reaches, a first word or a span of the
//     first read, and of each pair that such a span reaches in turn. A pair
//     in the value of the first one ("b: x" in "a: b: x") is read here under
//     its own key.
func kvSpansBehind(n string, code [][2]int, taken, values, words [][2]int, rec func(lo, hi int, named bool)) {
	reported := map[kvSpan]bool{}
	report := func(span kvSpan) {
		if !reported[span] {
			reported[span] = true
			rec(span.lo, span.hi, span.named)
		}
	}
	added := slices.Clone(words)
	starts, spansOf := kvPairsOf(n, code)
	sort.Slice(taken, func(i, j int) bool { return taken[i][0] < taken[j][0] })
	next := 0 // the first span of taken that can reach a key
	for _, start := range starts {
		spans := spansOf[start]
		for next < len(taken) && taken[next][1] <= start {
			next++
		}
		if next == len(taken) || taken[next][0] >= spans[0].lo {
			continue
		}
		for _, span := range spans {
			added = append(added, [2]int{span.lo, span.hi})
			report(span)
		}
	}
	if len(added) == 0 {
		return
	}
	added = mergeSpans(added)
	starts, spansOf = kvPairsOf(proseValuesMasked(n, values), code)
	next, reach := 0, 0 // the first span of added that can reach a pair; where the reported spans end
	for _, start := range starts {
		spans := spansOf[start]
		end := start
		for _, span := range spans {
			end = max(end, span.hi)
		}
		for next < len(added) && added[next][1] <= start {
			next++
		}
		if reach <= start && (next == len(added) || added[next][0] >= end) {
			continue
		}
		for _, span := range spans {
			reach = max(reach, span.hi)
			report(span)
		}
	}
}

// kvPairsOf is the pairs that the key/value rule redacts in n: where each
// pair starts, in the order of the text, and its spans.
func kvPairsOf(n string, code [][2]int) (starts []int, spansOf map[int][]kvSpan) {
	spansOf = map[int][]kvSpan{}
	kvPairSecretSpans(n, code, func(pairStart, lo, hi int, named bool) {
		if _, known := spansOf[pairStart]; !known {
			starts = append(starts, pairStart)
		}
		spansOf[pairStart] = append(spansOf[pairStart], kvSpan{lo, hi, named})
	})
	sort.Ints(starts)
	return starts, spansOf
}

// proseValuesMasked is n with each byte of each span of values written
// over with the marker's closing bracket, so that the text keeps its
// length. A span that is written over holds no key.
func proseValuesMasked(n string, values [][2]int) string {
	masked := []byte(n)
	closing := Redacted[len(Redacted)-1]
	for _, value := range values {
		for i := value[0]; i < value[1]; i++ {
			masked[i] = closing
		}
	}
	return string(masked)
}

// scrubInlineKVSecrets redacts the value after a credential key and a = or
// :, as keyedValueRedacted says. It matches on the text with the markdown
// around keys and values normalised away (normalizeMarkdown), so a bold or
// code-spanned key, a code-spanned value, a parenthetical before the colon
// or an arrow for a separator reads as the plain pair, and it redacts the
// value where it stands in s. A bare lower-case key used as a label in the
// middle of a sentence ("rotate the token: run ...") keeps a value that is
// one plain word.
//
// Text inside a JSON, Go or shell string holds its line breaks and tabs as
// backslash escapes, and a key straight after one stands glued to the
// escape's last byte. The text is read a second time with the escapes
// written out (escapesWrittenOut), for those keys only: such a key then
// opens a line or follows a blank, and its pair is read as it is with the
// line break or the blank itself. What either read finds is redacted.
func scrubInlineKVSecrets(s string, sink secretSink) string {
	n, idx, code := normalizeMarkdownSpans(s)
	var spans [][2]int
	// A span that both reads report is tracked one time.
	var tracked map[[2]int]bool
	rec := func(lo, hi int, named bool) {
		if hi <= lo {
			return
		}
		if idx != nil {
			lo, hi = idx[lo], idx[hi-1]+1
		}
		span := [2]int{lo, hi}
		spans = append(spans, span)
		if named && !tracked[span] {
			if tracked == nil {
				tracked = make(map[[2]int]bool)
			}
			tracked[span] = true
			sink.emit(s[lo:hi])
		}
	}
	kvPairSecretSpans(n, code, func(_, lo, hi int, named bool) { rec(lo, hi, named) })
	return redactSpans(s, mergeSpans(spans))
}

// kvPairSecretSpans runs the two reads of scrubInlineKVSecrets on n, the
// second one for the keys after an escape only, and reports each span that
// kvSecretSpans finds with the place where its pair starts: its key, an
// opening quote included.
func kvPairSecretSpans(n string, code [][2]int, report func(pairStart, lo, hi int, named bool)) {
	// kvSecretSpans asks only for each pair before it reports the pair's
	// spans, so pairStart is the start of the pair that a span belongs to.
	pairStart := 0
	rec := func(lo, hi int, named bool) { report(pairStart, lo, hi, named) }
	kvSecretSpans(n, code, func(at int) bool {
		pairStart = at
		return true
	}, rec)
	if written, ok := escapesWrittenOut(n); ok {
		kvSecretSpans(written, code, func(at int) bool {
			pairStart = at
			return at > 0 && written[at-1] != n[at-1]
		}, rec)
	}
}

// escapesWrittenOut is s with each backslash escape of a line break, a
// carriage return or a tab written out at the same length, so every byte
// keeps its place: \n is a line break and a blank, \r a carriage return and
// a blank, \t two blanks. Backslashes in front of the escape's own, as a
// string escaped two times has them, are part of it and are blanks too. A
// key after an escaped line break then opens a line. ok is false when s
// holds no such escape. Any other backslash sequence is left as written.
func escapesWrittenOut(s string) (written string, ok bool) {
	if strings.IndexByte(s, '\\') < 0 {
		return "", false
	}
	var out []byte
	for i := 0; i < len(s); i++ {
		if s[i] != '\\' {
			continue
		}
		last := i
		for last+1 < len(s) && s[last+1] == '\\' {
			last++
		}
		c, isEscape := escapeAt(s, last+1)
		if !isEscape {
			i = last
			continue
		}
		if out == nil {
			out = []byte(s)
		}
		out[i] = c
		for j := i + 1; j <= last+1; j++ {
			out[j] = ' '
		}
		i = last + 1
	}
	if out == nil {
		return "", false
	}
	return string(out), true
}

// escapeAt reads the letter after a backslash at s[at]: the byte that
// escapesWrittenOut writes for the escape, a blank for a tab, or ok false
// when the letter makes no escape that it writes out.
func escapeAt(s string, at int) (c byte, ok bool) {
	if at >= len(s) {
		return 0, false
	}
	switch s[at] {
	case 'n':
		return '\n', true
	case 'r':
		return '\r', true
	case 't':
		return ' ', true
	}
	return 0, false
}

// noSpan is the rec of a pair that kvSecretSpans reads and does not report.
func noSpan(int, int, bool) {}

// kvSecretSpans reports, through rec, the span of each value
// scrubInlineKVSecrets redacts in s. With only, it reports a pair only where
// only says so of the place its key (an opening quote included) starts; each
// other pair is read and not reported, so the loop goes on as it does in a
// read of the whole text.
func kvSecretSpans(s string, code [][2]int, only func(at int) bool, rec func(lo, hi int, named bool)) {
	pos := 0
	var quotes lineQuotes
	// A later pair of a run is read out of turn (below); after it the loop
	// goes on from resumeAt, the place it goes on from with no such pair,
	// also when the later pair's value ends the text.
	laterPair, resumeAt := false, 0
	for pos < len(s) || resumeAt > 0 {
		if laterPair {
			laterPair = false
		} else if resumeAt > 0 {
			pos, resumeAt = resumeAt, 0
		}
		loc := inlineKVSecretPattern.FindStringSubmatchIndex(s[pos:])
		if loc == nil {
			return
		}
		matchStart := pos + loc[0]
		matchEnd := pos + loc[1]
		openQuote := s[pos+loc[2] : pos+loc[3]]
		key := strings.TrimRight(s[pos+loc[4]:pos+loc[5]], "_")
		closeQuote := s[pos+loc[6] : pos+loc[7]]
		sep := s[pos+loc[10]]
		// Only a blank counts here, not a mark the separator group allows.
		hadPreSepSpace := strings.ContainsAny(s[pos+loc[8]:pos+loc[10]], " \t")
		hadPostSepSpace := loc[9] > loc[11]
		pos = matchEnd
		if !inlineSecretKey(key) {
			continue
		}
		rec := rec
		if only != nil && !only(matchStart) {
			rec = noSpan
		}
		rest := s[matchEnd:]
		if rest == "" || rest[0] == '\r' || rest[0] == '\n' {
			continue
		}
		if sep == '=' && !hadPreSepSpace && hadPostSepSpace && isFollowingKVAssignment(rest) {
			continue
		}
		codeEnd, coded := codeSpanEnd(code, matchEnd)
		if sloc := inlineAuthSchemePrefixPattern.FindStringSubmatchIndex(rest); sloc != nil {
			matchEnd += sloc[1]
			rest = rest[sloc[1]:]
			pos = matchEnd
		}
		lineLeading := isLineLeadingKVKey(s, matchStart)
		class := secretKeyClassOf(key)
		named := keyClearlyNamesSecret(key)
		redacts := func(v, after string) bool {
			return classValueRedacted(class, v, sep == ':' && runsOnAsSentence(after))
		}
		// A code-spanned value is bounded by its backticks, like a quoted
		// one: the span is redacted whole when it reads as the value, or
		// when its first word does (a credential and a note after it).
		if coded && codeEnd > matchEnd {
			span := s[matchEnd:codeEnd]
			first := span
			if ws := strings.IndexAny(span, " \t"); ws >= 0 {
				first = span[:ws]
			}
			if span != Redacted && (redacts(span, "") || first != span && redacts(first, "")) {
				rec(matchEnd, codeEnd, named)
				pos = codeEnd
			}
			continue
		}
		if openQuote != "" && closeQuote == "" && sep == ':' && !strings.HasPrefix(rest, `"`) && !strings.HasPrefix(rest, `'`) && !strings.HasPrefix(rest, `\"`) && !strings.HasPrefix(rest, `\'`) {
			var closeIdx int
			if len(openQuote) == 2 {
				closeIdx = findUnescapedEscapedQuote(rest, openQuote[1])
			} else {
				closeIdx = findUnescapedQuote(rest, openQuote[0])
			}
			if closeIdx >= 0 {
				if redacts(rest[:closeIdx], "") {
					rec(matchEnd, matchEnd+closeIdx, named)
					pos = matchEnd + closeIdx
				}
				continue
			}
		}
		lineEndIn := func(t string) int {
			if nl := strings.IndexAny(t, "\r\n"); nl >= 0 {
				return nl
			}
			return len(t)
		}
		switch {
		case strings.HasPrefix(rest, `\"`), strings.HasPrefix(rest, `\'`):
			q := rest[:2]
			afterOpen := rest[2:]
			closeIdx := findUnescapedEscapedQuote(afterOpen, q[1])
			end := closeIdx
			if closeIdx < 0 {
				end = lineEndIn(afterOpen)
			}
			if !redacts(afterOpen[:end], "") {
				continue
			}
			rec(matchEnd+2, matchEnd+2+end, named)
			pos = matchEnd + 2 + end
			if closeIdx >= 0 {
				pos += 2
			}
		case strings.HasPrefix(rest, `"`), strings.HasPrefix(rest, `'`):
			q := rest[0]
			afterOpen := rest[1:]
			closeIdx := findUnescapedQuote(afterOpen, q)
			end := closeIdx
			if closeIdx < 0 {
				end = lineEndIn(afterOpen)
			}
			val := afterOpen[:end]
			schemeEnd := 0
			if sloc := inlineAuthSchemePrefixPattern.FindStringSubmatchIndex(val); sloc != nil && closeIdx >= 0 {
				schemeEnd = sloc[1]
			}
			if !redacts(val[schemeEnd:], "") {
				continue
			}
			rec(matchEnd+1+schemeEnd, matchEnd+1+end, named)
			pos = matchEnd + 1 + end
			if closeIdx >= 0 {
				pos++
			}
		case strings.HasPrefix(rest, Redacted), markerIsWholeValue(rest, !(sep == ':' && openQuote == "" && closeQuote == "" && lineLeading)):
			// This package's own marker is an earlier rule's, so it is skipped
			// as it stands; another letter case is one the answer quotes.
			pos = matchEnd + len(Redacted)
		default:
			if sep == ':' && openQuote == "" && closeQuote == "" && lineLeading {
				lineRest := strings.TrimRight(rest[:lineEndIn(rest)], " \t")
				if n, ok := firstTokenBeforeLaterPair(lineRest); ok && !strings.ContainsAny(lineRest, "{}") {
					if redacts(lineRest[:n], "") {
						rec(matchEnd, matchEnd+n, named)
						pos = matchEnd + n
					}
					continue
				}
				if lineRest != "" && !strings.ContainsAny(lineRest, "{};") && !hasLaterInlineKVAssignment(lineRest) {
					if redacts(lineRest, "") {
						rec(matchEnd, matchEnd+len(lineRest), named)
						pos = matchEnd + len(lineRest)
					}
					continue
				}
			}
			if markerPrefix(rest) {
				// A marker with text glued straight onto it: the value class
				// stops at the marker's "]", so the glued text is read as the
				// value and goes with the marker (#9090). With nothing glued on,
				// the marker is skipped whole, not read as "[redacted" (#8920).
				g := markerGluedEnd(rest)
				if g > len(Redacted) && redacts(rest[len(Redacted):g], rest[g:]) {
					rec(matchEnd, matchEnd+g, named)
					pos = matchEnd + g
				} else {
					pos = matchEnd + len(Redacted)
				}
				continue
			}
			valLen := 0
			for valLen < len(rest) {
				if strings.HasPrefix(rest[valLen:], `\"`) || strings.HasPrefix(rest[valLen:], `\'`) {
					break
				}
				c := rest[valLen]
				if c == ' ' || c == '\t' || c == '\n' || c == '\r' || c == '"' || c == '\'' || c == ',' || c == ')' || c == '}' || c == ']' || c == '>' {
					break
				}
				if c == ';' && (sep == '=' || valLen+1 >= len(rest) || rest[valLen+1] == ' ' || rest[valLen+1] == '\t') {
					break
				}
				valLen++
			}
			if valLen == 0 || !redacts(rest[:valLen], rest[valLen:]) {
				continue
			}
			rec(matchEnd, matchEnd+valLen, named)
			pos = matchEnd + valLen
			// In a run of pairs with no blank between them
			// (password=x&token="y") the scan above ends after a later pair's
			// key and separator, at the quote that opens its value. The loop
			// reads that pair next, as its own pair, and then goes on from
			// the quote.
			if k, ok := tailKeyStart(rest[:valLen]); ok && quotes.opensAt(s, pos) {
				laterPair, resumeAt, pos = true, pos, matchEnd+k
			}
		}
	}
}

// lineQuotes counts the quotes on the line up to a place that only moves
// forward through the text, so that one read of the text costs one pass. It
// counts the two quote characters apart, and an escaped quote apart from a
// plain one.
type lineQuotes struct {
	at     int
	counts [quoteKinds]int
}

// quoteKindAt is which kind of quote stands at s[at:], and how many bytes it
// takes: a plain " or ', or one behind a backslash.
func quoteKindAt(s string, at int) (kind, n int) {
	if at >= len(s) {
		return 0, 0
	}
	switch s[at] {
	case '"':
		return 0, 1
	case '\'':
		return 1, 1
	case '\\':
		if plain, m := quoteKindAt(s, at+1); m == 1 {
			return plain + escapedQuoteKinds, 1 + m
		}
	}
	return 0, 0
}

// opensAt says whether a quote stands at s[at:] and opens a quoted text: an
// even count of its kind stands before it on its line. A quote with an odd
// count before it closes what an earlier one opened.
func (q *lineQuotes) opensAt(s string, at int) bool {
	for q.at < at {
		if s[q.at] == '\n' {
			q.counts = [quoteKinds]int{}
		}
		kind, n := quoteKindAt(s, q.at)
		if n == 0 || q.at+n > at || apostropheAt(s, q.at) {
			q.at++
			continue
		}
		q.counts[kind]++
		q.at += n
	}
	kind, n := quoteKindAt(s, at)
	return n > 0 && q.counts[kind]%2 == 0
}

// tailKeyStart says whether an unquoted value ends in a key and its
// separator, and where in the value that key starts.
func tailKeyStart(value string) (int, bool) {
	sepAt := len(value) - 1
	if sepAt < 0 || !strings.Contains(kvSeparators, value[sepAt:]) {
		return 0, false
	}
	k := sepAt
	for k > 0 && isKVKeyByte(value[k-1]) {
		k--
	}
	return k, k < sepAt
}

// apostropheAt says whether a ' at s[at] stands between two letters or
// digits, as in "don't": it is part of a word, and lineQuotes does not count
// it.
func apostropheAt(s string, at int) bool {
	return s[at] == '\'' && at > 0 && at+1 < len(s) && isWordByte(s[at-1]) && isWordByte(s[at+1])
}

// isKVKeyByte says whether c can stand in a key inlineKVSecretPattern reads.
func isKVKeyByte(c byte) bool {
	return isWordByte(c) || c == '_' || c == '.' || c == '-'
}

var (
	// envNameValueFlowPattern is a Kubernetes env entry, a name followed by
	// a literal value sibling, in JSON or a flow mapping (a comma between),
	// an unquoted value ending at , } or ]; envNameValueBlockPattern is the
	// same in block YAML (- name: X, then value: y on the next line, a
	// comment after the name allowed), an unquoted value running to its
	// line's end, comment and all, for envUnquotedValue to cut;
	// envValueNamePattern is the flow one with the value first. valueFrom
	// is not a value. Each value match ends within its own line or at a
	// flow separator, so a scan of one long line stays linear.
	envNameValueFlowPattern  = regexp.MustCompile(`(?:^|[\s{,\[-])["']?name["']?[ \t]*:[ \t]*["']?([A-Za-z_][A-Za-z0-9_.-]*)["']?[ \t]*,[ \t]*(?:\r?\n[ \t]*)?["']?value["']?[ \t]*:[ \t]*("(?:[^"\\\r\n]|\\.)*"|'[^'\r\n]*'|[^,}\]\r\n]*[^,}\]\r\n \t])`)
	envNameValueBlockPattern = regexp.MustCompile(`(?:^|[\s{,\[-])["']?name["']?[ \t]*:[ \t]*["']?([A-Za-z_][A-Za-z0-9_.-]*)["']?[ \t]*(?:[ \t]+#[^\r\n]*)?\r?\n[ \t]*["']?value["']?[ \t]*:[ \t]*("(?:[^"\\\r\n]|\\.)*"|'[^'\r\n]*'|[^\r\n]*[^\r\n \t])`)
	envValueNamePattern      = regexp.MustCompile(`(?:^|[\s{,\[-])["']?value["']?[ \t]*:[ \t]*("(?:[^"\\\r\n]|\\.)*"|'[^'\r\n]*'|[^,}\]\r\n]*[^,}\]\r\n \t])[ \t]*,[ \t]*(?:\r?\n[ \t]*)?["']?name["']?[ \t]*:[ \t]*["']?([A-Za-z_][A-Za-z0-9_.-]*)["']?`)
)

// scrubEnvNameValuePairs redacts the literal value of a Kubernetes env
// entry whose name is a credential key (DB_PASSWORD), as the name's class
// says (classValueRedacted): the name and the value are separate fields,
// so the key-value rule never links them.
func scrubEnvNameValuePairs(s string, sink secretSink) string {
	if !strings.Contains(s, "name") || !strings.Contains(s, "value") {
		return s
	}
	var spans [][2]int
	pair := func(re *regexp.Regexp, nameG, valueG int) {
		for _, m := range re.FindAllStringSubmatchIndex(s, -1) {
			name := s[m[2*nameG]:m[2*nameG+1]]
			if !inlineSecretKey(name) {
				continue
			}
			lo, hi := m[2*valueG], m[2*valueG+1]
			var decoded string
			// The value's candidate ends, the first that reads as a value
			// taken: a quoted value's closing quote; an unquoted one's
			// line end, then its first , } or ] (a note, a URL or another
			// value after it on the line).
			var ends []int
			// segs[i] is where ends[i]'s line text stops, a comment after the
			// value included: on a credential key's line a comment that
			// reads as a value is redacted with it (commentReadsAsValue).
			var segs []int
			cutAt := -1 // an unquoted value's first , } or ]
			unquoted := false
			if hi-lo >= 2 && (s[lo] == '"' || s[lo] == '\'') && s[hi-1] == s[lo] {
				decoded, _, _ = yamlQuoted(s[lo:hi])
				lo, hi = lo+1, hi-1
				ends = []int{hi}
				segs = []int{hi}
			} else {
				if strings.HasPrefix(s[lo:hi], "#") {
					// YAML reads no value here, but a commented-out value on
					// a credential key's line is still redacted, as a
					// line-end read redacted it. It is not tracked as the
					// value (it is not the value YAML reads), but a pair
					// inside it is, as other rules would have found it.
					if commentReadsAsValue(name, s[lo:hi]) {
						spans = append(spans, [2]int{lo, hi})
						if sink != nil {
							scrubEnvRest("value: "+strings.TrimLeft(s[lo+1:hi], " \t"), sink)
						}
					}
					continue
				}
				unquoted = true
				ends = []int{lo + envUnquotedValue(s[lo:hi])}
				segs = []int{lo + len(strings.TrimRight(s[lo:hi], " \t"))}
				if cut := strings.IndexAny(s[lo:hi], ",}]"); cut >= 0 {
					ends = append(ends, lo+envUnquotedValue(s[lo:lo+cut]))
					segs = append(segs, lo+len(strings.TrimRight(s[lo:lo+cut], " \t")))
					cutAt = lo + cut
				}
			}
			if sloc := inlineAuthSchemePrefixPattern.FindStringIndex(s[lo:hi]); sloc != nil {
				lo += sloc[1] // the scheme word stays, as under a key
			}
			var reads, readSegs []int // the candidate ends that read as a value, in order, and their line text's stops
			for i, end := range ends {
				if end > lo && !strings.Contains(s[lo:end], Redacted[:len(Redacted)-1]) && classValueRedacted(secretKeyClassOf(name), s[lo:end], false) {
					reads = append(reads, end)
					readSegs = append(readSegs, segs[i])
				}
			}
			if len(reads) == 0 {
				continue
			}
			hi = reads[0]
			v := s[lo:hi]
			redactHi := hi
			if after := strings.TrimLeft(s[hi:readSegs[0]], " \t"); strings.HasPrefix(after, "#") && commentReadsAsValue(name, after) {
				redactHi = readSegs[0]
			}
			spans = append(spans, [2]int{lo, redactHi})
			if keyClearlyNamesSecret(name) {
				sink.emit(v)
				// The value cut at its first , } or ] is tracked too when
				// it also reads as one: the line's whole text may hold a
				// note after it, which an answer leaves off.
				for _, end := range reads[1:] {
					if end != hi {
						sink.emit(s[lo:end])
					}
				}
				// A quoted value is also tracked as its escapes read
				// (a JSON or YAML "\"" is the value's own quote), past a
				// scheme word as the value itself is.
				if sloc := inlineAuthSchemePrefixPattern.FindStringIndex(decoded); sloc != nil {
					decoded = decoded[sloc[1]:]
				}
				if decoded != "" && decoded != v {
					sink.emit(decoded)
				}
			}
			if unquoted && (cutAt < 0 || redactHi > cutAt) && sink != nil {
				// The whole line went as the value: what other rules would
				// have found in it (", password: x", "Password=x" in a DSN,
				// a URL's credential), before or after its first , } or ],
				// is still tracked, as it is when the value ends at the cut
				// or isn't read as an env value at all. In its line context
				// ("value: ..."), so a key inside it is not read as starting
				// a line of its own, which would read its value to the
				// line's end. A comment redacted with the value
				// (commentReadsAsValue) is read too.
				scrubEnvRest("value: "+s[lo:redactHi], sink)
			} else if !unquoted && sink != nil {
				// A quoted value's content is read the same way: a pair
				// inside it ("Password=x" in a quoted DSN) is tracked, as
				// it is when the entry isn't read as an env value at all
				// (#7372).
				scrubEnvRest("value: "+s[lo:hi], sink)
			}
		}
	}
	pair(envNameValueFlowPattern, 1, 2)
	pair(envNameValueBlockPattern, 1, 2)
	pair(envValueNamePattern, 2, 1)
	return redactSpans(s, spans)
}

// scrubEnvRest is scrubInlineTo, run for what it tracks over env value text
// the env rule redacted whole: an unquoted value read to its line's end, a
// quoted value's content, or a commented-out value; set in init, since the
// rules include scrubEnvNameValuePairs itself.
var scrubEnvRest func(s string, sink secretSink) string

func init() { scrubEnvRest = scrubInlineTo }

// commentReadsAsValue reports whether comment, a YAML comment ("# ...") on
// credential key name's value line, reads as a value under that key: its
// text past the # is what the key's class redacts. A commented-out or
// annotated value is then redacted, as it is when the line is read to its
// end; a bare marker ("# none") is not.
func commentReadsAsValue(name, comment string) bool {
	text := strings.TrimSpace(strings.TrimPrefix(strings.TrimSpace(comment), "#"))
	return text != "" && classValueRedacted(secretKeyClassOf(name), text, false)
}

// envUnquotedValue is the length of an unquoted env value with a trailing
// comment (a # after a blank, or one opening the value) and the blanks
// before it taken off.
func envUnquotedValue(v string) int {
	if strings.HasPrefix(v, "#") {
		return 0
	}
	for _, c := range []string{" #", "\t#"} {
		if i := strings.Index(v, c); i >= 0 {
			v = v[:i]
		}
	}
	return len(strings.TrimRight(v, " \t"))
}

// scrubMarkdownTables redacts the value cells of a markdown table that
// names a credential key: in a row whose first cell is one, every cell
// after it but those under a listing or description header (a row shorter
// than its header: its last cell), unless the table has a header with no
// value column (tableValueHeaderWords) whose second column's header shows
// a listing of resources or checks (| Namespace | Status | Age |) or a
// description of each key (tableHeaderIsListing); under
// a header cell that is one, that column's cells in every row below the
// delimiter row. A cell is read with its markdown normalised away
// and redacted where it stands. Only a key whose class is strong counts
// (tableSecretKeyClass); a bare credential noun heads a column of names as
// often as of values, so under one a value must be token-shaped.
//
// Rows are split twice, once with a pipe inside a paired code span read as
// cell content and once at every pipe, and the spans of both are redacted:
// backticks that pair across cells can merge columns, so neither split
// alone decides which cell is under which header.
func scrubMarkdownTables(s string, sink secretSink) string {
	if !strings.Contains(s, "|") {
		return s
	}
	spans := append(markdownTableSpans(s, sink, true), markdownTableSpans(s, sink, false)...)
	return redactSpans(s, mergeSpans(spans))
}

// mergeSpans is spans with every overlapping pair joined, so redactSpans
// skips none of a span's bytes.
func mergeSpans(spans [][2]int) [][2]int {
	if len(spans) < 2 {
		return spans
	}
	sort.Slice(spans, func(i, j int) bool { return spans[i][0] < spans[j][0] })
	out := [][2]int{spans[0]}
	for _, sp := range spans[1:] {
		if last := &out[len(out)-1]; sp[0] < last[1] {
			last[1] = max(last[1], sp[1])
			continue
		}
		out = append(out, sp)
	}
	return out
}

// markdownTableSpans is the value-cell spans scrubMarkdownTables redacts,
// with rows split as markdownTableCells does under codeAware.
func markdownTableSpans(s string, sink secretSink, codeAware bool) [][2]int {
	var spans [][2]int
	var block [][][2]int
	flush := func() {
		if len(block) >= 2 && markdownDelimiterRow(s, block[1]) {
			spans = append(spans, tableBlockSpans(s, block[0], block[2:], true, sink)...)
		} else if len(block) > 0 {
			spans = append(spans, tableBlockSpans(s, nil, block, true, sink)...)
		}
		block = block[:0]
	}
	for lineStart := 0; lineStart < len(s); {
		lineEnd := strings.IndexByte(s[lineStart:], '\n')
		if lineEnd < 0 {
			lineEnd = len(s)
		} else {
			lineEnd += lineStart
		}
		if cells := markdownTableCells(s, lineStart, lineEnd, codeAware); cells != nil {
			block = append(block, cells)
		} else {
			flush()
		}
		lineStart = lineEnd + 1
	}
	flush()
	return spans
}

// tableBlockSpans is the value-cell spans of one table, by the rule
// scrubMarkdownTables describes: header is the cells of its header row, or
// nil for a table with none, and rows are the cells of each row below it.
// A row of delimiter cells is passed over. keyRows says whether a row whose
// first cell is a credential key is read by that cell; sink gets each
// tracked value. The markdown-table rule and the listing rule
// (scrubTextListings) call it. Each header cell is read a fixed number of
// times for the table (tableColumnsOf), not for each row, and each row cell
// a bounded number of times, so the cost is linear in the cells.
func tableBlockSpans(s string, header [][2]int, rows [][][2]int, keyRows bool, sink secretSink) [][2]int {
	if header != nil && kubectlSecretListingHeader(s, header) && kubectlSecretListingRows(s, rows) {
		// `kubectl get secrets` as a table lists Secrets, never their
		// values: its DATA is a key count. Only when every row reads
		// as kubectl's own, so the header alone can't carry a value
		// past the scrub.
		return nil
	}
	t := tableColumnsOf(s, header, keyRows)
	var spans [][2]int
	for _, r := range rows {
		spans = append(spans, t.rowSpans(s, r, sink)...)
	}
	return spans
}

// tableColumns is what the header of a table says of its columns: the
// columns under a credential header (credential, with the value policy of
// the key and whether the key names a secret), whether a row whose first
// cell is a credential key is read by that cell (firstCellKeys), and the
// columns the values of such a row stand in (valueCols; nil: every cell
// after the first).
type tableColumns struct {
	credential    map[int]tableCredentialColumn
	firstCellKeys bool
	valueCols     []int
}

type tableCredentialColumn struct {
	class secretKeyClass
	named bool
}

// tableColumnsOf reads header, the cells of a table's header row or nil
// for a table with none, as tableBlockSpans says. It reads each header cell
// a fixed number of times.
func tableColumnsOf(s string, header [][2]int, keyRows bool) tableColumns {
	t := tableColumns{credential: map[int]tableCredentialColumn{}, firstCellKeys: keyRows}
	for c, cell := range header {
		if class, ok := tableSecretKeyClass(s[cell[0]:cell[1]]); ok {
			t.credential[c] = tableCredentialColumn{class, tableKeyNamed(s, cell)}
		}
	}
	if h := header; len(h) >= 2 {
		hasValue := false
		for c := 1; c < len(h); c++ {
			switch {
			case tableHeaderIsValue(s, h[c]):
				hasValue = true
				t.valueCols = append(t.valueCols, c)
			case !tableHeaderIsListing(s, h[c]):
				t.valueCols = append(t.valueCols, c)
			}
		}
		if !hasValue {
			t.firstCellKeys = keyRows && !tableHeaderIsListing(s, h[1])
		}
	}
	return t
}

// rowSpans is the value-cell spans of r, the cells of one row of the
// table, by the rule of tableBlockSpans. A row of delimiter cells has none.
func (t tableColumns) rowSpans(s string, r [][2]int, sink secretSink) [][2]int {
	if markdownDelimiterRow(s, r) {
		return nil
	}
	var spans [][2]int
	if len(r) >= 2 && t.firstCellKeys {
		if class, ok := tableSecretKeyClass(s[r[0][0]:r[0][1]]); ok {
			named := tableKeyNamed(s, r[0])
			cols := t.valueCols
			if cols == nil {
				for c := 1; c < len(r); c++ {
					cols = append(cols, c)
				}
			}
			short := true
			for _, c := range cols {
				if c >= len(r) { // cols is in rising order
					break
				}
				short = false
				spans = append(spans, tableCellSpans(s, r[c], class, named, sink)...)
			}
			if short { // a row shorter than its header: its last cell
				spans = append(spans, tableCellSpans(s, r[len(r)-1], class, named, sink)...)
			}
		}
	}
	for c := range r {
		if col, ok := t.credential[c]; ok {
			spans = append(spans, tableCellSpans(s, r[c], col.class, col.named, sink)...)
		}
	}
	return spans
}

// markdownTableCells is the content span of each cell of a table row (a
// line that opens with a pipe and holds another), trimmed of spaces, or nil
// for a line that is not one. A pipe escaped with a backslash is content.
func markdownTableCells(s string, lo, hi int, codeAware bool) [][2]int {
	line := strings.TrimRight(s[lo:hi], "\r")
	trimmed := strings.TrimLeft(line, " \t")
	if !strings.HasPrefix(trimmed, "|") || strings.Count(trimmed, "|") < 2 {
		return nil
	}
	// Under codeAware, a pipe inside a paired code span is the cell's
	// content: the answer is published as written, so a value it pushes
	// past is still there.
	var inSpan []bool
	if codeAware {
		inSpan = make([]bool, len(line))
		for _, c := range markPairedMarkdownRuns(line, 0, len(line), make([]bool, len(line)), nil) {
			for i := c[0]; i < c[1]; i++ {
				inSpan[i] = true
			}
		}
	}
	inCode := func(i int) bool { return inSpan != nil && inSpan[i] }
	var pipes []int
	for i := 0; i < len(line); i++ {
		if line[i] == '\\' {
			i++
			continue
		}
		if line[i] == '|' && !inCode(i) {
			pipes = append(pipes, lo+i)
		}
	}
	end := lo + len(line)
	if strings.TrimSpace(s[pipes[len(pipes)-1]+1:end]) != "" {
		pipes = append(pipes, end)
	}
	var cells [][2]int
	for k := 0; k+1 < len(pipes); k++ {
		a, b := pipes[k]+1, pipes[k+1]
		for a < b && (s[a] == ' ' || s[a] == '\t') {
			a++
		}
		for b > a && (s[b-1] == ' ' || s[b-1] == '\t') {
			b--
		}
		cells = append(cells, [2]int{a, b})
	}
	return cells
}

var markdownDelimiterCellPattern = regexp.MustCompile(`^:?-+:?$`)

func markdownDelimiterRow(s string, cells [][2]int) bool {
	for _, c := range cells {
		if !markdownDelimiterCellPattern.MatchString(s[c[0]:c[1]]) {
			return false
		}
	}
	return len(cells) > 0
}

var (
	// tableValueHeaderWords name a column of values: a table with one is a
	// key/value table whatever its other headers say.
	tableValueHeaderWords = map[string]bool{
		"value": true, "values": true, "decoded": true, "content": true, "contents": true,
		"plaintext": true, "secret": true, "password": true, "credential": true, "encoded": true,
		"base64": true, "b64": true, "data": true,
	}
	// tableListingHeaderWords are header words of a listing whose first
	// column names resources or checks, not keys (| Namespace | Status |
	// Age |, | Check | Status | Detail |), and of a table whose second
	// column describes the key in the first (| Field | Meaning |).
	tableListingHeaderWords = map[string]bool{
		"status": true, "state": true, "phase": true, "age": true, "namespace": true, "namespaces": true,
		"ready": true, "restarts": true, "node": true, "nodes": true, "check": true, "checks": true,
		"result": true, "severity": true, "cluster": true, "clusters": true, "created": true, "health": true,
		"finding": true, "findings": true, "pod": true, "pods": true, "zone": true, "region": true,
		"description": true, "meaning": true, "purpose": true, "notes": true, "note": true, "usage": true,
		"explanation": true, "comment": true, "comments": true,
	}
	tableKeyCellPattern = regexp.MustCompile(`^[A-Za-z][A-Za-z0-9_.-]*(?: [A-Za-z0-9_.-]+){0,3}$`)
	// bareCredentialNouns head a table column of names as often as one of
	// values (| Secret | Namespace |).
	// nonCredentialQualifiers are words that, before a bare credential
	// noun, name a feature or a setting, not a credential.
	nonCredentialQualifiers = map[string]bool{
		"binary": true, "rbac": true, "rotation": true, "type": true, "name": true, "count": true,
		"ttl": true, "expiry": true, "header": true, "scheme": true, "mode": true, "policy": true,
	}
	bareCredentialNouns = map[string]bool{
		"secret": true, "secrets": true, "token": true, "tokens": true, "credential": true,
		"credentials": true, "key": true, "keys": true, "cookie": true, "authorization": true,
	}
)

// tableHeaderWords is a header cell's words, the markdown normalised away,
// in lower case: split on anything but a letter or a digit (Base64, B64),
// and each word with a digit in it again with its digits taken as
// separators too (Value1, Password2).
func tableHeaderWords(s string, cell [2]int) []string {
	n, _ := normalizeMarkdown(s[cell[0]:cell[1]])
	lower := strings.ToLower(n)
	isLetter := func(r rune) bool { return r >= 'a' && r <= 'z' }
	words := strings.FieldsFunc(lower, func(r rune) bool { return !isLetter(r) && !(r >= '0' && r <= '9') })
	for _, w := range words {
		if strings.IndexFunc(w, func(r rune) bool { return !isLetter(r) }) >= 0 {
			words = append(words, strings.FieldsFunc(w, func(r rune) bool { return !isLetter(r) })...)
		}
	}
	return words
}

// kubectlSecretListingHeader says whether a table's header is kubectl's
// listing of Secrets, NAME | TYPE | DATA | AGE, in any case and markdown.
func kubectlSecretListingHeader(s string, h [][2]int) bool {
	want := []string{"name", "type", "data", "age"}
	if len(h) != len(want) {
		return false
	}
	for i, cell := range h {
		if words := tableHeaderWords(s, cell); len(words) != 1 || words[0] != want[i] {
			return false
		}
	}
	return true
}

// kubectlSecretListingRows says whether every row reads as kubectl's
// listing of Secrets: a name, a Secret type (one token, no spaces), a whole
// number of keys, and an age (5d, 3h12m, <unknown>).
func kubectlSecretListingRows(s string, rows [][][2]int) bool {
	for _, r := range rows {
		if len(r) != 4 {
			return false
		}
		cell := func(i int) string { n, _ := normalizeMarkdown(s[r[i][0]:r[i][1]]); return strings.TrimSpace(n) }
		if !kubectlSecretTypePattern.MatchString(cell(1)) || !isAllDigits(cell(2)) || cell(2) == "" || !kubectlAgePattern.MatchString(cell(3)) {
			return false
		}
	}
	return true
}

var (
	kubectlSecretTypePattern = regexp.MustCompile(`^[A-Za-z][A-Za-z0-9._/-]*$`)
	kubectlAgePattern        = regexp.MustCompile(`^(?:(?:\d+[smhdy])+|<unknown>|<invalid>)$`)
)

// tableHeaderIsValue says whether a header names a column of values
// (tableValueHeaderWords).
func tableHeaderIsValue(s string, cell [2]int) bool {
	for _, w := range tableHeaderWords(s, cell) {
		if tableValueHeaderWords[w] {
			return true
		}
	}
	return false
}

// tableHeaderIsListing says whether the second column's header shows a
// listing or a description (tableListingHeaderWords).
func tableHeaderIsListing(s string, cell [2]int) bool {
	for _, w := range tableHeaderWords(s, cell) {
		if tableListingHeaderWords[w] {
			return true
		}
	}
	return false
}

// tableSecretKeyClass says whether a table cell (a header or a row's first
// cell) names a credential key, and the value policy under it: a key of
// the strong class (Password, DB password, Client Secret, API key), but a
// bare credential noun (Secret, Token), alone or after a word that names
// something else (nonCredentialQualifiers: Binary Authorization), only as
// the other class. Words joined by spaces read as one key.
func tableSecretKeyClass(cell string) (secretKeyClass, bool) {
	n, _ := normalizeMarkdown(cell)
	n = strings.TrimSpace(strings.TrimRight(strings.TrimSpace(n), ":"))
	if !tableKeyCellPattern.MatchString(n) {
		return 0, false
	}
	key := strings.ReplaceAll(n, " ", "_")
	if !inlineSecretKey(key) || secretKeyClassOf(key) != strongSecretKeyClass {
		return 0, false
	}
	words := strings.Fields(strings.ToLower(n))
	if bareCredentialNouns[words[len(words)-1]] {
		qualified := false
		for _, w := range words[:len(words)-1] {
			if !nonCredentialQualifiers[w] {
				qualified = true
			}
		}
		if !qualified {
			return otherSecretKey, true
		}
	}
	return strongSecretKeyClass, true
}

// tableCellSpans is the span to redact in one value cell, its markdown
// normalised away for the test and kept around the marker, or none.
func tableCellSpans(s string, cell [2]int, class secretKeyClass, named bool, sink secretSink) [][2]int {
	text := s[cell[0]:cell[1]]
	n, idx, code := normalizeMarkdownSpans(text)
	cellLo := len(n) - len(strings.TrimLeft(n, " \t"))
	cellHi := len(strings.TrimRight(n, " \t"))
	if cellHi <= cellLo || strings.Contains(n, Redacted) {
		return nil
	}
	// As under a key: an auth-scheme word stays, and a code-spanned value
	// is bounded by its backticks. Both the span and the whole cell are
	// candidates, and the first that reads as a value is redacted: the span
	// first when a blank or the cell's end follows it (a note after it),
	// the whole cell first when text runs on straight after it.
	valueLo := cellLo
	if sloc := inlineAuthSchemePrefixPattern.FindStringIndex(n[cellLo:cellHi]); sloc != nil {
		valueLo += sloc[1]
	}
	cands := [][2]int{{valueLo, cellHi}, {cellLo, cellHi}}
	if end, ok := codeSpanEnd(code, valueLo); ok {
		span := [2]int{valueLo, end}
		// Another code span after it in the cell: the value is not the
		// first span alone.
		// The whole cell is read past the scheme word first, and with it
		// only as a last resort, so a scheme word never joins the value.
		// A note after it is left only when no word of it may be a value
		// (tableNoteAfterSpan); else the rest of the cell goes with it.
		// A span that ends at or past the cell's trimmed end (its content
		// may end in a blank) has nothing after it: the slice is not taken.
		if len(code) == 1 && (end >= cellHi || (n[end] == ' ' || n[end] == '\t') && tableNoteAfterSpan(class, n[end:cellHi])) {
			cands = [][2]int{span, {valueLo, cellHi}, {cellLo, cellHi}}
		} else {
			cands = [][2]int{{valueLo, cellHi}, span, {cellLo, cellHi}}
		}
	}
	lo, hi := 0, 0
	for _, c := range cands {
		if c[1] > c[0] && classValueRedacted(class, n[c[0]:c[1]], false) {
			lo, hi = c[0], c[1]
			break
		}
	}
	if hi <= lo {
		return nil
	}
	value := n[lo:hi]
	// After an auth-scheme word, text plainly not a value, or a word that
	// names the scheme's own use (Basic authentication), is prose: not
	// tracked. Anything else there is.
	track := named && (lo < valueLo || valueLo == cellLo || !schemeProse(value))
	if idx != nil {
		lo, hi = idx[lo], idx[hi-1]+1
	}
	if track {
		// As written, and with its markdown taken out when that differs
		// (a code span inside the value): an answer may echo either.
		sink.emit(text[lo:hi])
		if value != text[lo:hi] {
			sink.emit(value)
		}
	}
	return [][2]int{{cell[0] + lo, cell[0] + hi}}
}

// schemeUseWords are the words that follow an auth-scheme word in prose
// about the scheme rather than in front of a credential ("Basic
// authentication", "Bearer token").
var schemeUseWords = map[string]bool{
	"auth": true, "authentication": true, "authorization": true, "authorisation": true,
	"credential": true, "credentials": true, "token": true, "tokens": true,
	"scheme": true, "header": true, "headers": true, "login": true,
}

// schemeProse says whether v, the text after an auth-scheme word, is
// plainly not a value (valueNotASecret) or one of schemeUseWords.
func schemeProse(v string) bool {
	v = trimValueEdges(v)
	return valueNotASecret(v) || schemeUseWords[strings.ToLower(v)]
}

// tableNoteAfterSpan says whether rest, the text of a table cell after
// the code span holding its value, is a note that may stay: no word of it
// token-shaped and, under a key of the strong class (where every other
// word reads as a value), every word plainly a note
// (tableNoteWordUnderStrongKey: "(rotated)", "/"; not a short number or a
// placeholder). Anything else may be a second value or the value itself
// (`appuser` synthtoken0001abcd).
func tableNoteAfterSpan(class secretKeyClass, rest string) bool {
	for _, w := range strings.Fields(rest) {
		w = trimValueEdges(strings.TrimLeft(trimValueEdges(w), "([{"))
		if valueTokenShaped(w) || class == strongSecretKeyClass && !tableNoteWordUnderStrongKey(w) {
			return false
		}
	}
	return true
}

// tableNoteWordUnderStrongKey says whether a word after a code span, under a
// strong key, is plainly a note: a state word ("rotated", "(none)") or one
// with no letter or digit ("/", "-"). A short number or a placeholder, which
// valueNotASecret lets pass elsewhere, may be the rest of the value here.
func tableNoteWordUnderStrongKey(w string) bool {
	lower := strings.ToLower(w)
	if credentialStateWords[lower] || credentialWholeValueWords[lower] || plainHyphenatedStatePhrase(w) {
		return true
	}
	return !strings.ContainsFunc(w, func(r rune) bool { return unicode.IsLetter(r) || unicode.IsDigit(r) })
}

// tableKeyNamed says whether a table's key cell names a credential
// outright (keyClearlyNamesSecret), its words read as one key.
func tableKeyNamed(s string, cell [2]int) bool {
	n, _ := normalizeMarkdown(s[cell[0]:cell[1]])
	return keyClearlyNamesSecret(strings.ReplaceAll(strings.TrimSpace(strings.TrimRight(strings.TrimSpace(n), ":")), " ", "_"))
}

// normalizeMarkdown is s with the markdown that wraps a key or a value in
// an answer taken out, for matching only: emphasis runs (* or _, not inside
// a word) and code-span backticks, each only where a run of the same mark
// and length pairs with it on the line, a short parenthetical between a
// word and its colon ("Password (decoded):"), and an arrow used as a
// separator, read as a colon. A lone mark stays, since it may be part of a
// value. idx maps each byte of the result to its byte in s; it is nil when
// nothing changed.
func normalizeMarkdown(s string) (string, []int) {
	n, idx, _ := normalizeMarkdownSpans(s)
	return n, idx
}

// normalizeMarkdownSpans is normalizeMarkdown, also saying where each code
// span's content stands in the result (code, in order), so a value read
// there is bounded by its backticks.
func normalizeMarkdownSpans(s string) (string, []int, [][2]int) {
	if !strings.ContainsAny(s, "*_`(\u2192\u21d2") && !strings.Contains(s, "->") && !strings.Contains(s, "=>") {
		return s, nil, nil
	}
	drop := make([]bool, len(s))
	colon := make([]bool, len(s))
	var code [][2]int // in s
	for lineStart := 0; lineStart <= len(s); {
		lineEnd := strings.IndexByte(s[lineStart:], '\n')
		if lineEnd < 0 {
			lineEnd = len(s)
		} else {
			lineEnd += lineStart
		}
		code = markPairedMarkdownRuns(s, lineStart, lineEnd, drop, code)
		lineStart = lineEnd + 1
	}
	for _, m := range markdownKeyParenPattern.FindAllStringSubmatchIndex(s, -1) {
		// The text after the colon, to the cell or line end, read but not
		// consumed: a later parenthetical label on the line is matched too.
		after := s[m[1]:]
		if end := strings.IndexAny(after, "|\r\n"); end >= 0 {
			after = after[:end]
		}
		if markdownParenKept(s[m[4]:m[5]], after) {
			continue
		}
		if m[2] > 0 && (isWordByte(s[m[2]-1]) || strings.IndexByte("*_`", s[m[2]-1]) >= 0) {
			for i := m[2]; i < m[3]; i++ {
				drop[i] = true
			}
		}
	}
	for _, m := range markdownArrowPattern.FindAllStringSubmatchIndex(s, -1) {
		colon[m[2]] = true
		for i := m[2] + 1; i < m[3]; i++ {
			drop[i] = true
		}
	}
	var sb strings.Builder
	idx := make([]int, 0, len(s))
	at := make([]int, len(s)+1) // each byte of s's place in the result
	changed := false
	for i := 0; i < len(s); i++ {
		at[i] = sb.Len()
		switch {
		case drop[i]:
			changed = true
			continue
		case colon[i]:
			changed = true
			sb.WriteByte(':')
		default:
			sb.WriteByte(s[i])
		}
		idx = append(idx, i)
	}
	if !changed {
		return s, nil, nil
	}
	at[len(s)] = sb.Len()
	for k := range code {
		code[k] = [2]int{at[code[k][0]], at[code[k][1]]}
	}
	return sb.String(), idx, code
}

// codeSpanEnd is where the code span whose content starts at p ends, when
// one does.
func codeSpanEnd(code [][2]int, p int) (int, bool) {
	k := sort.Search(len(code), func(k int) bool { return code[k][0] >= p })
	if k < len(code) && code[k][0] == p && code[k][1] > p {
		return code[k][1], true
	}
	return 0, false
}

var (
	// markdownKeyParenPattern is a short parenthetical before a colon
	// ("Password (decoded):", "**password** (prod):"), emphasis or a code
	// span allowed between. normalizeMarkdown keeps one only in the
	// non-secret shapes markdownParenKept names.
	markdownKeyParenPattern = regexp.MustCompile(`([ \t]*\(([^()\r\n:]{1,40})\))[*_\x60 \t]*:`)
	// markdownDecodedParenPattern is a parenthetical that says how the
	// value is written: never kept.
	markdownDecodedParenPattern = regexp.MustCompile(`(?i)\b(?:decoded|encoded|plain[ -]?text|base64|b64|raw|literal)\b`)
	// markdownTallyPattern is a parenthetical that counts ("5 major, 25
	// minor").
	markdownTallyPattern = regexp.MustCompile(`^[0-9]+ [A-Za-z]+(?:, ?[0-9]+ [A-Za-z]+)*$`)
	// markdownArrowPattern is an arrow used as a key's separator, spaced or
	// after a closing quote, code span or emphasis.
	markdownArrowPattern = regexp.MustCompile("[ \\t\"'`*](\u2192|\u21d2|->|=>)[ \\t]")
)

// statusWords are the status a label reports in a check list or a
// listing, not a value: a parenthetical holding one ("Binary Authorization
// (WARN):") notes the label, and one after the colon is the label's
// status.
var statusWords = map[string]bool{
	"pass": true, "passed": true, "fail": true, "failed": true, "warn": true, "warning": true, "ok": true,
	"error": true, "info": true, "critical": true, "high": true, "medium": true, "low": true, "none": true,
	"unknown": true, "enabled": true, "disabled": true, "active": true, "inactive": true, "ready": true,
	"running": true, "pending": true, "true": true, "false": true, "yes": true, "no": true, "on": true,
	"off": true, "n/a": true, "skip": true, "skipped": true,
}

// markdownParenKept says whether a parenthetical before a colon stays when
// normalizeMarkdown reads the text: its content (marks taken off) is a
// status word or a tally, or the whole rest of the line or table cell
// after the colon, trimmed and in lower case, is exactly a status word. A
// parenthetical saying how the value is written
// (decoded, base64, plaintext) is never kept. Any other is dropped, so the
// label reads as the key.
func markdownParenKept(content, after string) bool {
	if markdownDecodedParenPattern.MatchString(content) {
		return false
	}
	c := strings.ToLower(strings.TrimSpace(strings.Trim(strings.TrimSpace(content), "*_`")))
	c = strings.ReplaceAll(strings.ReplaceAll(c, "`", ""), "*", "")
	a := strings.ToLower(strings.Trim(strings.TrimSpace(after), "*_` \t."))
	return statusWords[c] || markdownTallyPattern.MatchString(c) || statusWords[a]
}

// markPairedMarkdownRuns marks in drop the code-span and emphasis runs of
// s[lo:hi] (one line) that pair, and appends each code span's content to
// code. A run of backticks opens a code span the next run of the same
// length closes; what is inside one is literal. Outside them, a run of * or
// _ not inside a word is dropped when a later run of the same mark and
// length closes it.
func markPairedMarkdownRuns(s string, lo, hi int, drop []bool, code [][2]int) [][2]int {
	inCode := func(int) bool { return false }
	first := len(code)
	for i := lo; i < hi; {
		if s[i] != '`' {
			i++
			continue
		}
		j := i
		for j < hi && s[j] == '`' {
			j++
		}
		n := j - i
		closeAt := -1
		for k := j; k < hi; {
			if s[k] != '`' {
				k++
				continue
			}
			m := k
			for m < hi && s[m] == '`' {
				m++
			}
			if m-k == n {
				closeAt = k
				break
			}
			k = m
		}
		if closeAt < 0 {
			i = j // a lone run stays: it may be part of a value
			continue
		}
		for x := i; x < j; x++ {
			drop[x] = true
		}
		for x := closeAt; x < closeAt+n; x++ {
			drop[x] = true
		}
		code = append(code, [2]int{j, closeAt})
		i = closeAt + n
	}
	if spans := code[first:]; len(spans) > 0 {
		inCode = func(i int) bool {
			for _, sp := range spans {
				if i >= sp[0]-1 && i <= sp[1] {
					return true
				}
			}
			return false
		}
	}
	type run struct {
		at, n int
		c     byte
	}
	var open []run
	for i := lo; i < hi; {
		c := s[i]
		if c != '*' && c != '_' || inCode(i) {
			i++
			continue
		}
		j := i
		for j < hi && s[j] == c {
			j++
		}
		r := run{i, j - i, c}
		i = j
		if c != '`' && r.at > lo && j < hi && isWordByte(s[r.at-1]) && isWordByte(s[j]) {
			continue // inside a word: DB_PASSWORD, a*b
		}
		k := len(open) - 1
		for k >= 0 && (open[k].c != r.c || open[k].n != r.n) {
			k--
		}
		if k < 0 {
			open = append(open, r)
			continue
		}
		for _, p := range []run{open[k], r} {
			for x := p.at; x < p.at+p.n; x++ {
				drop[x] = true
			}
		}
		open = open[:k]
	}
	return code
}

func isWordByte(c byte) bool {
	return c >= '0' && c <= '9' || c >= 'a' && c <= 'z' || c >= 'A' && c <= 'Z'
}

// scrubNormalized runs find over s with its markdown normalised away
// (normalizeMarkdown) and redacts each span find reports in s itself, so
// the markdown around a redacted value stays. Spans that overlap are joined.
func scrubNormalized(s string, sink secretSink, find func(n string, code [][2]int, rec func(lo, hi int, named bool))) string {
	n, idx, code := normalizeMarkdownSpans(s)
	var spans [][2]int
	find(n, code, func(lo, hi int, named bool) {
		if hi <= lo {
			return
		}
		if idx != nil {
			lo, hi = idx[lo], idx[hi-1]+1
		}
		spans = append(spans, [2]int{lo, hi})
		if named {
			sink.emit(s[lo:hi])
		}
	})
	return redactSpans(s, mergeSpans(spans))
}

// redactSpans replaces each span of s with the marker, a span that
// overlaps an earlier one skipped.
func redactSpans(s string, spans [][2]int) string {
	if len(spans) == 0 {
		return s
	}
	sort.Slice(spans, func(i, j int) bool { return spans[i][0] < spans[j][0] })
	var sb strings.Builder
	last := 0
	for _, sp := range spans {
		if sp[0] < last || s[sp[0]:sp[1]] == Redacted {
			continue
		}
		sb.WriteString(s[last:sp[0]])
		sb.WriteString(Redacted)
		last = sp[1]
	}
	sb.WriteString(s[last:])
	return sb.String()
}

// isLowerWord says whether k is one lower-case word, no separator.
func isLowerWord(k string) bool {
	for i := 0; i < len(k); i++ {
		if k[i] < 'a' || k[i] > 'z' {
			return false
		}
	}
	return k != ""
}

// isLineLeadingKVKey says whether the key at matchStart opens its line: only
// blanks, or blanks and then one "-" straight before the key, stand between
// the line start and the key. It walks back from the key and stops at the
// first byte that is neither.
func isLineLeadingKVKey(s string, matchStart int) bool {
	i := matchStart
	if i > 0 && s[i-1] == '-' {
		i--
	}
	for i > 0 && (s[i-1] == ' ' || s[i-1] == '\t') {
		i--
	}
	return i == 0 || s[i-1] == '\n'
}

// inlineKVLaterKeyPattern is inlineKVSecretPattern without marks before the
// separator. A later key that ends a value is looked for with it, so a
// passphrase holding "secret*:" stays one value.
var inlineKVLaterKeyPattern = regexp.MustCompile(`((?:\\?["'])?)([A-Za-z0-9_.-]+)((?:\\?["'])?)([ \t]*([=:])[ \t]*)`)

// inlineKVLaterKeyAtStartPattern is inlineKVLaterKeyPattern at the start of
// the text alone: it says whether the text starts with a key and its
// separator, and reads no further than that key and its separator.
var inlineKVLaterKeyAtStartPattern = regexp.MustCompile(`^(?:` + inlineKVLaterKeyPattern.String() + `)`)

func hasLaterInlineKVAssignment(lineRest string) bool {
	ws := strings.IndexAny(lineRest, " \t")
	if ws < 0 {
		return false
	}
	afterFirstToken := strings.TrimLeft(lineRest[ws:], " \t")
	if loc := inlineKVLaterKeyPattern.FindStringSubmatchIndex(afterFirstToken); loc != nil {
		return inlineSecretKey(afterFirstToken[loc[4]:loc[5]])
	}
	return false
}

// laterPairPattern is a pair straight after a value's first token: an
// unquoted key starting with a letter, a colon, and the key's own value.
var laterPairPattern = regexp.MustCompile(`^[A-Za-z][A-Za-z0-9_.-]*[ \t]*:(.*)$`)

// firstTokenBeforeLaterPair is the length of a line-leading key's value
// when a pair of any kind follows the value's first token on the line
// ("password: x, host: y"): that token, a pair separator after it included,
// so the value is redacted and tracked whole up to the next key. Only when
// the token, its separator aside, holds none of the bytes the value scanner
// stops at, and the later key's value is one token or one ending in a pair
// separator: a passphrase of several words with a colon in it reads as
// one value.
func firstTokenBeforeLaterPair(lineRest string) (int, bool) {
	ws := strings.IndexAny(lineRest, " \t")
	if ws <= 0 {
		return 0, false
	}
	tok := lineRest[:ws]
	if v := strings.TrimSuffix(strings.TrimSuffix(tok, ","), ";"); v == "" || strings.ContainsAny(v, `"',;)}]>`) {
		return 0, false
	}
	m := laterPairPattern.FindStringSubmatch(strings.TrimLeft(lineRest[ws:], " \t"))
	if m == nil {
		return 0, false
	}
	f := strings.Fields(m[1])
	if len(f) == 0 || len(f) > 1 && !strings.HasSuffix(f[0], ",") && !strings.HasSuffix(f[0], ";") {
		return 0, false
	}
	return ws, true
}

func isFollowingKVAssignment(rest string) bool {
	if base64PaddingTokenPattern.MatchString(rest) {
		return false
	}
	m := leadingEqAssignmentPattern.FindStringSubmatch(rest)
	if len(m) < 2 {
		return false
	}
	candKey := m[1]
	return inlineSecretKey(candKey) || allCapsEnvKeyPattern.MatchString(candKey)
}

func findUnescapedQuote(s string, q byte) int {
	for i := 0; i < len(s); i++ {
		if s[i] == '\\' {
			i++
			continue
		}
		if s[i] == q {
			return i
		}
	}
	return -1
}

func findUnescapedEscapedQuote(s string, q byte) int {
	for i := 1; i < len(s); i++ {
		if s[i] != q || s[i-1] != '\\' {
			continue
		}
		bs := 0
		for j := i - 1; j >= 0 && s[j] == '\\'; j-- {
			bs++
		}
		if bs%4 == 1 {
			return i - 1
		}
	}
	return -1
}

var (
	// jwtAtPattern is the JWT alternative of inlineTokenValuePattern,
	// anchored, its three parts as groups.
	jwtAtPattern = regexp.MustCompile(`^(eyJ[A-Za-z0-9_-]{10,})\.([A-Za-z0-9_-]{10,})\.([A-Za-z0-9_-]{5,})`)
	// jwtFirstPartPattern is a JWT's first part from its start.
	jwtFirstPartPattern = regexp.MustCompile(`^eyJ[A-Za-z0-9_-]*`)
)

const (
	// jwtPrefix is how a JWT's first part starts.
	jwtPrefix = "eyJ"
	// jwtPartMinWhole is the shortest joined JWT part redacted wherever it
	// stands in the output: a last part may be as short as 5 bytes, which an
	// ordinary word can hold. A shorter part is still taken into a marker it
	// stands against (redactPartPiecesAtMarkers).
	jwtPartMinWhole = 8
	// credentialMinWhole is the shortest glued Authorization credential
	// redacted wherever it stands; a shorter one only where it is a whole
	// run of credential bytes (redactShortCredentials).
	credentialMinWhole = 4
	// glueAuthorizationRounds bounds how many times the glued Authorization
	// step reads the rules and the credentials again.
	glueAuthorizationRounds = 3
	// markerWithBracket is this package's marker with a "]" straight after
	// it, which ScrubMarkerBracketRuns reads for.
	markerWithBracket = Redacted + "]"
	// lastStepPieceCreds and lastStepPieceWindow bound the credentials, and
	// the bytes from a marker, that redactPartPiecesAtMarkers reads for a
	// credential's piece.
	lastStepPieceCreds  = 64
	lastStepPieceWindow = 4096
)

// jwtJoinedParts returns the three parts of every JWT joined onto a match
// of token-prefix. Read match by match as token-prefix reads s, a JWT
// match's last part, or another token's body, takes in a later JWT's start
// and first part up to the next ".", so token-prefix's mask ends there and
// leaves that JWT's later parts. For each match, every JWT that starts
// inside it (in a JWT match, inside its last part), or inside a joined
// JWT's middle or last part, and runs on past the end so far is joined; the
// end moves out each time. A start that does
// not reach past the end skips the rest of its first part: every later
// start there reaches the same "." with a shorter first part. Each start is
// read once, in time linear in what is read.
func jwtJoinedParts(s string) []string {
	if !strings.Contains(s, jwtPrefix) {
		return nil
	}
	var parts []string
	// chainEnd is where the last chain's mask ended, and read is how far its
	// starts were read: a match inside that chain carries it on from there,
	// so each start is read once.
	chainEnd, read := 0, 0
	for pos := 0; pos < len(s); {
		m := inlineTokenValuePattern.FindStringIndex(s[pos:])
		if m == nil {
			break
		}
		lo, hi := pos+m[0], pos+m[1]
		if strings.Contains(s[lo+1:hi], jwtPrefix) || strings.HasPrefix(s[lo:hi], jwtPrefix) {
			end := hi
			// A JWT match's own first and middle parts are its own; any other
			// token's alphabet can take in a JWT's start anywhere after its
			// first byte.
			at := lo + 1
			if strings.HasPrefix(s[lo:hi], jwtPrefix) {
				at = lo + strings.LastIndexByte(s[lo:hi], '.') + 1
			}
			if lo < chainEnd {
				end, at = max(end, chainEnd), max(at, read)
			}
			for at < end {
				i := strings.Index(s[at:end], jwtPrefix)
				if i < 0 {
					break
				}
				at += i
				if g := jwtAtPattern.FindStringSubmatchIndex(s[at:]); g != nil && at+g[1] > end {
					parts = append(parts, s[at+g[2]:at+g[3]], s[at+g[4]:at+g[5]], s[at+g[6]:at+g[7]])
					end = at + g[1]
				}
				at += jwtFirstPartPattern.FindStringIndex(s[at:])[1]
			}
			chainEnd, read = end, max(at, end)
		}
		pos = hi
	}
	return parts
}

// redactJWTJoinedParts replaces each of parts (jwtJoinedParts) left in s
// with the marker, longest first at each position. A part the rules split
// (a token inside it, or one starting in it, redacted) leaves pieces by a
// marker: a run of JWT bytes that ends at a marker and starts a part, or
// starts at one and ends a part, is taken into that marker too. It runs on
// a scrub's output, after every rule, so it only adds markers: whatever a
// rule read and redacted stays as it was.
func redactJWTJoinedParts(s string, parts []string) string {
	return redactLastStep(s, lastStepTexts{parts: parts})
}

// lastStepTexts are what a scrub's last step redacts where its rules leave
// them (scrubLastStepOf, scrubGluedAuthorizationLast): the parts of JWTs joined onto a token
// (jwtJoinedParts) and the credentials after Authorization keys glued onto a
// value (gluedAuthorizationCredentials).
type lastStepTexts struct {
	parts, creds []string
	// gluedAuth says an Authorization key glued onto a value was found,
	// with a credential taken or not.
	gluedAuth bool
}

// redactLastStep is redactJWTJoinedParts for parts and credentials both. A
// credential is redacted wherever it stands from credentialMinWhole bytes,
// and as a whole run below that; a part only from jwtPartMinWhole bytes.
func redactLastStep(s string, t lastStepTexts) string {
	if len(t.parts) == 0 && len(t.creds) == 0 {
		return s
	}
	var whole []string
	for _, p := range t.parts {
		if len(p) >= jwtPartMinWhole {
			whole = append(whole, p)
		}
	}
	var short []string
	for _, c := range t.creds {
		if len(c) >= credentialMinWhole {
			whole = append(whole, c)
		} else {
			short = append(short, c)
		}
	}
	trie := newValueTrie(whole)
	var sb strings.Builder
	// Text between markers is read on its own, so a part that is also a
	// piece of the marker's own word never cuts a marker apart.
	for rest := s; rest != ""; {
		seg, tail, found := strings.Cut(rest, Redacted)
		last := 0
		trie.eachMatch(seg, func(start, end int) {
			sb.WriteString(seg[last:start])
			sb.WriteString(Redacted)
			last = end
		})
		sb.WriteString(seg[last:])
		if found {
			sb.WriteString(Redacted)
		}
		rest = tail
	}
	return redactPartPiecesAtMarkers(redactShortCredentials(sb.String(), short), t.parts, t.creds)
}

// redactPartPiecesAtMarkers takes into each marker in s the text before it
// that starts one of parts or creds, and the text after it that ends one,
// the longest of each. A part's piece is a run of JWT part bytes
// (jwtPartByte) that starts a part before the marker, or ends one after it.
// A credential's piece is the longest prefix of a credential that ends at
// the marker, and the longest suffix of one that starts after it, read over
// the credential's own length (credentialPieceFinder).
func redactPartPiecesAtMarkers(s string, parts, creds []string) string {
	if !strings.Contains(s, Redacted) {
		return s
	}
	heads := newValueTrie(parts)
	rev := make([]string, len(parts))
	for i, p := range parts {
		rev[i] = reverseString(p)
	}
	tails := newValueTrie(rev)
	// Each distinct credential, up to lastStepPieceCreds of them, is read
	// over its own length up to lastStepPieceWindow bytes from a marker, so a
	// marker costs a bounded read; every credential is still redacted whole
	// wherever it stands (redactLastStep). With more, the read fails closed.
	var finders []credentialPieceFinder
	seen := make(map[string]bool, len(creds))
	overflow := false
	for _, c := range creds {
		// A short credential is redacted as a whole run only
		// (redactShortCredentials): its one-byte pieces would take a
		// separator beside any marker.
		if seen[c] || len(c) < credentialMinWhole {
			continue
		}
		seen[c] = true
		if len(finders) == lastStepPieceCreds || len(c) > lastStepPieceWindow {
			// More credentials than are read one by one, or one longer than
			// the read: each marker takes in the whole run of credential
			// bytes by it instead, failing closed.
			overflow, finders = true, nil
			break
		}
		finders = append(finders, newCredentialPieceFinder(c))
	}
	var sb strings.Builder
	last := 0
	for i := 0; i < len(s); {
		j := strings.Index(s[i:], Redacted)
		if j < 0 {
			break
		}
		at := i + j
		from := at
		f := at
		for f > last && jwtPartByte(s[f-1]) {
			f--
		}
		if f < at && heads.hasPrefix(s[f:at]) {
			from = f
		}
		if at > last && credentialByte(s[at-1]) {
			// A credential holds no stop byte, so its piece lies within the
			// run of credential bytes by the marker.
			g := at
			for g > last && g > at-lastStepPieceWindow && credentialByte(s[g-1]) {
				g--
			}
			if overflow {
				from = min(from, g)
			}
			for _, cf := range finders {
				if k := cf.headEndingAt(s, max(g, at-len(cf.cred)), at); k > 0 {
					from = min(from, at-k)
				}
			}
		}
		sb.WriteString(s[last:from])
		after := at + len(Redacted)
		sb.WriteString(Redacted)
		last = after
		to := after
		for to < len(s) && jwtPartByte(s[to]) {
			to++
		}
		if to > after && tails.hasPrefix(reverseString(s[after:to])) {
			last = to
		}
		if after < len(s) && credentialByte(s[after]) {
			g := after
			for g < len(s) && g < after+lastStepPieceWindow && credentialByte(s[g]) {
				g++
			}
			if overflow {
				last = max(last, g)
			}
			for _, cf := range finders {
				if k := cf.tailStartingAt(s, after, min(g, after+len(cf.cred))); k > 0 {
					last = max(last, after+k)
				}
			}
		}
		i = last
	}
	if last == 0 {
		return s
	}
	sb.WriteString(s[last:])
	return sb.String()
}

// redactShortCredentials replaces each of creds, all shorter than
// credentialMinWhole, where it stands as a whole run of credential bytes
// (credentialByte) in s: matched anywhere, a byte or two would cut ordinary
// words apart.
func redactShortCredentials(s string, creds []string) string {
	if len(creds) == 0 {
		return s
	}
	set := make(map[string]bool, len(creds))
	for _, c := range creds {
		set[c] = true
	}
	var sb strings.Builder
	last := 0
	for i := 0; i < len(s); {
		if !credentialByte(s[i]) {
			i++
			continue
		}
		j := i
		for j < len(s) && credentialByte(s[j]) {
			j++
		}
		if set[s[i:j]] {
			sb.WriteString(s[last:i])
			sb.WriteString(Redacted)
			last = j
		}
		i = j
	}
	if last == 0 {
		return s
	}
	sb.WriteString(s[last:])
	return sb.String()
}

// credentialPieceFinder finds the pieces of one credential by a marker: the
// longest prefix of it that a text ends with, and the longest suffix of it
// that a text starts with, each in one pass over the text (Knuth-Morris-
// Pratt, over the credential and over it reversed).
type credentialPieceFinder struct {
	cred, rev         string
	credFail, revFail []int
}

func newCredentialPieceFinder(c string) credentialPieceFinder {
	r := reverseString(c)
	return credentialPieceFinder{cred: c, rev: r, credFail: kmpFailure(c), revFail: kmpFailure(r)}
}

// headEndingAt is the length of the longest prefix of the credential that
// s[lo:hi] ends with.
func (f credentialPieceFinder) headEndingAt(s string, lo, hi int) int {
	q := 0
	for i := lo; i < hi; i++ {
		q = kmpStep(f.cred, f.credFail, q, s[i])
	}
	return q
}

// tailStartingAt is the length of the longest suffix of the credential that
// s[lo:hi] starts with: read backwards from hi, the longest prefix of the
// reversed credential the reversed text ends with.
func (f credentialPieceFinder) tailStartingAt(s string, lo, hi int) int {
	q := 0
	for i := hi - 1; i >= lo; i-- {
		q = kmpStep(f.rev, f.revFail, q, s[i])
	}
	return q
}

// kmpFailure is p's Knuth-Morris-Pratt failure function: for each prefix,
// the length of its longest proper prefix that is also its suffix.
func kmpFailure(p string) []int {
	fail := make([]int, len(p))
	for i, k := 1, 0; i < len(p); i++ {
		for k > 0 && p[i] != p[k] {
			k = fail[k-1]
		}
		if p[i] == p[k] {
			k++
		}
		fail[i] = k
	}
	return fail
}

// kmpStep moves the matched prefix length q of p over the next byte c.
func kmpStep(p string, fail []int, q int, c byte) int {
	for q > 0 && (q == len(p) || p[q] != c) {
		q = fail[q-1]
	}
	if q < len(p) && p[q] == c {
		q++
	}
	return q
}

// credentialByte says whether c can stand in a credential the last step
// redacts (gluedAuthorizationPattern's credential): any byte but those it
// stops at (pieceStopBytes).
func credentialByte(c byte) bool {
	return strings.IndexByte(pieceStopBytes, c) < 0
}

// pieceStopBytes are the bytes gluedAuthorizationPattern's credential
// stops at: RE2's \s and the punctuation in its class.
const pieceStopBytes = "\t\n\f\r \"'`,;)]}>|["

// jwtPartByte says whether c can stand in a JWT part.
func jwtPartByte(c byte) bool {
	return c|0x20 >= 'a' && c|0x20 <= 'z' || c >= '0' && c <= '9' || c == '_' || c == '-'
}

// reverseString returns s with its bytes in reverse order.
func reverseString(s string) string {
	b := []byte(s)
	slices.Reverse(b)
	return string(b)
}

// gluedAuthorizationPattern is an Authorization key glued straight onto the
// text before it (any byte but a blank or a quote in front of the key, a
// backtick included), its separator, a quote if any, its separator, an auth scheme word if any, and the credential. The
// key-value rule reads the key as part of that value, and the auth-scheme
// rule leaves a credential after an Authorization key to it, so neither
// redacts the credential (#9536).
var gluedAuthorizationPattern = regexp.MustCompile(`(?i)[^\s"'](authorization)(?:\*\*|__|[*_\x60])?\\?["']?[ \t]*[:=][ \t]*\\?["'\x60]?[ \t]*(?:(?:bearer|basic|token|apikey|api-key|digest|negotiate|ntlm|oauth|hawk|aws4-hmac-sha256|mutual)[ \t]+\\?["'\x60]?)?([^\s"'\x60,;)\]}>|\[]+)`)

// inlineAuthSchemeWordPattern is an HTTP auth scheme word standing alone.
var inlineAuthSchemeWordPattern = regexp.MustCompile(`(?i)^(?:bearer|basic|token|apikey|api-key|digest|negotiate|ntlm|oauth|hawk|aws4-hmac-sha256|mutual)$`)

// credentialForms are the forms a credential taken from the text may stand
// in elsewhere: as taken, without the backslashes of an escaped closing
// quote, with JSON's escaped slashes written out, and both.
func credentialForms(c string) []string {
	forms := []string{c}
	trimmed := strings.TrimRight(c, "\\")
	for _, f := range []string{trimmed, strings.ReplaceAll(c, `\/`, "/"), strings.ReplaceAll(trimmed, `\/`, "/")} {
		if f != c && credentialLike(f) && !slices.Contains(forms, f) {
			forms = append(forms, f)
		}
	}
	return forms
}

// credentialLike says whether c, the text after a glued Authorization key,
// can be a credential: it holds a letter or a digit, is no scheme word
// alone, and, under credentialMinWhole bytes, is not a lower-case word
// (a list bullet, "the"), which redacting as a whole run would blank across
// the answer.
func credentialLike(c string) bool {
	alnum, lower := false, true
	for i := 0; i < len(c); i++ {
		b := c[i]
		if b|0x20 >= 'a' && b|0x20 <= 'z' || b >= '0' && b <= '9' {
			alnum = true
		}
		if !(b >= 'a' && b <= 'z') {
			lower = false
		}
	}
	return alnum && !inlineAuthSchemeWordPattern.MatchString(c) && !(len(c) < credentialMinWhole && lower)
}

// gluedAuthorizationCredentials returns the credential after each
// Authorization key glued onto a value in s (gluedAuthorizationPattern)
// whose key the key-value rule reads as part of that value.
func gluedAuthorizationCredentials(s string) ([]string, bool) {
	ms := gluedAuthorizationPattern.FindAllStringSubmatchIndex(s, -1)
	if ms == nil {
		return nil, false
	}
	// Only where the key-value rule takes the key into a value it redacts:
	// elsewhere the key stands as one (a camel-case name, a header's) and the
	// rules read its pair.
	covered := kvValueCoverage(s)
	var creds []string
	glued := false
	for _, m := range ms {
		if !covered[m[2]] {
			continue
		}
		glued = true
		// A scheme word alone is no credential: redacting it everywhere
		// would blank every header that names the scheme.
		if c := s[m[4]:m[5]]; credentialLike(c) {
			creds = append(creds, credentialForms(c)...)
		}
	}
	return creds, glued
}

// kvValueCoverage is which bytes of s the key-value rule's values cover, as
// scrubInlineKVSecrets reads them: on the markdown-normalised text, in both
// its reads.
func kvValueCoverage(s string) []bool {
	out := make([]bool, len(s))
	n, idx, code := normalizeMarkdownSpans(s)
	mark := func(lo, hi int, _ bool) {
		if hi <= lo {
			return
		}
		if idx != nil {
			lo, hi = idx[lo], idx[hi-1]+1
		}
		for i := lo; i < hi; i++ {
			out[i] = true
		}
	}
	kvSecretSpans(n, code, nil, mark)
	if written, ok := escapesWrittenOut(n); ok {
		kvSecretSpans(written, code, func(at int) bool { return at > 0 && written[at-1] != n[at-1] }, mark)
	}
	return out
}

// lastStepParts reads s for the texts a scrub's last step redacts
// (lastStepTexts).
func lastStepParts(s string) lastStepTexts {
	creds, glued := gluedAuthorizationCredentials(s)
	return lastStepTexts{parts: jwtJoinedParts(s), creds: creds, gluedAuth: glued}
}
