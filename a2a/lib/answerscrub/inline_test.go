package answerscrub

import (
	"fmt"
	"slices"
	"strings"
	"syscall"
	"testing"
	"time"
)

// The shape classes ScrubInline must catch, and the ordinary ops text
// it must leave alone. Every value is synthetic. A positive names the values
// that must not survive and the text that must; a negative must come back
// unchanged.
func TestScrubInlineSecretsShapeClasses(t *testing.T) {
	positives := []struct {
		name      string
		in        string
		forbidden []string
		wantSub   []string
	}{
		// (a) a password passed as a CLI flag, in the spellings a CLI accepts.
		{
			name:      "cli flag: short form, attached single-quoted value",
			in:        `mysql -u root -p'synthetic-pass-0001' appdb`,
			forbidden: []string{"synthetic-pass-0001"},
			wantSub:   []string{"mysql -u root -p", "appdb"},
		},
		{
			name:      "cli flag: short form, attached double-quoted value",
			in:        `mysqldump -u root -p"synthetic pass 0001" appdb`,
			forbidden: []string{"synthetic pass 0001"},
			wantSub:   []string{"mysqldump -u root -p", "appdb"},
		},
		{
			name:      "cli flag: single-dash long form, spaced value",
			in:        `app -password synthetic-pass-0001 -v`,
			forbidden: []string{"synthetic-pass-0001"},
			wantSub:   []string{"app -password [redacted] -v"},
		},
		{
			name:      "cli flag: single-dash long form, capitalised name",
			in:        `Connect-Db -Server db.internal -Password synthetic-pass-0001`,
			forbidden: []string{"synthetic-pass-0001"},
			wantSub:   []string{"-Server db.internal -Password [redacted]"},
		},
		{
			name:      "cli flag: single-dash abbreviated name, token-shaped value",
			in:        `app -pwd Synth3tic-Pass-0001`,
			forbidden: []string{"Synth3tic-Pass-0001"},
			wantSub:   []string{"app -pwd [redacted]"},
		},
		{
			name:      "cli flag: user:password attached to the short user flag",
			in:        `curl -uadmin:synthetic-pass-0001 https://api.example.test/v1`,
			forbidden: []string{"synthetic-pass-0001"},
			wantSub:   []string{"curl -uadmin:[redacted] https://api.example.test/v1"},
		},
		{
			name:      "cli flag: argument list, flag and value as separate JSON strings",
			in:        `"args": ["--db-password", "synthetic-pass-0001", "--port", "5432"]`,
			forbidden: []string{"synthetic-pass-0001"},
			wantSub:   []string{`["--db-password", "[redacted]", "--port", "5432"]`},
		},
		{
			name:      "cli flag: argument list, flag and value as separate YAML items",
			in:        "args:\n  - --db-password\n  - synthetic-pass-0001\n  - --port\n  - \"5432\"",
			forbidden: []string{"synthetic-pass-0001"},
			wantSub:   []string{"  - --db-password\n  - [redacted]\n  - --port\n  - \"5432\""},
		},
		{
			name:      "cli flag: directory tool password short flag",
			in:        `ldapsearch -x -D cn=admin,dc=example,dc=test -w synthetic-pass-0001 -b dc=example,dc=test`,
			forbidden: []string{"synthetic-pass-0001"},
			wantSub:   []string{"-w [redacted] -b dc=example,dc=test"},
		},
		{
			name:      "cli flag: pass-phrase source argument and long forms stay caught",
			in:        `openssl pkcs12 -in a.p12 -passin pass:synthetic-pass-0001 && app --api-key=synthetic-key-0001 --secret 'synthetic secret 0001'`,
			forbidden: []string{"synthetic-pass-0001", "synthetic-key-0001", "synthetic secret 0001"},
			wantSub:   []string{"--api-key=[redacted]", "--secret [redacted]"},
		},
		// (b) an HTTP auth header whose credential follows the scheme word.
		{
			name:      "auth header: header setter call, non-bearer scheme",
			in:        `req.Header.Set("Authorization", "Token synthetic-token-0001")`,
			forbidden: []string{"synthetic-token-0001"},
			wantSub:   []string{`req.Header.Set("Authorization", "Token [redacted]")`},
		},
		{
			name:      "auth header: name/value header list",
			in:        "httpHeaders:\n- name: Authorization\n  value: ApiKey Synth3ticT0kenValue0001",
			forbidden: []string{"Synth3ticT0kenValue0001"},
			wantSub:   []string{"value: ApiKey [redacted]"},
		},
		{
			name:      "auth header: header line, curl argument, JSON map and table row stay caught",
			in:        "Authorization: Bearer synthetic-token-0001\ncurl -H \"Authorization: Basic c3ludGhldGljOnBhc3MtMDAwMQ==\" x\n{\"Authorization\": \"Token synthetic-token-0002\"}\n| Authorization | Bearer Synth3ticT0kenValue0003 |",
			forbidden: []string{"synthetic-token-0001", "c3ludGhldGljOnBhc3MtMDAwMQ==", "synthetic-token-0002", "Synth3ticT0kenValue0003"},
			wantSub:   []string{"Authorization: Bearer [redacted]", `"Authorization: Basic [redacted]"`, `"Authorization": "Token [redacted]"`, "| Authorization | Bearer [redacted] |"},
		},
		// (c) a host:port:database:user:password entry.
		{
			name:      "pgpass entry: bare line",
			in:        "db.internal:5432:appdb:appuser:synthetic-pass-0001",
			forbidden: []string{"synthetic-pass-0001"},
			wantSub:   []string{"db.internal:5432:appdb:appuser:[redacted]"},
		},
		{
			name:      "pgpass entry: quoted, wildcard database",
			in:        `echo 'db.internal:5432:*:postgres:synthetic-pass-0001' >> ~/.pgpass`,
			forbidden: []string{"synthetic-pass-0001"},
			wantSub:   []string{`'db.internal:5432:*:postgres:[redacted]' >> ~/.pgpass`},
		},
		{
			name:      "pgpass entry: escaped colon in the password, wildcard host",
			in:        `*:*:*:postgres:synthetic\:pass\:0001`,
			forbidden: []string{"synthetic", "0001"},
			wantSub:   []string{`*:*:*:postgres:[redacted]`},
		},
		// URL userinfo, by shape: everything between scheme://user: and the
		// @ a host follows.
		{
			name:      "url userinfo: password holding sub-delimiters",
			in:        `postgres://app:synth'pass(0001)*@db.internal:5432/app`,
			forbidden: []string{"synth", "pass(0001)"},
			wantSub:   []string{"postgres://app:[redacted]@db.internal:5432/app"},
		},
		{
			name:      "url userinfo: password holding a raw @",
			in:        `redis://:synthetic@pass-0001@cache.internal:6379/0`,
			forbidden: []string{"synthetic", "pass-0001"},
			wantSub:   []string{"redis://:[redacted]@cache.internal:6379/0"},
		},
		{
			name:      "url userinfo: other sub-delimiters stay caught",
			in:        `amqp://user:synthetic!pass$0001&x;y=z,w+@mq.internal/vhost`,
			forbidden: []string{"synthetic!pass"},
			wantSub:   []string{"amqp://user:[redacted]@mq.internal/vhost"},
		},
		// The keyword-led rules still catch a token-shaped value.
		{
			name:      "keyword rules: a token-shaped value after a scheme word, in prose, under an ambiguous key",
			in:        "Basic c3ludGhldGljOnBhc3MtMDAwMQ== was sent. The token is Synth3ticT0kenValue0001. pass=Synth3tic-Pass-0001 auth: Synth3ticT0kenValue0002",
			forbidden: []string{"c3ludGhldGljOnBhc3MtMDAwMQ==", "Synth3ticT0kenValue0001", "Synth3tic-Pass-0001", "Synth3ticT0kenValue0002"},
			wantSub:   []string{"Basic [redacted] was sent.", "The token is [redacted].", "pass=[redacted]", "auth: [redacted]"},
		},
		// After an explicit credential word the rules fail closed: a plain
		// word is a value unless it is a state word.
		{
			name:      "fail closed: a plain-word password after a credential noun and verb",
			in:        "The password is quietpasture. The secret was meadowlark, and the token is expired.",
			forbidden: []string{"quietpasture", "meadowlark"},
			wantSub:   []string{"The password is [redacted].", "The secret was [redacted],", "the token is expired."},
		},
		// A colon straight after the verb or a qualifier, and a two-word
		// subject: the reviewers' inputs on #5311 (Fuxiao-Gao 11-11,
		// bradhoekstra 11-12), each published unredacted before.
		{
			name:      "prose: a colon after the verb",
			in:        "The password is: hunter2Xq9z71. The token is: abcdEFGH1234ijkl5678. Password is: Tr0ub4dor3xyz",
			forbidden: []string{"hunter2Xq9z71", "abcdEFGH1234ijkl5678", "Tr0ub4dor3xyz"},
			wantSub:   []string{"The password is: [redacted].", "The token is: [redacted].", "Password is: [redacted]"},
		},
		{
			name:      "prose: a colon after a qualifier, a colon before a new line, a decoded password",
			in:        "Password is now: hunter2Xq9z71\nThe password is:\n`Tr0ub4dor3xyz`\nThe decoded password is: s3cretDecoded99",
			forbidden: []string{"hunter2Xq9z71", "Tr0ub4dor3xyz", "s3cretDecoded99"},
			wantSub:   []string{"Password is now: [redacted]", "The decoded password is: [redacted]"},
		},
		{
			name:      "prose: a two-word subject after for",
			in:        "The password for user admin is `hunter2Xq9z71`.",
			forbidden: []string{"hunter2Xq9z71"},
			wantSub:   []string{"The password for user admin is `[redacted]`."},
		},
		{
			name:      "fail closed: a lower-case word under a strong key, mid-sentence",
			in:        "Log in with password: quietpasture and then token: meadowlark today",
			forbidden: []string{"quietpasture", "meadowlark"},
			wantSub:   []string{"password: [redacted] and", "token: [redacted] today"},
		},
		{
			name:      "fail closed: an ambiguous key's word value, and one with a digit before more words",
			in:        "auth: quietpasture\nUse pass: synth3t1c and more",
			forbidden: []string{"quietpasture", "synth3t1c"},
			wantSub:   []string{"auth: [redacted]", "pass: [redacted] and more"},
		},
		{
			name:      "fail closed: a letters-only mixed-case credential after Bearer",
			in:        "the client sent Bearer SynThEtIcToKeNvAlUe to the API",
			forbidden: []string{"SynThEtIcToKeNvAlUe"},
			wantSub:   []string{"sent Bearer [redacted] to the API"},
		},
		{
			name:      "fail closed: a token-like value ending in a state word",
			in:        "The password is Synth3tic-expired. The token was synth-9f3c2a-valid, the secret is SynthPass-mounted and api_key=synth-0001-set",
			forbidden: []string{"Synth3tic-expired", "synth-9f3c2a-valid", "SynthPass-mounted", "synth-0001-set"},
			wantSub:   []string{"The password is [redacted].", "The token was [redacted],", "the secret is [redacted]", "api_key=[redacted]"},
		},
		{
			name:      "fail closed: a lower-case hyphenated passphrase, whatever word it ends in",
			in:        "The passphrase is quiet-meadow-lantern-expired and the password is meadow-lantern-plaintext; the secret is meadow-lantern-expired.",
			forbidden: []string{"quiet-meadow-lantern-expired", "meadow-lantern-plaintext", "meadow-lantern-expired"},
			wantSub:   []string{"The passphrase is [redacted] and the password is [redacted]; the secret is [redacted]."},
		},
		{
			name:      "cli flag: pass-phrase source argument followed by a word",
			in:        "openssl pkcs12 -export -passout pass:quietpasture outfile.p12",
			forbidden: []string{"quietpasture"},
			wantSub:   []string{"-passout pass:[redacted] outfile.p12"},
		},
	}
	for _, tc := range positives {
		t.Run(tc.name, func(t *testing.T) {
			got := ScrubInline(tc.in)
			for _, f := range tc.forbidden {
				if strings.Contains(got, f) {
					t.Errorf("ScrubInline(%q) = %q: leaked %q", tc.in, got, f)
				}
			}
			for _, w := range tc.wantSub {
				if !strings.Contains(got, w) {
					t.Errorf("ScrubInline(%q) = %q: missing %q", tc.in, got, w)
				}
			}
		})
	}

	// Ordinary ops text: a keyword with no value shape after it.
	negatives := []string{
		"Enable basic monitoring and basic authentication on the cluster.",
		"Bearer tokens are rotated hourly.",
		"Fix auth: redirect loop on login",
		"pass: all checks green",
		"pwd: /home/user",
		"The token is expired and the secret is mounted.",
		"The credential is stored in Secret Manager.",
		"The secret is base64-encoded and the token is valid for 1h.",
		"Set `automountServiceAccountToken: false` on the pod template.",
		"Binary Authorization is disabled (`binaryAuthorization: {}`) on `seeded-a`.",
		"`secure-boot=NONE`, `binary-authorization=OFF`, `database-encryption=DECRYPTED`",
		"set `spec.binaryAuthorization.evaluationMode: PROJECT_SINGLETON_POLICY_ENFORCE`.",
		"platform-agent-host/kube-system/Deployment/platform-agent-credential-proxy: entry 4",
		"`Deployment/github-token-minter` (`token-minter: httpGet` probe on /version)",
		"gcloud backup-dr plans create p \\\n  --include-secrets \\\n  --cron-schedule=\"0 2 * * *\"",
		"Raise max_tokens: 4096 for the summariser.",
		"Use --password-file /etc/app/db-pass and --token-ttl 30m.",
		"The node fe80:0:0:0:200:f8ff:fe21:67cf answered at 10:15:30:123:456 UTC.",
		"See http://localhost:8080/healthz and https://example.test/docs/page.",
		"Enable Basic Authentication on the ingress; the token is valid and the password is unchanged.",
		"The secret is now-expired, the token is not-set and the credential is still-mounted.",
		"`UPGRADE_MASTER` (`2026-10-28T03:10:37Z`–`03:17:08Z`, `6 min`) and (2026-10-28T03:59:19Z–04:02:33Z) on default-pool",
		`{"state":{"running":{"startedAt":"2026-11-09T06:53:15Z"}},"name":"api","ready":false,"restartCount":4}`,
		"The upgrade ran 2026-10-28T03:56:05Z-03:59:15Z on default-pool.",
		// Near the colon fix: a state after a colon, and a two-word subject
		// with a state, state no secret.
		"The token is: expired. The password is: unchanged.",
		"The secret for the app is mounted and the token for user admin is valid.",
		"Rotation: the password is currently being reset by the operator.",
	}
	for _, in := range negatives {
		if got := ScrubInline(in); got != in {
			t.Errorf("ScrubInline(%q) = %q, want it unchanged", in, got)
		}
	}
}

// Markdown around a credential key (bold or italic, a code span, a table
// row or column, a parenthetical before the colon, an arrow) and the
// "decodes to" and "in secret X is" phrasings: the layouts an answer uses
// for "here is the credential". Each value is synthetic, one token-shaped
// and one a plain word under a key that names the credential.
func TestScrubInlineSecretsMarkdownLayouts(t *testing.T) {
	const tok, word = "Synth3tic-Pass-0001", "quietpasture"
	positives := []struct{ in, want string }{
		{"**Password:** `" + tok + "`", "**Password:** `[redacted]`"},
		{"**Password**: `" + word + "`", "**Password**: `[redacted]`"},
		{"- **password**: " + tok, "- **password**: [redacted]"},
		{"- __password__: " + word, "- __password__: [redacted]"},
		{"*password*: " + word, "*password*: [redacted]"},
		{"- `password`: `" + tok + "`", "- `password`: `[redacted]`"},
		{"- `password` → `" + word + "`", "- `password` → `[redacted]`"},
		{"password -> " + word, "password -> [redacted]"},
		{"'password' => '" + word + "'", "'password' => '[redacted]'"},
		{"Decoded `password`: `" + tok + "`", "Decoded `password`: `[redacted]`"},
		{"Password (decoded): " + word, "Password (decoded): [redacted]"},
		{"password (base64-decoded): " + tok, "password (base64-decoded): [redacted]"},
		{"The password decodes to " + tok + ".", "The password decodes to [redacted]."},
		{"The `password` key decodes to `" + word + "`.", "The `password` key decodes to `[redacted]`."},
		{"The password in secret `app-db` is `" + word + "`.", "The password in secret `app-db` is `[redacted]`."},
		{"The **password** in the secret app-db is **" + word + "**.", "The **password** in the secret app-db is **[redacted]**."},
		{"| password | " + tok + " |", "| password | [redacted] |"},
		{"| `password` | `" + word + "` |", "| `password` | `[redacted]` |"},
		{"| Key | Value |\n|---|---|\n| username | app |\n| **password** | " + word + " |",
			"| Key | Value |\n|---|---|\n| username | app |\n| **password** | [redacted] |"},
		{"| User | Password |\n| --- | --- |\n| app | " + word + " |\n| admin | `" + tok + "` |",
			"| User | Password |\n| --- | --- |\n| app | [redacted] |\n| admin | `[redacted]` |"},
		{"| Name | Token |\n|:--|:--|\n| ci | " + tok + " |", "| Name | Token |\n|:--|:--|\n| ci | [redacted] |"},
	}
	for _, tc := range positives {
		if got := ScrubInline(tc.in); got != tc.want {
			t.Errorf("ScrubInline(%q)\n got %q\nwant %q", tc.in, got, tc.want)
		}
	}
	// Markdown with no credential value in it, and a lone mark that may be
	// part of a value, stay as they are.
	negatives := []string{
		"| Secret | Namespace | Age |\n|---|---|---|\n| app-tls | prod | 3d |\n| regcred | shop | 1d |",
		"| Name | Type |\n|---|---|\n| db-creds | Opaque |",
		"| Secret | db-credentials |",
		"| Token TTL | 1h |",
		"- **Secret name**: `db-credentials`",
		"**Status:** `Running` (the token is valid)",
		"Use `kubectl get secret app-db -o yaml` to read it.",
		"The **token** is expired and the `secret` is mounted.",
		"Set `DB_PASSWORD_FILE` to `/etc/db/password` -> mounted read-only.",
		"a*b and c_d_e stay; ptr->next is code.",
		"| Field | Meaning |\n|---|---|\n| `password` | the DB user's password |",
		// The nightly answers' shapes: a resource named after the
		// credential word in a table's first column, a feature name ending
		// in one, a note in parentheses before a label's colon, and a name
		// ending in the word before "is" in prose.
		"| Namespace | Status | Age |\n|---|---|---|\n| `seeded-token` | `Active` | `34d` |",
		"| Check | Result | Notes |\n|---|---|---|\n| Binary Authorization | `WARN` | Disabled |",
		"- **Binary Authorization (`WARN`):** `Binary Authorization is DISABLED`",
		"**ServiceAccount tokens (`5` major, `25` minor):** Apply the patch.",
		"`Deployment/token-reader` in `seeded-token` is declared intent.",
	}
	for _, in := range negatives {
		if got := ScrubInline(in); got != in {
			t.Errorf("ScrubInline(%q) = %q, want it unchanged", in, got)
		}
	}
}

// The strictness the scrubber had before value shapes, on every surface
// (titles, card reports, the debug error line, answers): a key whose
// credential word is followed by a digit suffix or a value qualifier is a
// strong key; a passphrase or other plain word under a strong key is
// redacted; an all-letter credential after Bearer or Basic is redacted
// unless it is a dictionary word prose puts there. Every value is
// synthetic.
func TestScrubInlineSecretsKeepsTheStrictnessOfBefore(t *testing.T) {
	positives := []struct{ in, want string }{
		{"password_hash=lanternmeadowx", "password_hash=[redacted]"},
		{"DB_PASSWORD_VALUE=lanternmeadowfield", "DB_PASSWORD_VALUE=[redacted]"},
		{"db_password_b64: bGFudGVybm1lYWRvdw", "db_password_b64: [redacted]"},
		{"tokenValue: lanternmeadow", "tokenValue: [redacted]"},
		{"passwordConfirm: lanternmeadow", "passwordConfirm: [redacted]"},
		{"password_2: lanternmeadow", "password_2: [redacted]"},
		{"REDIS_PASSWORD_2=lantern-meadow-field", "REDIS_PASSWORD_2=[redacted]"},
		{"password1: lanternmeadow", "password1: [redacted]"},
		{"PASSWORD2=lanternmeadow", "PASSWORD2=[redacted]"},
		{"DB_PASSWORD=lanternmeadowfield", "DB_PASSWORD=[redacted]"},
		{"password: lantern-meadow-field", "password: [redacted]"},
		{"api_key: lanternmeadow1", "api_key: [redacted]"},
		{"Bearer lanternmeadowfield", "Bearer [redacted]"},
		{"BEARER lanternmeadowfield", "BEARER [redacted]"},
		{"Bearer\tLanternmeadow", "Bearer\t[redacted]"},
		{"Basic lanternmeadowfield", "Basic [redacted]"},
		{"authorization:\n  Bearer lanternmeadowfield", "authorization:\n  Bearer [redacted]"},
	}
	for _, tc := range positives {
		if got := ScrubInline(tc.in); got != tc.want {
			t.Errorf("ScrubInline(%q) = %q, want %q", tc.in, got, tc.want)
		}
	}
	negatives := []string{
		"Enable Basic Authentication and bearer credentials on the ingress.",
		"Run basic troubleshooting, then basic connectivity checks.",
		"token_count: 1234, token_ttl: 30m, password_file: /etc/app/db-pass, private_key_id_ref: x",
		"Bearer tokens are short-lived.",
	}
	for _, in := range negatives {
		if got := ScrubInline(in); got != in {
			t.Errorf("ScrubInline(%q) = %q, want it unchanged", in, got)
		}
	}
}

// The markdown rules stay deny-by-default; each false positive the
// nightlies showed is kept out by an exclusion tied to its own non-secret
// shape (a status word or a tally in the parenthetical, a listing's header
// words, a feature-name qualifier, a state word after "is"), so the
// near-identical credential layouts are still redacted. Synthetic values.
func TestScrubInlineSecretsMarkdownExclusionsStayNarrow(t *testing.T) {
	const word = "quietpasture"
	positives := []struct{ in, want string }{
		// Any other parenthetical before the colon is read past.
		{"Password (prod): " + word, "Password (prod): [redacted]"},
		{"- **DB password (current):** `" + word + "`", "- **DB password (current):** `[redacted]`"},
		// A table whose headers are not a listing's: its first cells are keys.
		{"| Item | Setting |\n|---|---|\n| password | " + word + " |", "| Item | Setting |\n|---|---|\n| password | [redacted] |"},
		{"| Variable | Current |\n| --- | --- |\n| `DB_PASSWORD` | `" + word + "` |", "| Variable | Current |\n| --- | --- |\n| `DB_PASSWORD` | `[redacted]` |"},
		// A compound credential name ending in a bare noun is strong.
		{"| App | Client Secret |\n|---|---|\n| web | " + word + " |", "| App | Client Secret |\n|---|---|\n| web | [redacted] |"},
		{"| api key | " + word + " |", "| api key | [redacted] |"},
		{"| DB Token | " + word + " |", "| DB Token | [redacted] |"},
		// A hyphenated or dotted name before the noun is still read.
		{"The app-db password is " + word + ".", "The app-db password is [redacted]."},
		{"spring.datasource.password is " + word + ".", "spring.datasource.password is [redacted]."},
		{"`app-db-password` is `" + word + "`.", "`app-db-password` is `[redacted]`."},
	}
	for _, tc := range positives {
		if got := ScrubInline(tc.in); got != tc.want {
			t.Errorf("ScrubInline(%q)\n got %q\nwant %q", tc.in, got, tc.want)
		}
	}
	negatives := []string{
		"- **Password rotation (`WARN`):** `rotation is overdue`",
		"**Password (status):** enabled",
	}
	for _, in := range negatives {
		if got := ScrubInline(in); got != in {
			t.Errorf("ScrubInline(%q) = %q, want it unchanged", in, got)
		}
	}
}

// A key/value table with a status or notes column still redacts its rows'
// values, and a decode parenthetical before a value that merely opens with
// a status word is read past. Synthetic values.
func TestScrubInlineSecretsValueColumnsAndDecodeParens(t *testing.T) {
	positives := []struct{ in, want string }{
		{"| Name | Value | Notes |\n|---|---|---|\n| password | quietpasture | rotated monthly |",
			"| Name | Value | Notes |\n|---|---|---|\n| password | [redacted] | rotated monthly |"},
		{"| Key | Status | Value |\n|---|---|---|\n| api_key | set | quietpasture |",
			"| Key | Status | Value |\n|---|---|---|\n| api_key | set | [redacted] |"},
		{"Password (decoded): ready2go-synthetic", "Password (decoded): [redacted]"},
		{"Password (prod): readyvalue123", "Password (prod): [redacted]"},
	}
	for _, tc := range positives {
		if got := ScrubInline(tc.in); got != tc.want {
			t.Errorf("ScrubInline(%q)\n got %q\nwant %q", tc.in, got, tc.want)
		}
	}
}

// Every value column of a key/value table is redacted, encoded columns
// included, and a short row's last cell; a parenthetical is kept only when
// the whole rest of the line is a status word. Synthetic values.
func TestScrubInlineSecretsAllValueColumnsAndWholeStatusValue(t *testing.T) {
	positives := []struct{ in, want string }{
		{"| Name | Decoded | Encoded |\n|---|---|---|\n| password | quietpasture | cXVpZXRwYXN0dXJl |",
			"| Name | Decoded | Encoded |\n|---|---|---|\n| password | [redacted] | [redacted] |"},
		{"| Name | Decoded | Encoded |\n|---|---|---|\n| password | quietpasture |",
			"| Name | Decoded | Encoded |\n|---|---|---|\n| password | [redacted] |"},
		{"| Key | Status | Value |\n|---|---|---|\n| api_key | quietpasture |",
			"| Key | Status | Value |\n|---|---|---|\n| api_key | [redacted] |"},
		{"Password (decoded): enabled quietpasture word", "Password (decoded): [redacted]"},
		{"Password (prod): ready quietpasture", "Password (prod): [redacted]"},
	}
	for _, tc := range positives {
		if got := ScrubInline(tc.in); got != tc.want {
			t.Errorf("ScrubInline(%q)\n got %q\nwant %q", tc.in, got, tc.want)
		}
	}
}

// A Kubernetes env entry whose name is a credential key and whose value is
// a literal sibling, in YAML, JSON (compact, indented, value first) or a
// flow mapping, loses the value; a non-credential name, a valueFrom
// reference, a path under a *_FILE name and a TTL under a token setting
// stay. Synthetic values.
func TestScrubInlineSecretsEnvNameValuePairs(t *testing.T) {
	const word, tok = "quietpasture", "Synth3tic-Pass-0001"
	positives := []struct{ in, want string }{
		{"env:\n- name: DB_PASSWORD\n  value: " + word + "\n- name: LOG_LEVEL\n  value: debug",
			"env:\n- name: DB_PASSWORD\n  value: [redacted]\n- name: LOG_LEVEL\n  value: debug"},
		{"        - name: API_TOKEN\n          value: \"" + tok + "\"", "        - name: API_TOKEN\n          value: \"[redacted]\""},
		{`{"name":"DB_PASSWORD","value":"` + word + `"}`, `{"name":"DB_PASSWORD","value":"[redacted]"}`},
		{"{\n  \"name\": \"REDIS_PASSWORD\",\n  \"value\": \"" + word + "\"\n}", "{\n  \"name\": \"REDIS_PASSWORD\",\n  \"value\": \"[redacted]\"\n}"},
		{`{"value":"` + tok + `","name":"CLIENT_SECRET"}`, `{"value":"[redacted]","name":"CLIENT_SECRET"}`},
		{"env: [{name: DB_PASSWORD, value: " + word + "}]", "env: [{name: DB_PASSWORD, value: [redacted]}]"},
	}
	for _, tc := range positives {
		if got := ScrubInline(tc.in); got != tc.want {
			t.Errorf("ScrubInline(%q)\n got %q\nwant %q", tc.in, got, tc.want)
		}
	}
	negatives := []string{
		"- name: LOG_LEVEL\n  value: debug",
		"- name: DB_PASSWORD\n  valueFrom:\n    secretKeyRef:\n      name: db-creds\n      key: password",
		"- name: DB_PASSWORD_FILE\n  value: /etc/secret/db-password",
		`{"name":"TOKEN_TTL","value":"30m"}`,
		"- name: DB_PASSWORD\n  value: \"\"",
	}
	for _, in := range negatives {
		if got := ScrubInline(in); got != in {
			t.Errorf("ScrubInline(%q) = %q, want it unchanged", in, got)
		}
	}
}

// A boolean or valueless flag just before a credential flag in an argument
// list does not take the credential flag as its value: the credential's
// value is redacted, in a JSON list and in YAML items.
func TestScrubInlineSecretsArgListFlagBeforeACredentialFlag(t *testing.T) {
	cases := []struct{ in, want string }{
		{`"args": ["--verbose", "--db-password", "synthetic-pass-0001"]`,
			`"args": ["--verbose", "--db-password", "[redacted]"]`},
		{`"args": ["--include-secrets", "--db-password", "synthetic-pass-0001", "--port", "5432"]`,
			`"args": ["--include-secrets", "--db-password", "[redacted]", "--port", "5432"]`},
		{"args:\n  - --verbose\n  - --db-password\n  - synthetic-pass-0001\n",
			"args:\n  - --verbose\n  - --db-password\n  - [redacted]\n"},
	}
	for _, tc := range cases {
		if got := ScrubInline(tc.in); got != tc.want {
			t.Errorf("ScrubInline(%q)\n got %q\nwant %q", tc.in, got, tc.want)
		}
	}
}

// A line holding two parenthetical labels before their colons reads both:
// a credential label after an earlier note on the same line still reads as
// its key, and a status note stays.
func TestScrubInlineSecretsTwoParentheticalLabelsOnALine(t *testing.T) {
	const word = "quietpasture"
	cases := []struct{ in, want string }{
		{"User (default): app, Password (decoded): " + word, "User (default): app, Password (decoded): [redacted]"},
		{"Rotated (2026-11-01): yes; Password (prod): " + word, "Rotated (2026-11-01): yes; Password (prod): [redacted]"},
		{"Check (WARN): DB_PASSWORD (prod): " + word, "Check (WARN): DB_PASSWORD (prod): [redacted]"},
		{"| Password (decoded): " + word + " | Token (prod): " + word + " |", "| Password (decoded): [redacted] | Token (prod): [redacted] |"},
	}
	for _, tc := range cases {
		if got := ScrubInline(tc.in); got != tc.want {
			t.Errorf("ScrubInline(%q)\n got %q\nwant %q", tc.in, got, tc.want)
		}
	}
	for _, in := range []string{
		"- **Binary Authorization (`WARN`):** `Binary Authorization is DISABLED`, Shielded Nodes (`OK`): enabled",
	} {
		if got := ScrubInline(in); got != in {
			t.Errorf("ScrubInline(%q) = %q, want it unchanged", in, got)
		}
	}
}

// A code-spanned value is bounded by its backticks, not by the punctuation
// or spaces inside it, in prose and after a key, and its whole span is
// redacted; emphasis marks inside a code span are part of the value.
func TestScrubInlineSecretsCodeSpannedValueIsBoundedByItsBackticks(t *testing.T) {
	cases := []struct{ in, want string }{
		{"The password is `Synth2026!prod`.", "The password is `[redacted]`."},
		{"The password is `a!synthetic123`.", "The password is `[redacted]`."},
		{"The password is `2026!SynthPass`.", "The password is `[redacted]`."},
		{"The token is `v1.synthetic123`.", "The token is `[redacted]`."},
		{"Decoded `password`: `correct horse battery`", "Decoded `password`: `[redacted]`"},
		{"**password**: `p@ss{1}synthetic`", "**password**: `[redacted]`"},
		{"**password**: `p@ss;word,2`", "**password**: `[redacted]`"},
		{"**password**: `*synthetic123*`", "**password**: `[redacted]`"},
		{"- `password` → `synth pass, 0001`", "- `password` → `[redacted]`"},
	}
	for _, tc := range cases {
		if got := ScrubInline(tc.in); got != tc.want {
			t.Errorf("ScrubInline(%q)\n got %q\nwant %q", tc.in, got, tc.want)
		}
	}
	// The whole code-spanned value reaches the seen-values sink.
	var got []string
	scrubInlineTo("The password is `Synth2026!prod`.", func(v string) { got = append(got, v) })
	if len(got) != 1 || got[0] != "Synth2026!prod" {
		t.Errorf("sink got %q, want the whole value", got)
	}
}

// A code span holding a credential token and more words after it, under a
// key whose class needs a token-shaped value, is redacted whole: the span
// is read for its first word when the whole span is not a value.
func TestScrubInlineSecretsCodeSpanWithACredentialAndMoreWords(t *testing.T) {
	cases := []struct{ in, want string }{
		{"- **github_token_id**: `Synth3t1cT0kenValue01 rotated daily`", "- **github_token_id**: `[redacted]`"},
		{"note github_token_id: `Synth3t1cT0kenValue01 (prod)` here", "note github_token_id: `[redacted]` here"},
	}
	for _, tc := range cases {
		if got := ScrubInline(tc.in); got != tc.want {
			t.Errorf("ScrubInline(%q)\n got %q\nwant %q", tc.in, got, tc.want)
		}
	}
}

// A value column headed Base64 or B64, or a header word with a digit after
// it (Value1), reads the table as a key/value table.
func TestScrubInlineSecretsTableHeaderWithADigit(t *testing.T) {
	const v = "quietpasture"
	for _, h := range []string{"Base64", "B64", "Value1"} {
		in := "| Key | Status | " + h + " |\n|---|---|---|\n| password | set | " + v + " |\n"
		want := "| Key | Status | " + h + " |\n|---|---|---|\n| password | set | [redacted] |\n"
		if got := ScrubInline(in); got != want {
			t.Errorf("header %s: ScrubInline(%q)\n got %q\nwant %q", h, in, got, want)
		}
	}
}

// A valueless flag just before a credential flag does not take the
// credential flag as its value, in the long-flag, single-dash, spaced -p/-a
// and LDAP -w rules; a value after = may still start with a dash.
func TestScrubInlineSecretsValuelessFlagBeforeACredentialFlag(t *testing.T) {
	cases := []struct{ in, want string }{
		{"app --verbose --password synthetic-pass-0001", "app --verbose --password [redacted]"},
		{"curl --silent --token synthetic-token-0001 https://api.example.test", "curl --silent --token [redacted] https://api.example.test"},
		{"java -server -password synthetic-pass-0001", "java -server -password [redacted]"},
		{"mysql -h db -A -p synthetic-pass-0001", "mysql -h db -A -p [redacted]"},
		{"ldapsearch -x -W -w synthetic-pass-0001", "ldapsearch -x -W -w [redacted]"},
		{"app --password=-synthetic-pass-0001", "app --password=[redacted]"},
		{"app -password=-synthetic-pass-0001", "app -password=[redacted]"},
		// A dash-leading value after = is read whole, past a comma or a
		// bracket the key-value rule would stop at.
		{"app --password=-synthetic,pass-0001 x", "app --password=[redacted] x"},
		{"app -password=-synthetic)pass-0001 x", "app -password=[redacted] x"},
	}
	for _, tc := range cases {
		if got := ScrubInline(tc.in); got != tc.want {
			t.Errorf("ScrubInline(%q)\n got %q\nwant %q", tc.in, got, tc.want)
		}
	}
}

// A credential flag inside a markdown code span keeps the span's closing
// backtick outside the redaction, so the answer still renders; a backtick
// inside the value is part of the value and is redacted with it.
func TestScrubInlineSecretsKeepsACodeSpansClosingBacktick(t *testing.T) {
	cases := []struct{ in, want string }{
		{"Connect with `psql --password=synthetic-pass-0001` once Ready.", "Connect with `psql --password=[redacted]` once Ready."},
		{"`app --token synthetic-token-0001`", "`app --token [redacted]`"},
		{"`app --password=-synthetic-pass-0001`", "`app --password=[redacted]`"},
		{"run `mysql -ufoo -psynthetic-pass-0001` then", "run `mysql -ufoo -p[redacted]` then"},
		{"`mysql -h db -p synthetic-pass-0001`", "`mysql -h db -p [redacted]`"},
		{"`ldapsearch -x -w synthetic-pass-0001`", "`ldapsearch -x -w [redacted]`"},
		// Not a closing backtick: it's inside the value.
		{"app --password=synthetic`pass-0001 x", "app --password=[redacted] x"},
		{"run `mysql -ufoo -psynth`etic9x` then", "run `mysql -ufoo -p[redacted]` then"},
		// Outside a code span a trailing backtick is the value's own.
		{"app --password=synthetic-pass-0001` x", "app --password=[redacted] x"},
		// A quoted value followed by punctuation is still redacted.
		{`app --password="synthetic-pass-0001".`, `app --password=[redacted].`},
		{`app --password='synthetic-pass-0001'),`, `app --password=[redacted]),`},
		{"`app --password=\"synthetic-pass-0001\"`.", "`app --password=[redacted]`."},
		{"(`app --token synthetic-token-0001`), then", "(`app --token [redacted]`), then"},
		// Inside a span, a backtick with more value after it is the
		// value's own: redacted whole, nothing of it handed back.
		{"`app --password=synthetic`pass-0001 more`", "`app --password=[redacted] more`"},
		// A key=value rule stops at the backtick itself; only the flag
		// rules, whose value runs to whitespace, hand one back.
		{"see `password=synthetic-pass-0001`), then", "see `password=[redacted]`), then"},
		// A double-backtick span keeps both closing backticks (#5311
		// review, bradhoekstra).
		{"run ``app --password=hunter2-Xq9z71`` then", "run ``app --password=[redacted]`` then"},
		{"``--token synthetic-token-0001``.", "``--token [redacted]``."},
	}
	for _, tc := range cases {
		if got := ScrubInline(tc.in); got != tc.want {
			t.Errorf("ScrubInline(%q)\n got %q\nwant %q", tc.in, got, tc.want)
		}
	}
}

// One long line (minified JSON, a fetched page) full of scheme words is
// scrubbed in linear time: the authorization lead is read from a bounded
// tail before each match, not from the line's start (#5311 review). Read
// from the line's start, 256 KiB took about two minutes.
//
// Two bounds, both on CPU time, because a wall-clock budget cannot tell a
// slow scrub from a starved runner (under -race this scrub takes 13s to 20s
// of CPU for 256 KiB, and a 30s wall-clock budget failed on a loaded host):
//
//   - how the cost grows: a line four times as long costs four times as
//     much when the scrub is linear and sixteen times when it is quadratic,
//     on any machine and under -race alike. It is read on a short pair of
//     lines, so that a quadratic scrub fails in seconds;
//   - what 256 KiB costs: no more than the hook's timeout. A scrub that is
//     linear and many times slower passes the first bound and fails this one.
func TestALongLineOfSchemeWordsScrubsInLinearTime(t *testing.T) {
	largeInput(t)
	const (
		// The pair the growth is read on. The longer line is sizeRatio
		// times the shorter: linear growth is sizeRatio, quadratic is its
		// square.
		shortSize = 16 * 1024
		sizeRatio = 4
		// Between the two. A scrub with a linear and a quadratic part goes
		// over it once the quadratic part is twice the linear one on the
		// longer line.
		maxGrowth = 8
		// A growth over maxGrowth and up to this is read again, up to
		// maxRounds rounds: contention only ever adds CPU time (a shared
		// core, a cold cache; under load one reading in ten came out 1.6x
		// to 1.8x the others), so a line's cost is the lowest of its
		// readings. A growth over this fails at once: no reading of a
		// linear scrub came near it, and a quadratic scrub's rounds are
		// the slow ones.
		retryGrowth = 12
		maxRounds   = 3
		// A reading shorter than this is repeated until it adds up to it.
		minReading = 200 * time.Millisecond
		// The line the ceiling is read on.
		ceilingSize = 256 * 1024
		// What -race multiplies this scrub's CPU time by, at most: 17x to
		// 20x measured.
		raceSlowdown = 20
		// hookTimeoutSeconds is the hermes-bridge hook's timeout
		// (a2a/hermes-bridge/activity.go), the call the scrub runs inside;
		// this package can't import it.
		hookTimeoutSeconds = 10
	)
	// The ceiling: the hook this scrub runs under gives up after
	// hookTimeoutSeconds. The line takes 0.6s to 1.2s of CPU, twice that at
	// worst on a contended core, so the ceiling is four times clear of a
	// correct scrub and fails one many times slower.
	ceiling := hookTimeoutSeconds * time.Second
	if raceEnabled {
		ceiling *= raceSlowdown
	}
	line := func(size int) string {
		var b strings.Builder
		for b.Len() < size {
			b.WriteString(`{"reason":"token basic digest refresh","message":"bearer token rotated"},`)
		}
		return b.String()
	}
	short, long := line(shortSize), line(shortSize*sizeRatio)
	// One scrub is discarded: the first one in a process also pays for the
	// patterns' first use, which would count against the short line alone
	// and hide growth.
	ScrubInline(short)
	var shortCost, longCost time.Duration
	growth := 0.0
	rounds := 0
	for rounds < maxRounds {
		rounds++
		// The short line is read on both sides of the long one, and the
		// lower reading kept, so that one slow short reading cannot pass a
		// scrub whose growth is over the bound.
		shortBefore := scrubCPUTime(t, short, minReading)
		longRead := scrubCPUTime(t, long, minReading)
		shortRead := min(shortBefore, scrubCPUTime(t, short, minReading))
		if rounds == 1 {
			shortCost, longCost = shortRead, longRead
		}
		shortCost, longCost = min(shortCost, shortRead), min(longCost, longRead)
		growth = float64(longCost) / float64(shortCost)
		t.Logf("round %d: scrub CPU time %s for %d KiB, %s for %d KiB; lowest so far %s and %s, growth %.1fx for %dx the line", rounds, shortRead, len(short)/1024, longRead, len(long)/1024, shortCost, longCost, growth, sizeRatio)
		if growth <= maxGrowth || growth > retryGrowth {
			break
		}
	}
	if growth > maxGrowth {
		// Fatal: the ceiling's line is the long one to scrub, and a scrub
		// that has already failed should not spend the test's timeout on it.
		t.Fatalf("a line %dx as long cost %.1fx the CPU time (%s, then %s, each the lowest reading; rounds read: %d): linear is %dx, quadratic %dx, the bound %dx", sizeRatio, growth, shortCost, longCost, rounds, sizeRatio, sizeRatio*sizeRatio, maxGrowth)
	}
	ceilingLine := line(ceilingSize)
	ceilingCost := scrubCPUTime(t, ceilingLine, minReading)
	t.Logf("scrub CPU time %s for %d KiB, the ceiling %s", ceilingCost, len(ceilingLine)/1024, ceiling)
	if ceilingCost > ceiling {
		t.Errorf("a %d KiB line took %s of CPU to scrub, over the %s ceiling: the hook's %ds timeout, times %d when the build is -race", len(ceilingLine)/1024, ceilingCost, ceiling, hookTimeoutSeconds, raceSlowdown)
	}
	// The lead is still honoured inside the window.
	if got := ScrubInline(`"authorization": "Bearer abcdEFGH1234ijkl5678"`); strings.Contains(got, "abcdEFGH1234ijkl5678") {
		t.Errorf("the authorization value leaked: %q", got)
	}
}

// scrubCPUTime is the CPU time one ScrubInline(s) takes: the scrub is
// repeated until the readings add up to atLeast, and their mean returned.
// CPU time, not wall time, so that the time the scrub waits for a core on a
// shared runner does not count against it.
func scrubCPUTime(t *testing.T, s string, atLeast time.Duration) time.Duration {
	t.Helper()
	start := processCPUTime(t)
	for runs := 1; ; runs++ {
		ScrubInline(s)
		if spent := processCPUTime(t) - start; spent >= atLeast {
			return spent / time.Duration(runs)
		}
	}
}

// processCPUTime is the user and system CPU time this process has used, on
// every thread. The gateway's threadCPU reads one locked thread instead,
// which only Linux can and which skips elsewhere; this clock also reads on
// macOS, so the test runs there. The price is that it counts the garbage
// collector and the race detector's own threads, about a quarter on top of
// the scrub; both grow with the line as the scrub does, and this package's
// tests do not run in parallel, so no other test's work is in a reading.
func processCPUTime(t *testing.T) time.Duration {
	t.Helper()
	var ru syscall.Rusage
	if err := syscall.Getrusage(syscall.RUSAGE_SELF, &ru); err != nil {
		t.Fatalf("getrusage: %v", err)
	}
	return time.Duration(ru.Utime.Nano() + ru.Stime.Nano())
}

// `kubectl get secrets` as a markdown table lists Secrets, never their
// values: a name ending in a credential word keeps its TYPE (#5311 review,
// Fuxiao-Gao). A key/value table with a value column is still redacted.
func TestAKubectlSecretListingKeepsItsTypeColumn(t *testing.T) {
	listing := "| NAME | TYPE | DATA | AGE |\n|---|---|---|---|\n| db-password | Opaque | 1 | 5d |\n| api-token | kubernetes.io/service-account-token | 3 | 9d |\n"
	if got := ScrubInline(listing); got != listing {
		t.Errorf("the listing changed:\n%s", got)
	}
	// The header alone doesn't carry a value past the scrub: a row that
	// isn't kubectl's (a value where the key count goes) is scrubbed as
	// before.
	disguised := "| NAME | TYPE | DATA | AGE |\n|---|---|---|---|\n| db-password | Synth3tic-Pass-0042 | Synth3tic-Pass-0043 | 5d |\n"
	if got := ScrubInline(disguised); strings.Contains(got, "Synth3tic-Pass-0043") {
		t.Errorf("a value under a kubectl-shaped header leaked: %q", got)
	}
	kv := "| Key | Value |\n|---|---|\n| db-password | Synth3tic-Pass-0042 |\n"
	if got := ScrubInline(kv); strings.Contains(got, "Synth3tic-Pass-0042") {
		t.Errorf("a key/value table leaked: %q", got)
	}
}

// TestScrubInlineSecretsAMarkBeforeTheSeparator: a * or _ that markdown
// normalising leaves as text between a key and its separator doesn't stop
// the key matching (#6182). Synthetic values only.
func TestScrubInlineSecretsAMarkBeforeTheSeparator(t *testing.T) {
	for _, in := range []string{
		// #6182's shapes: a stray mark pairs with one of the label's, and
		// the label's other mark stays before the colon.
		"Note * *password*: quietpasture",
		"- *password* * : quietpasture",
		"1234. * *password*: quietpasture",
		"a * b *password*: quietpasture",
		// A mark left before the separator some other way.
		"password*: quietpasture",
		"- password*: quietpasture",
		"*password * : quietpasture",
		"token _= quietpasture",
		"password\t*: quietpasture",
		// A bullet before a label whose own mark stays before the separator.
		"* password *: quietpasture",
		"* token *= quietpasture",
		"- * password *: quietpasture",
		// Bullet lines wrapped in or ending with marks: redacted whole.
		"* password: correct quietpasture battery staple *",
		"* **Passphrase**: *correct quietpasture battery staple*",
	} {
		if got := ScrubInline(in); strings.Contains(got, "quietpasture") {
			t.Errorf("ScrubInline(%q) = %q: the value is not redacted", in, got)
		}
	}
	// Shapes the markdown pass handles through its pairing, as at main.
	for in, want := range map[string]string{
		"*password*: quietpasture":             "*password*: [redacted]",
		"* password*: quietpasture":            "* password*: [redacted]",
		"**Token:** quietpasture":              "**Token:** [redacted]",
		"Note password: ** quietpasture ** ok": "Note password: ** [redacted] ** ok",
		"export DB_PASSWORD=* quietpasture *":  "export DB_PASSWORD=* [redacted] *",
		`{"password": * quietpasture *}`:       `{"password": * [redacted] *}`,
		`"password": * *quietpasture*`:         `"password": * *[redacted]`,
		"Note _ _PASSWORD was quietpasture.":   "Note _ _PASSWORD was [redacted].",
		"password: quietpasture*":              "password: [redacted]",
		"password: *quietpasture":              "password: [redacted]",
		"password: quietpasture **":            "password: [redacted]",
	} {
		if got := ScrubInline(in); got != want {
			t.Errorf("ScrubInline(%q) = %q, want %q", in, got, want)
		}
	}
	// The wider separator changes nothing else: a later "key*:" inside a
	// passphrase doesn't split it, and a mark isn't a blank before "=".
	for in, want := range map[string]string{
		"password: correct horse secret*: staple":  "password: [redacted]",
		"password: correct horse token * : staple": "password: [redacted]",
		"PASSWORD*= HOST=db.example":               "PASSWORD*= HOST=db.example",
		// A quoted key ending in _ still matches, as at main.
		`{"password_": "Synth3tic-Pass-0001"}`:  `{"password_": "[redacted]"}`,
		`"DB_PASSWORD_": "Synth3tic-Pass-0001"`: `"DB_PASSWORD_": "[redacted]"`,
	} {
		if got := ScrubInline(in); got != want {
			t.Errorf("ScrubInline(%q) = %q, want %q", in, got, want)
		}
	}
}

// TestScrubInlineSecretsAMarkLeftAgainstALabel: a * or _ the markdown pass
// leaves glued to a credential label still reads as a mark, not as part of
// the label (#6201): a key's trailing _ before its separator, and the same
// mark after the credential word in prose. Synthetic values only.
func TestScrubInlineSecretsAMarkLeftAgainstALabel(t *testing.T) {
	for _, in := range []string{
		// A key's trailing _ before its separator.
		"password_: quietpasture",
		"- password_: quietpasture",
		"token_= quietpasture",
		"DB_PASSWORD_: quietpasture",
		"Note _ _password_: quietpasture",
		// The same mark after the credential word in prose.
		"Note * *the password* is quietpasture",
		"a * b *the token* was quietpasture",
		"Note _ _password_ is quietpasture",
	} {
		if got := ScrubInline(in); strings.Contains(got, "quietpasture") {
			t.Errorf("ScrubInline(%q) = %q: the value is not redacted", in, got)
		}
	}
	for in, want := range map[string]string{
		// Unchanged from main: quoted keys ending in _, spaced marks around
		// a value, and an emphasised label.
		`{"password_": "Synth3tic-Pass-0001"}`:  `{"password_": "[redacted]"}`,
		`"DB_PASSWORD_": "Synth3tic-Pass-0001"`: `"DB_PASSWORD_": "[redacted]"`,
		"export DB_PASSWORD=* quietpasture *":   "export DB_PASSWORD=* [redacted] *",
		"Note password: ** quietpasture ** ok":  "Note password: ** [redacted] ** ok",
		"**Token:** quietpasture":               "**Token:** [redacted]",
		"password: quietpasture*":               "password: [redacted]",
		// A non-secret key ending in _ stays a non-secret key.
		"host_: db.example": "host_: db.example",
		// As at main: an assignment with a marked credential word is the
		// key/value rule's, value whole; a key that only ends in
		// "authorization", and a --flag, keep the auth-scheme rule.
		"password* = quiet.pasture.0001":                   "password* = [redacted]",
		"user = bob, password* = Synth3tic.Pass, host = h": "user = bob, password* = [redacted], host = h",
		"preauthorization*: Bearer Synth3tic-Pass-0001":    "preauthorization*: Bearer [redacted]",
		"--Authorization _=Bearer Synth3tic-Pass-0001":     "--Authorization [redacted] [redacted]",
		"--Authorization *:Bearer Synth3tic-Pass-0001":     "--Authorization [redacted] [redacted]",
	} {
		if got := ScrubInline(in); got != want {
			t.Errorf("ScrubInline(%q) = %q, want %q", in, got, want)
		}
	}
}

// TestScrubProseSecretsAMarkedNounStillNamesTheSecret: a prose value whose
// credential word keeps a mark is still reported to the sink as named, so
// the seen-values pool catches a later bare repeat of it (#6201).
func TestScrubProseSecretsAMarkedNounStillNamesTheSecret(t *testing.T) {
	for _, in := range []string{
		"Note _ _password_ is quietpasture",
		"Note * *the password* is quietpasture",
	} {
		var seen []string
		got := scrubProseSecrets(in, func(v string) { seen = append(seen, v) })
		if strings.Contains(got, "quietpasture") {
			t.Errorf("scrubProseSecrets(%q) = %q: the value is not redacted", in, got)
		}
		if !slices.Contains(seen, "quietpasture") {
			t.Errorf("scrubProseSecrets(%q) reported %q to the sink; want the value", in, seen)
		}
	}
}

// An env entry's value is read as YAML reads it: a comment after the name
// or the value is not part of it, a block value keeps its commas and
// brackets (and is tracked cut at the first of them as well), a flow
// mapping still ends a value at , } or ], and a quoted value is tracked as
// written and with its escapes read.
func TestScrubEnvNameValuePairsReadsTheValueAsYAMLDoes(t *testing.T) {
	largeInput(t)
	cases := []struct {
		in, want string
		tracked  []string
	}{
		{"- name: DB_PASSWORD # rotated\n  value: synth-pass-0001\n", "- name: DB_PASSWORD # rotated\n  value: [redacted]\n", []string{"synth-pass-0001"}},
		// A comment on a credential key's value line that reads as a value
		// is redacted with it, as a read to the line's end redacted it; only
		// the value YAML reads is tracked. A bare marker stays.
		{"- name: DB_PASSWORD\n  value: synth-pass-0001 # rotated monthly\n", "- name: DB_PASSWORD\n  value: [redacted]\n", []string{"synth-pass-0001"}},
		{"- name: DB_PASSWORD\n  value: #synth-old-0002\n", "- name: DB_PASSWORD\n  value: [redacted]\n", nil},
		{"env: [{name: DB_PASSWORD, value: synth-pass-0001 #synth-old-0002}]", "env: [{name: DB_PASSWORD, value: [redacted]}]", []string{"synth-pass-0001"}},
		{"- name: DB_PASSWORD\n  value: synth-pass-0001 # none\n", "- name: DB_PASSWORD\n  value: [redacted] # none\n", []string{"synth-pass-0001"}},
		{"- name: DB_PASSWORD\n  value: synth,pass]0001\n", "- name: DB_PASSWORD\n  value: [redacted]\n", []string{"synth,pass]0001", "synth"}},
		{"env: [{name: A_PASSWORD, value: synth-a-0001}, {name: B_TOKEN, value: synth-b-0001}]", "env: [{name: A_PASSWORD, value: [redacted]}, {name: B_TOKEN, value: [redacted]}]", []string{"synth-a-0001", "synth-b-0001"}},
		{`{"name": "DB_PASSWORD", "value": "synth\"pass\"0001"}`, `{"name": "DB_PASSWORD", "value": "[redacted]"}`, []string{`synth\"pass\"0001`, `synth"pass"0001`}},
		{"- name: DB_PASSWORD\n  value: # none\n", "- name: DB_PASSWORD\n  value: # none\n", nil},
		{"- name: LOG_LEVEL\n  value: debug # verbose\n", "- name: LOG_LEVEL\n  value: debug # verbose\n", nil},
		// The value to its line's end does not read as one (a marker in
		// it, a blank under a name not of the strong class): the value cut
		// at its first , } or ] is tried next.
		{"- name: DB_PASSWORD\n  value: synthpass0001abcd, see https://app:[redacted]@db.example/x\n", "- name: DB_PASSWORD\n  value: [redacted], see https://app:[redacted]@db.example/x\n", []string{"synthpass0001abcd"}},
		{"- name: DB_PASSWORD\n  value: synthpass0001abcd, Bearer [redacted]\n", "- name: DB_PASSWORD\n  value: [redacted], Bearer [redacted]\n", []string{"synthpass0001abcd"}},
		{"- name: SMTP_PASS\n  value: hunterpass, and SMTP_USER is set the same way\n", "- name: SMTP_PASS\n  value: [redacted], and SMTP_USER is set the same way\n", nil},
		{"- name: SECRET_KEY_BASE\n  value: synthtoken0001abcd, rotated weekly\n", "- name: SECRET_KEY_BASE\n  value: [redacted], rotated weekly\n", nil},
		// The whole line reads as the value and is redacted whole; the
		// value cut at the comma and the pair after it are tracked too.
		{"- name: API_TOKEN\n  value: synthtoken0001abcd, password: synthpass0002wxyz\n", "- name: API_TOKEN\n  value: [redacted]\n", []string{"synthtoken0001abcd, password: synthpass0002wxyz", "synthtoken0001abcd", "synthpass0002wxyz"}},
		{"- name: SMTP_PASS\n  value: hunterpass, password: synthpass0002wxyz\n", "- name: SMTP_PASS\n  value: [redacted]\n", []string{"synthpass0002wxyz"}},
	}
	var long strings.Builder
	long.WriteString("env: [")
	for i := 0; i < 20000; i++ {
		fmt.Fprintf(&long, "{name: FLAG_%d, value: %d}, ", i, i)
	}
	long.WriteString("]")
	start := time.Now()
	scrubEnvNameValuePairs(long.String(), nil)
	// Linear: about 3s under -race with the whole suite running; the
	// quadratic scan this guards against took minutes on this input.
	if d := time.Since(start); d > 30*time.Second {
		t.Errorf("a %d-byte one-line flow list took %v", long.Len(), d)
	}
	for _, tc := range cases {
		var got []string
		if out := scrubEnvNameValuePairs(tc.in, func(v string) { got = append(got, v) }); out != tc.want {
			t.Errorf("scrubEnvNameValuePairs(%q)\n got %q\nwant %q", tc.in, out, tc.want)
		}
		if strings.Join(got, "\x00") != strings.Join(tc.tracked, "\x00") {
			t.Errorf("%q: tracked %q, want %q", tc.in, got, tc.tracked)
		}
	}
}

// A tool result's block env value with a note, a URL or another value after
// a comma is tracked as the value cut there, when the whole line does not
// read as one.
func TestSeenSecrets_ABlockEnvValueCutAtACommaIsTracked(t *testing.T) {
	for in, want := range map[string][]string{
		"- name: DB_PASSWORD\n  value: synthpass0001abcd, see https://app:synthurl0003@db.example/x\n": {"synthpass0001abcd"},
		"- name: API_TOKEN\n  value: synthtoken0001abcd, rotated weekly\n":                             {"synthtoken0001abcd"},
		// Another credential pair after the comma is read as its own.
		"- name: API_TOKEN\n  value: synthtoken0001abcd, password: synthpass0002wxyz\n": {"synthtoken0001abcd", "synthpass0002wxyz"},
		// With words after the second value too: it is read in its line
		// context, not as a line of its own that runs to the end.
		"- name: DB_PASSWORD\n  value: synthpass0001abcd, password: plumgravy7731kqzx is the old one\n": {"synthpass0001abcd", "plumgravy7731kqzx"},
		// A pair inside the value before its first cut, or with no cut, is
		// tracked too: under a name with a comment after it, and under an
		// ambiguous name, as when the line isn't read as an env value.
		"- name: DB_DSN # main db\n  value: Server=db;User Id=app;Password=plumgravy7731kqzx\n":   {"plumgravy7731kqzx"},
		"- name: DB_PASS\n  value: quietpasture; api_key=quietmeadow, token: synthtail0005ghij\n": {"quietmeadow", "synthtail0005ghij"},
		// A pair in a comment redacted with the value, or in a commented-out
		// value, is tracked as other rules would have tracked it.
		"- name: DB_PASSWORD\n  value: synthpass0001abcd # old password=plumgravy7731kqzx\n": {"synthpass0001abcd", "plumgravy7731kqzx"},
		"- name: DB_PASSWORD\n  value: # was password=quietmeadow99zzk\n":                    {"quietmeadow99zzk"},
		// A pair inside a quoted value is tracked too, in either quote form (#7372).
		"- name: DB_DSN # main db\n  value: \"Server=db;User Id=app;Password=plumgravy7731kqzx\"\n": {"plumgravy7731kqzx"},
		"- name: DB_DSN # main db\n  value: 'Server=db;User Id=app;Password=quietharbor4412wxyz'\n": {"quietharbor4412wxyz"},
	} {
		var s Seen
		s.CollectToolResult(terminalResult(t, in))
		for _, w := range want {
			if !s.Has(w) {
				t.Errorf("%q: %q not tracked; tracked %q", in, w, s.Values())
			}
		}
	}
}

// A plain word after an auth-scheme word in a table cell is prose, not a
// value to track: it stays tracked only when token-shaped.
func TestSeenSecrets_APlainWordAfterASchemeWordInATableIsNotTracked(t *testing.T) {
	var s Seen
	s.CollectToolResult(terminalResult(t, "| Key | Value |\n|---|---|\n| password | Basic authentication |\n"))
	if s.Has("authentication") {
		t.Errorf("tracked %q", s.Values())
	}
	answer := "The service uses Basic authentication, and authentication fails for user app."
	if got := Scrub(answer, &s); got != answer {
		t.Errorf("Scrub = %q, want it unchanged", got)
	}
	// A token-shaped value there is still tracked
	// (TestSeenSecrets_ATableValueAfterASchemeWordIsTrackedWithoutIt), and
	// so is a value that is not token-shaped but not prose either; a word
	// naming the scheme's own use is not.
	var plain Seen
	plain.CollectToolResult(terminalResult(t, "| Key | Value |\n|---|---|\n| password | Basic `quiet`pasture |\n| client_secret | Basic `quietharbor` |\n| api_token | Bearer `token` |\n"))
	for _, v := range []string{"quietpasture", "quietharbor"} {
		if !plain.Has(v) {
			t.Errorf("%q not tracked; tracked %q", v, plain.Values())
		}
	}
	if plain.Has("token") {
		t.Errorf("tracked the scheme's own word: %q", plain.Values())
	}
}

// A table's value cell is read as a value under a key is: an auth-scheme
// word stays, and a code-spanned value is bounded by its backticks unless
// only the whole cell reads as a value. Rows are split both with a pipe
// inside a code span as content and at every pipe, and both splits'
// spans are redacted, so backticks pairing across cells cannot move a value
// out from under its header.
func TestScrubInlineSecretsTableCellsSchemeCodeSpanAndPipes(t *testing.T) {
	cases := []struct{ in, want string }{
		// A short number or a placeholder after the span, under a strong key,
		// may be the rest of the value: the whole cell goes.
		{"| Key | Value |\n|---|---|\n| password | `admin` / 12345 |\n", "| Key | Value |\n|---|---|\n| password | `[redacted] |\n"},
		{"| Key | Value |\n|---|---|\n| password | `admin` <x> |\n", "| Key | Value |\n|---|---|\n| password | `[redacted] |\n"},
		// A code span whose content ends in a blank or a tab, at the cell's
		// end: no panic, and the value is redacted.
		{"| Key | Value |\n|---|---|\n| DB password | `synthtoken0001abcd ` |\n", "| Key | Value |\n|---|---|\n| DB password | `[redacted]` |\n"},
		{"| Key | Value |\n|---|---|\n| DB password | `synthtoken0001abcd\t` |\n", "| Key | Value |\n|---|---|\n| DB password | `[redacted]` |\n"},
		{"| Key | Value |\n|---|---|\n| api_token | Bearer `synthtoken0001abcd` |\n", "| Key | Value |\n|---|---|\n| api_token | Bearer `[redacted]` |\n"},
		{"| Key | Value |\n|---|---|\n| password | `quietpasture` (rotated) |\n", "| Key | Value |\n|---|---|\n| password | `[redacted]` (rotated) |\n"},
		// The every-pipe split also redacts a fragment, as before: fail
		// closed, the value itself gone either way.
		{"| User | Command | Password |\n|---|---|---|\n| app | `cat /etc/hosts | head` | quietpasture |\n", "| User | Command | Password |\n|---|---|---|\n| app | `cat /etc/hosts | [redacted] | [redacted] |\n"},
		{"| Key | Value | Notes |\n|---|---|---|\n| password | `synth|pass|0001` | rotated |\n", "| Key | Value | Notes |\n|---|---|---|\n| password | [redacted]` | rotated |\n"},
		// Backticks pairing across cells merge them under the code-aware
		// split; the every-pipe split still finds the value's column.
		{"| Note | Password | Extra |\n|---|---|---|\n| see `x | quietpasture | y` |\n", "| Note | Password | Extra |\n|---|---|---|\n| see `x | [redacted] | y` |\n"},
		// Two code spans in the cell: not the first alone, the whole cell.
		{"| Key | Value |\n|---|---|\n| password | `appuser` / `quietpasture0001` |\n", "| Key | Value |\n|---|---|\n| password | `[redacted]` |\n"},
		// A code span that does not read as a value, a value after it:
		// the whole cell is tested and redacted.
		{"| Key | Value |\n|---|---|\n| password | `none` quietpasture0001 |\n", "| Key | Value |\n|---|---|\n| password | `[redacted] |\n"},
		// A code-spanned value with punctuation and a note glued after it,
		// under a bare noun (a value must be token-shaped): the whole cell
		// does not read as a value, the span does.
		{"| Name | Token |\n|---|---|\n| ci | `abcd1234efgh5678wxyz`, rotated |\n", "| Name | Token |\n|---|---|\n| ci | `[redacted]`, rotated |\n"},
		// A code span holding only part of the value, text running on
		// after it: the whole cell is tested and redacted.
		{"| Key | Value |\n|---|---|\n| password | `sy`nthpass0001x |\n", "| Key | Value |\n|---|---|\n| password | `[redacted] |\n"},
		// An auth-scheme word, then a code span holding part of the value:
		// the scheme word stays out of the value, under a bare noun and
		// under a strong key alike.
		{"| Name | Token |\n|---|---|\n| ci | Bearer `sy`nthtoken0001abcd |\n", "| Name | Token |\n|---|---|\n| ci | Bearer `[redacted] |\n"},
		{"| Key | Value |\n|---|---|\n| api_token | Bearer `sy`nthtoken0001abcd |\n", "| Key | Value |\n|---|---|\n| api_token | Bearer `[redacted] |\n"},
		// One code span with text after it that may be a value (a
		// token-shaped word, or any word but a state word under a strong
		// key): the value runs to the cell's end.
		{"| Key | Value |\n|---|---|\n| password | `appuser` synthtoken0001abcd |\n", "| Key | Value |\n|---|---|\n| password | `[redacted] |\n"},
		{"| Key | Value |\n|---|---|\n| DB password | `synthtoken0001abcd` (was plumgravy7731kqzx) |\n", "| Key | Value |\n|---|---|\n| DB password | `[redacted] |\n"},
		{"| Key | Value |\n|---|---|\n| Admin password | `admin` / synthtoken0001abcd |\n", "| Key | Value |\n|---|---|\n| Admin password | `[redacted] |\n"},
		{"| Key | Value |\n|---|---|\n| password | `appuser` quietpasture |\n", "| Key | Value |\n|---|---|\n| password | `[redacted] |\n"},
	}
	for _, tc := range cases {
		if got := ScrubInline(tc.in); got != tc.want {
			t.Errorf("ScrubInline(%q)\n got %q\nwant %q", tc.in, got, tc.want)
		}
	}
}

// Overlapping spans merge to their union: a later span inside an earlier one
// never shortens it, so a table cell redacted under one row split is not cut
// back by a shorter span from the other split.
func TestMergeSpansKeepsTheWidestEnd(t *testing.T) {
	cases := []struct{ in, want [][2]int }{
		{[][2]int{{0, 10}, {2, 4}}, [][2]int{{0, 10}}},
		{[][2]int{{2, 4}, {0, 10}, {12, 14}}, [][2]int{{0, 10}, {12, 14}}},
		{[][2]int{{0, 4}, {3, 8}}, [][2]int{{0, 8}}},
		{[][2]int{{0, 4}, {4, 8}}, [][2]int{{0, 4}, {4, 8}}},
	}
	for _, c := range cases {
		if got := mergeSpans(append([][2]int(nil), c.in...)); !slices.Equal(got, c.want) {
			t.Errorf("mergeSpans(%v) = %v, want %v", c.in, got, c.want)
		}
	}
}
