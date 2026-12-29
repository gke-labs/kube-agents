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

package v1alpha1

import (
	"os"
	"regexp"
	"strings"
	"testing"

	"sigs.k8s.io/yaml"
)

// proxySchema returns spec.proxy's schema from the generated CRD, the file the
// API server enforces (crdPath, networkpolicy_pattern_test.go).
func proxySchema(t *testing.T) map[string]any {
	t.Helper()
	raw, err := os.ReadFile(crdPath)
	if err != nil {
		t.Fatal(err)
	}
	var crd map[string]any
	if err := yaml.Unmarshal(raw, &crd); err != nil {
		t.Fatal(err)
	}
	node := any(crd)
	for _, key := range []string{"spec", "versions"} {
		node = node.(map[string]any)[key]
	}
	node = node.([]any)[0]
	for _, key := range []string{"schema", "openAPIV3Schema", "properties", "spec", "properties", "proxy"} {
		next, ok := node.(map[string]any)[key]
		if !ok {
			t.Fatalf("the CRD has no %q on the way to spec.proxy", key)
		}
		node = next
	}
	return node.(map[string]any)
}

// TestProxyURLPatternAdmitsOnlyAHostAndPort holds what a proxy URL may be. It
// is written into pod specs as HTTP_PROXY, so a URL with credentials would
// put them where far more can read them than a Secret, and a path or a
// malformed port would reach every proxied container unchecked.
func TestProxyURLPatternAdmitsOnlyAHostAndPort(t *testing.T) {
	props := proxySchema(t)["properties"].(map[string]any)
	for _, field := range []string{"httpProxy", "httpsProxy"} {
		pattern, _ := props[field].(map[string]any)["pattern"].(string)
		if pattern == "" {
			t.Fatalf("spec.proxy.%s has no pattern in the CRD", field)
		}
		re := regexp.MustCompile(pattern)
		for _, ok := range []string{
			"http://proxy.corp.example:3128",
			"https://proxy.corp.example",
			"http://10.50.0.10:3128",
			"http://10.50.0.10:3128/",
			"http://[fd00::10]:3128",
			"http://p:8080",
			"http://proxy.corp.example.:3128",
		} {
			if !re.MatchString(ok) {
				t.Errorf("spec.proxy.%s refuses %q", field, ok)
			}
		}
		for _, bad := range []string{
			"",
			"proxy.corp.example:3128",
			"socks5://proxy.corp.example:1080",
			"http://user:pw@proxy.corp.example:3128",
			"http://user@proxy.corp.example:3128",
			"http://proxy.corp.example:3128/path",
			"http://proxy.corp.example:abc",
			"http://proxy.corp.example:123456",
			"http://:::",
			"http://:3128",
			"http://proxy.corp.example:3128?x=1",
			"http://proxy corp:3128",
			"http://-proxy:3128",
			"http://proxy.corp.example..:3128",
		} {
			if re.MatchString(bad) {
				t.Errorf("spec.proxy.%s admits %q", field, bad)
			}
		}
	}
}

// TestProxyNoProxyItemsAreSingleHosts holds that a noProxy item is one host:
// the operator joins the items with commas, so a comma inside one would add
// entries the list does not show, and a "$(VAR)" would be expanded by the
// kubelet from the container's environment.
func TestProxyNoProxyItemsAreSingleHosts(t *testing.T) {
	props := proxySchema(t)["properties"].(map[string]any)
	items := props["noProxy"].(map[string]any)["items"].(map[string]any)
	pattern, _ := items["pattern"].(string)
	if pattern == "" {
		t.Fatal("spec.proxy.noProxy items have no pattern in the CRD")
	}
	re := regexp.MustCompile(pattern)
	for _, ok := range []string{".corp.example", "host.example", "10.0.0.0/8", "10.1.2.3", "*.example", "[fd00::1]", "fd00::/8"} {
		if !re.MatchString(ok) {
			t.Errorf("spec.proxy.noProxy refuses %q", ok)
		}
	}
	for _, bad := range []string{"", "a,b", "a b", "$(SECRET_NAME)", "a;b", "a\nb"} {
		if re.MatchString(bad) {
			t.Errorf("spec.proxy.noProxy admits %q", bad)
		}
	}
}

// TestProxyNeedsAProxyURL holds the rule that refuses a spec.proxy naming no
// proxy: noProxy or egress alone would open egress to an address nothing is
// told to use.
func TestProxyNeedsAProxyURL(t *testing.T) {
	rules, _ := proxySchema(t)["x-kubernetes-validations"].([]any)
	for _, r := range rules {
		rule, _ := r.(map[string]any)["rule"].(string)
		if strings.Contains(rule, "has(self.httpProxy)") && strings.Contains(rule, "has(self.httpsProxy)") && strings.Contains(rule, "||") {
			return
		}
	}
	t.Errorf("spec.proxy has no rule requiring httpProxy or httpsProxy: %v", rules)
}

// TestProxyCABundleNeedsAnHTTPSProxy holds the rule that refuses a CA bundle
// on a spec.proxy with no httpsProxy: a proxy for plain HTTP re-signs nothing,
// and the bundle would still be trusted for every HTTPS request.
func TestProxyCABundleNeedsAnHTTPSProxy(t *testing.T) {
	schema := proxySchema(t)
	rules, _ := schema["x-kubernetes-validations"].([]any)
	found := false
	for _, r := range rules {
		rule, _ := r.(map[string]any)["rule"].(string)
		if strings.Contains(rule, "!has(self.caBundleRef)") && strings.Contains(rule, "has(self.httpsProxy)") && !strings.Contains(rule, "httpProxy") {
			found = true
		}
	}
	if !found {
		t.Errorf("spec.proxy has no rule requiring httpsProxy for caBundleRef: %v", rules)
	}
	props, _ := schema["properties"].(map[string]any)
	ref, _ := props["caBundleRef"].(map[string]any)
	required, _ := ref["required"].([]any)
	if len(required) != 1 || required[0] != "name" {
		t.Errorf("caBundleRef requires %v, want name", required)
	}
	refProps, _ := ref["properties"].(map[string]any)
	key, _ := refProps["key"].(map[string]any)
	if key["default"] != "ca.crt" {
		t.Errorf("caBundleRef.key defaults to %v, want ca.crt", key["default"])
	}
}

// TestProxyCloudAPIRelayOptInNeedsCABundle holds the rule that refuses
// trustCABundleForCloudAPIRelay: true when no caBundleRef is configured.
func TestProxyCloudAPIRelayOptInNeedsCABundle(t *testing.T) {
	schema := proxySchema(t)
	rules, _ := schema["x-kubernetes-validations"].([]any)
	found := false
	for _, r := range rules {
		rule, _ := r.(map[string]any)["rule"].(string)
		if strings.Contains(rule, "trustCABundleForCloudAPIRelay") && strings.Contains(rule, "has(self.caBundleRef)") {
			found = true
		}
	}
	if !found {
		t.Errorf("spec.proxy has no rule requiring caBundleRef for trustCABundleForCloudAPIRelay: %v", rules)
	}
	props, _ := schema["properties"].(map[string]any)
	field, _ := props["trustCABundleForCloudAPIRelay"].(map[string]any)
	if field["type"] != "boolean" {
		t.Errorf("trustCABundleForCloudAPIRelay type = %v, want boolean", field["type"])
	}
}
