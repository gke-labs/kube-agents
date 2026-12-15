package k8sapiproxy

import (
	"bytes"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"testing"

	"k8s.io/apiserver/pkg/endpoints/request"
)

// plantedNodeMetadata is the value every fixture's node metadata holds; no response may carry it.
const plantedNodeMetadata = "planted-node-metadata-value"

const containerClusterJSON = `{"apiVersion":"container.cnrm.cloud.google.com/v1beta1","kind":"ContainerCluster",
	"metadata":{"name":"c","namespace":"infra","annotations":{
		"kubectl.kubernetes.io/last-applied-configuration":"{\"spec\":{\"nodeConfig\":{\"metadata\":{\"startup-script\":\"planted-node-metadata-value\"}}}}",
		"kapp.k14s.io/original":"{\"kind\":\"ContainerCluster\",\"spec\":{\"nodeConfig\":{\"metadata\":{\"k\":\"planted-node-metadata-value\"}}}}",
		"cnrm.cloud.google.com/project-id":"p"}},
	"spec":{"location":"us-central1","nodeConfig":{"machineType":"e2-medium",
		"metadata":{"startup-script":"planted-node-metadata-value","disable-legacy-endpoints":"planted-node-metadata-value"}}},
	"status":{"endpoint":"10.0.0.1"}}`

const containerNodePoolJSON = `{"apiVersion":"container.cnrm.cloud.google.com/v1beta1","kind":"ContainerNodePool",
	"metadata":{"name":"np","namespace":"infra"},
	"spec":{"clusterRef":{"name":"c"},"nodeConfig":{"metadata":{"team-token":"planted-node-metadata-value"}}}}`

func assertNoNodeMetadata(t *testing.T, body []byte) {
	t.Helper()
	if bytes.Contains(body, []byte(plantedNodeMetadata)) {
		t.Errorf("a node metadata value survived: %s", body)
	}
}

func nodeMetadataOf(t *testing.T, obj map[string]any) map[string]any {
	t.Helper()
	spec, _ := obj["spec"].(map[string]any)
	nodeConfig, _ := spec["nodeConfig"].(map[string]any)
	metadata, ok := nodeConfig[fieldMetadata].(map[string]any)
	if !ok {
		t.Fatalf("no spec.nodeConfig.metadata in %v", obj)
	}
	return metadata
}

func redactedNodeMetadataJSON(t *testing.T, raw string) (map[string]any, error) {
	t.Helper()
	obj, err := parseJSONObject([]byte(raw))
	if err != nil {
		t.Fatal(err)
	}
	if err := redactNodeMetadataObject(obj); err != nil {
		return nil, err
	}
	out, _ := json.Marshal(obj)
	assertNoNodeMetadata(t, out)
	return obj, nil
}

func TestRedactNodeMetadataObject(t *testing.T) {
	t.Run("a cluster keeps its keys and loses its values", func(t *testing.T) {
		obj, err := redactedNodeMetadataJSON(t, containerClusterJSON)
		if err != nil {
			t.Fatal(err)
		}
		metadata := nodeMetadataOf(t, obj)
		if len(metadata) != 2 || metadata["startup-script"] != redactedNodeMetadataValue || metadata["disable-legacy-endpoints"] != redactedNodeMetadataValue {
			t.Errorf("metadata = %v", metadata)
		}
		annotations := obj[fieldMetadata].(map[string]any)[fieldAnnotations].(map[string]any)
		want := map[string]any{
			lastAppliedAnnotation:              redactedNodeMetadataValue,
			"kapp.k14s.io/original":            redactedNodeMetadataValue,
			"cnrm.cloud.google.com/project-id": "p",
			redactedAnnotation:                 redactedNodeMetadataAnnotationText,
		}
		if !reflect.DeepEqual(annotations, want) {
			t.Errorf("annotations = %v", annotations)
		}
		// Everything else is as it came.
		spec := obj["spec"].(map[string]any)
		if spec["location"] != "us-central1" || spec["nodeConfig"].(map[string]any)["machineType"] != "e2-medium" {
			t.Errorf("spec = %v", spec)
		}
	})

	t.Run("an annotation but a Config Connector setting keeps its key and loses its value", func(t *testing.T) {
		pool := `{"apiVersion":"container.cnrm.cloud.google.com/v1beta1","kind":"ContainerNodePool",
			"metadata":{"name":"np","annotations":{
				"example.com/escaped":"{\"k\":\"planted-node-metadata-value\\n\"}",
				"example.com/node-config":"node_config:\n  metadata:\n    k: planted-node-metadata-value\n",
				"cnrm.cloud.google.com/mutable-but-unreadable-fields":"{\"spec\":{\"nodeConfig\":{\"metadata\":{\"k\":\"planted-node-metadata-value\"}}}}",
				"cnrm.cloud.google.com/deletion-policy":"abandon"}},
			"spec":{"nodeConfig":{"metadata":{"k":"planted-node-metadata-value"}}}}`
		obj, err := redactedNodeMetadataJSON(t, pool)
		if err != nil {
			t.Fatal(err)
		}
		annotations := obj[fieldMetadata].(map[string]any)[fieldAnnotations].(map[string]any)
		for _, key := range []string{"example.com/escaped", "example.com/node-config", "cnrm.cloud.google.com/mutable-but-unreadable-fields"} {
			if annotations[key] != redactedNodeMetadataValue {
				t.Errorf("%s = %v", key, annotations[key])
			}
		}
		if annotations["cnrm.cloud.google.com/deletion-policy"] != "abandon" {
			t.Errorf("a Config Connector annotation changed: %v", annotations)
		}
	})

	t.Run("each item of a node pool list", func(t *testing.T) {
		list := `{"apiVersion":"container.cnrm.cloud.google.com/v1beta1","kind":"ContainerNodePoolList","items":[` +
			containerNodePoolJSON + `,` + containerNodePoolJSON + `]}`
		obj, err := redactedNodeMetadataJSON(t, list)
		if err != nil {
			t.Fatal(err)
		}
		for _, item := range obj[fieldItems].([]any) {
			if got := nodeMetadataOf(t, item.(map[string]any))["team-token"]; got != redactedNodeMetadataValue {
				t.Errorf("team-token = %v", got)
			}
		}
	})

	t.Run("a table row's embedded object", func(t *testing.T) {
		table := `{"apiVersion":"meta.k8s.io/v1","kind":"Table","columnDefinitions":[{"name":"Name"}],"rows":[
			{"cells":["c"],"object":` + containerClusterJSON + `},{"cells":["d"]}]}`
		if _, err := redactedNodeMetadataJSON(t, table); err != nil {
			t.Fatal(err)
		}
	})

	t.Run("a table with a column that isn't a printer column is refused", func(t *testing.T) {
		obj, err := parseJSONObject([]byte(`{"apiVersion":"meta.k8s.io/v1","kind":"Table",
			"columnDefinitions":[{"name":"Name"},{"name":"Age"},{"name":"Startup"}],"rows":[{"cells":["c","1d","planted-node-metadata-value"]}]}`))
		if err != nil {
			t.Fatal(err)
		}
		if err := redactNodeMetadataObject(obj); err == nil {
			t.Error("a table with an extra column was passed")
		}
	})

	t.Run("a watch-list bookmark keeps its marker", func(t *testing.T) {
		obj, err := redactedNodeMetadataJSON(t, `{"apiVersion":"container.cnrm.cloud.google.com/v1beta1","kind":"ContainerCluster",
			"metadata":{"resourceVersion":"7","annotations":{"k8s.io/initial-events-end":"true"}}}`)
		if err != nil {
			t.Fatal(err)
		}
		if got := obj[fieldMetadata].(map[string]any)[fieldAnnotations].(map[string]any)[initialEventsEndAnnotation]; got != "true" {
			t.Errorf("the bookmark marker became %v", got)
		}
	})

	t.Run("the bookmark marker with another value is redacted", func(t *testing.T) {
		obj, err := redactedNodeMetadataJSON(t, `{"apiVersion":"container.cnrm.cloud.google.com/v1beta1","kind":"ContainerCluster",
			"metadata":{"annotations":{"k8s.io/initial-events-end":"planted-node-metadata-value"}}}`)
		if err != nil {
			t.Fatal(err)
		}
		if got := obj[fieldMetadata].(map[string]any)[fieldAnnotations].(map[string]any)[initialEventsEndAnnotation]; got != redactedNodeMetadataValue {
			t.Errorf("the marker kept %v", got)
		}
	})

	t.Run("partial metadata loses its annotation values", func(t *testing.T) {
		partial := `{"apiVersion":"meta.k8s.io/v1","kind":"PartialObjectMetadataList","items":[{"apiVersion":"meta.k8s.io/v1","kind":"PartialObjectMetadata",
			"metadata":{"name":"c","annotations":{"kubectl.kubernetes.io/last-applied-configuration":"{\"spec\":{\"nodeConfig\":{\"metadata\":{\"k\":\"planted-node-metadata-value\"}}}}"}}}]}`
		if _, err := redactedNodeMetadataJSON(t, partial); err != nil {
			t.Fatal(err)
		}
	})

	t.Run("a single partial metadata object loses its annotation values", func(t *testing.T) {
		partial := `{"apiVersion":"meta.k8s.io/v1","kind":"PartialObjectMetadata",
			"metadata":{"name":"c","annotations":{"kubectl.kubernetes.io/last-applied-configuration":"{\"spec\":{\"metadataStartupScript\":\"planted-node-metadata-value\"}}"}}}`
		if _, err := redactedNodeMetadataJSON(t, partial); err != nil {
			t.Fatal(err)
		}
	})

	t.Run("an object without node metadata is unmarked", func(t *testing.T) {
		obj, err := redactedNodeMetadataJSON(t, `{"apiVersion":"container.cnrm.cloud.google.com/v1beta1","kind":"ContainerCluster","metadata":{"name":"c"},"spec":{"location":"x"}}`)
		if err != nil {
			t.Fatal(err)
		}
		if _, ok := obj[fieldMetadata].(map[string]any)[fieldAnnotations]; ok {
			t.Errorf("an object with nothing redacted was marked: %v", obj)
		}
	})

	for name, bad := range map[string]string{
		"another kind":             `{"apiVersion":"v1","kind":"ConfigMap","data":{"k":"planted-node-metadata-value"}}`,
		"another cnrm group":       `{"apiVersion":"sql.cnrm.cloud.google.com/v1beta1","kind":"ContainerCluster","spec":{}}`,
		"metadata not a map":       `{"apiVersion":"container.cnrm.cloud.google.com/v1beta1","kind":"ContainerCluster","spec":{"nodeConfig":{"metadata":"planted-node-metadata-value"}}}`,
		"nodeConfig not an object": `{"apiVersion":"container.cnrm.cloud.google.com/v1beta1","kind":"ContainerCluster","spec":{"nodeConfig":["planted-node-metadata-value"]}}`,
		"spec not an object":       `{"apiVersion":"container.cnrm.cloud.google.com/v1beta1","kind":"ContainerCluster","spec":"planted-node-metadata-value"}`,
	} {
		t.Run("refuses "+name, func(t *testing.T) {
			obj, err := parseJSONObject([]byte(bad))
			if err != nil {
				t.Fatal(err)
			}
			if err := redactNodeMetadataObject(obj); err == nil {
				t.Errorf("redacted rather than refused: %v", obj)
			}
		})
	}
}

func TestRedactNodeMetadataResponse(t *testing.T) {
	get := &nodeMetadataRedaction{verb: verbGet}

	t.Run("gzip", func(t *testing.T) {
		resp := jsonResponse(gzipped(t, containerClusterJSON), http.Header{headerContentEncoding: {encodingGzip}})
		var refused error
		if !redactNodeMetadataResponse(resp, get, func(err error) { refused = err }) || refused != nil {
			t.Fatalf("refused: %v", refused)
		}
		body, _ := io.ReadAll(resp.Body)
		assertNoNodeMetadata(t, body)
		if resp.Header.Get(headerContentEncoding) != "" {
			t.Error("the content encoding was left on a decoded body")
		}
	})

	t.Run("a body that is not JSON is replaced", func(t *testing.T) {
		resp := jsonResponse([]byte("spec:\n  nodeConfig:\n    metadata:\n      k: "+plantedNodeMetadata+"\n"), http.Header{headerContentType: {"application/yaml"}})
		var refused error
		if redactNodeMetadataResponse(resp, get, func(err error) { refused = err }) || refused == nil {
			t.Fatal("a YAML body was passed")
		}
		body, _ := io.ReadAll(resp.Body)
		assertNoNodeMetadata(t, body)
		if resp.StatusCode != http.StatusBadGateway || !strings.Contains(string(body), "Config Connector response") {
			t.Errorf("code %d: %s", resp.StatusCode, body)
		}
	})

	t.Run("a watch redacts each event and ends on one it can't", func(t *testing.T) {
		src := `{"type":"ADDED","object":` + oneLine(containerClusterJSON) + "}\n" +
			`{"type":"MODIFIED","object":` + oneLine(containerNodePoolJSON) + "}\n" +
			`{"type":"ADDED","object":{"apiVersion":"v1","kind":"ConfigMap","data":{"k":"planted-node-metadata-value"}}}` + "\n" +
			`{"type":"ADDED","object":` + oneLine(containerClusterJSON) + "}\n"
		resp := jsonResponse([]byte(src), nil)
		var refused error
		redactNodeMetadataResponse(resp, &nodeMetadataRedaction{verb: verbWatch}, func(err error) { refused = err })
		body, _ := io.ReadAll(resp.Body)
		assertNoNodeMetadata(t, body)
		var types []string
		dec := json.NewDecoder(bytes.NewReader(body))
		for dec.More() {
			var e map[string]any
			if err := dec.Decode(&e); err != nil {
				t.Fatalf("not a watch stream: %v: %s", err, body)
			}
			types = append(types, e[fieldType].(string))
		}
		if strings.Join(types, ",") != "ADDED,MODIFIED,"+watchEventError || refused == nil {
			t.Errorf("events %v, refused %v", types, refused)
		}
	})

	t.Run("a table watch sends its columns once and runs past its second change", func(t *testing.T) {
		row := func(rv string) string {
			return `{"cells":["c","1d","True","UpToDate","1d"],"object":` +
				strings.Replace(oneLine(containerClusterJSON), `"metadata":{`, `"metadata":{"resourceVersion":"`+rv+`",`, 1) + `}`
		}
		first := `{"apiVersion":"meta.k8s.io/v1","kind":"Table","columnDefinitions":[{"name":"Name"},{"name":"Age"},{"name":"Ready"},{"name":"Status"},{"name":"Status Age"}],"rows":[` + row("1") + `]}`
		later := func(rv string) string {
			return `{"apiVersion":"meta.k8s.io/v1","kind":"Table","columnDefinitions":null,"rows":[` + row(rv) + `]}`
		}
		src := `{"type":"ADDED","object":` + first + "}\n" +
			`{"type":"MODIFIED","object":` + later("2") + "}\n" +
			`{"type":"MODIFIED","object":` + later("3") + "}\n"
		resp := jsonResponse([]byte(src), nil)
		var refused error
		redactNodeMetadataResponse(resp, &nodeMetadataRedaction{verb: verbWatch}, func(err error) { refused = err })
		body, _ := io.ReadAll(resp.Body)
		assertNoNodeMetadata(t, body)
		if n := strings.Count(string(body), `"type":"MODIFIED"`); n != 2 || refused != nil || strings.Contains(string(body), watchEventError) {
			t.Errorf("MODIFIED events %d, refused %v: %s", n, refused, body)
		}
	})

	t.Run("a table with no column definitions before any were judged is refused", func(t *testing.T) {
		for _, columns := range []string{`"columnDefinitions":null,`, ``} {
			obj, err := parseJSONObject([]byte(`{"apiVersion":"meta.k8s.io/v1","kind":"Table",` + columns + `"rows":[{"cells":["c","planted-node-metadata-value"]}]}`))
			if err != nil {
				t.Fatal(err)
			}
			if err := redactNodeMetadataObject(obj); err == nil {
				t.Errorf("a buffered table with %q passed", columns)
			}
		}
		first := `{"apiVersion":"meta.k8s.io/v1","kind":"Table","columnDefinitions":null,"rows":[{"cells":["c","planted-node-metadata-value"]}]}`
		resp := jsonResponse([]byte(`{"type":"ADDED","object":`+first+"}\n"), nil)
		var refused error
		redactNodeMetadataResponse(resp, &nodeMetadataRedaction{verb: verbWatch}, func(err error) { refused = err })
		body, _ := io.ReadAll(resp.Body)
		if refused == nil || strings.Contains(string(body), "planted-node-metadata-value") {
			t.Errorf("a watch whose first table has no columns: refused %v: %s", refused, body)
		}
	})

	t.Run("a later event's column definitions are judged again", func(t *testing.T) {
		good := `{"apiVersion":"meta.k8s.io/v1","kind":"Table","columnDefinitions":[{"name":"Name"}],"rows":[{"cells":["c"]}]}`
		// One column, one cell: only the column rule can refuse it, not the cell count.
		bad := `{"apiVersion":"meta.k8s.io/v1","kind":"Table","columnDefinitions":[{"name":"Startup"}],"rows":[{"cells":["planted-node-metadata-value"]}]}`
		resp := jsonResponse([]byte(`{"type":"ADDED","object":`+good+"}\n"+`{"type":"MODIFIED","object":`+bad+"}\n"), nil)
		var refused error
		redactNodeMetadataResponse(resp, &nodeMetadataRedaction{verb: verbWatch}, func(err error) { refused = err })
		body, _ := io.ReadAll(resp.Body)
		if refused == nil || strings.Contains(string(body), "planted-node-metadata-value") {
			t.Errorf("refused %v: %s", refused, body)
		}
	})

	t.Run("column definitions that aren't an array are refused", func(t *testing.T) {
		for _, columns := range []string{`{"name":"Name"}`, `"Name"`, `7`} {
			obj, err := parseJSONObject([]byte(`{"apiVersion":"meta.k8s.io/v1","kind":"Table","columnDefinitions":` + columns + `,"rows":[{"cells":["c"]}]}`))
			if err != nil {
				t.Fatal(err)
			}
			if err := redactNodeMetadataObject(obj); err == nil {
				t.Errorf("columnDefinitions %s passed", columns)
			}
		}
	})
}

func TestRewriteNodeMetadataRequest(t *testing.T) {
	info := mustRequestInfo(t, http.MethodGet, "/apis/container.cnrm.cloud.google.com/v1beta1/namespaces/infra/containerclusters/c")
	for accept, want := range map[string]string{
		"application/yaml":                    contentTypeJSON,
		"application/vnd.kubernetes.protobuf": contentTypeJSON,
		"":                                    contentTypeJSON,
		acceptTable + ",application/json":     acceptTable,
		acceptPartial:                         acceptPartial,
		"application/vnd.kubernetes.protobuf;as=PartialObjectMetadata;g=meta.k8s.io;v=v1": acceptPartial,
		"application/vnd.kubernetes.protobuf;as=Table;g=meta.k8s.io;v=v1":                 acceptTable,
	} {
		h := http.Header{headerAcceptEncoding: {encodingGzip}}
		if accept != "" {
			h.Set(headerAccept, accept)
		}
		rewriteNodeMetadataRequest(h, info)
		if got := h.Get(headerAccept); got != want {
			t.Errorf("Accept %q became %q, want %q", accept, got, want)
		}
		if h.Get(headerAcceptEncoding) != "" {
			t.Error("Accept-Encoding was kept")
		}
	} // A list, or a deletecollection's answer, in the metadata-only view asks for the list form.
	for _, method := range []string{http.MethodGet, http.MethodDelete} {
		collection := mustRequestInfo(t, method, "/apis/compute.cnrm.cloud.google.com/v1beta1/namespaces/infra/computeinstances")
		h := http.Header{headerAccept: {acceptPartial}}
		rewriteNodeMetadataRequest(h, collection)
		if got := h.Get(headerAccept); got != acceptPartialLst {
			t.Errorf("%s %s: Accept became %q, want %q", method, collection.Verb, got, acceptPartialLst)
		}
	}
}

func TestHandlerRedactsConfigConnectorNodeMetadata(t *testing.T) {
	const clusterPath = "/clusters/in-cluster/apis/container.cnrm.cloud.google.com/v1beta1/namespaces/infra/containerclusters/c"
	const poolsPath = "/clusters/in-cluster/apis/container.cnrm.cloud.google.com/v1beta1/containernodepools"

	t.Run("a cluster get and a node pool list", func(t *testing.T) {
		for path, body := range map[string]string{
			clusterPath: containerClusterJSON,
			poolsPath:   `{"apiVersion":"container.cnrm.cloud.google.com/v1beta1","kind":"ContainerNodePoolList","items":[` + containerNodePoolJSON + `]}`,
		} {
			upstream := &recordingTransport{response: func(*http.Request) *http.Response { return jsonResponse([]byte(body), nil) }}
			h, _ := newTestHandler(t, Config{Upstream: upstream})
			req := httptest.NewRequest(http.MethodGet, path, nil)
			req.Header.Set(headerAccept, "application/yaml")
			rec := serve(h, req)
			if rec.Code != http.StatusOK {
				t.Fatalf("%s: code = %d: %s", path, rec.Code, rec.Body.String())
			}
			assertNoNodeMetadata(t, rec.Body.Bytes())
			if !strings.Contains(rec.Body.String(), redactedNodeMetadataValue) {
				t.Errorf("%s: no redacted value: %s", path, rec.Body.String())
			}
			if got := upstream.req.Header.Get(headerAccept); got != contentTypeJSON {
				t.Errorf("%s: upstream Accept = %q", path, got)
			}
		}
	})

	t.Run("the status subresource", func(t *testing.T) {
		upstream := &recordingTransport{response: func(*http.Request) *http.Response { return jsonResponse([]byte(containerClusterJSON), nil) }}
		h, _ := newTestHandler(t, Config{Upstream: upstream})
		rec := serve(h, httptest.NewRequest(http.MethodGet, clusterPath+"/status", nil))
		assertNoNodeMetadata(t, rec.Body.Bytes())
	})

	// Update and patch are refused before the API server (policy.go). A delete, dry run or not,
	// answers with the stored object.
	for _, method := range []string{http.MethodPatch, http.MethodPut, http.MethodDelete} {
		t.Run(method, func(t *testing.T) {
			called := false
			upstream := &recordingTransport{response: func(*http.Request) *http.Response {
				called = true
				return jsonResponse([]byte(containerClusterJSON), nil)
			}}
			h, _ := newTestHandler(t, Config{Upstream: upstream, Policy: Policy{Mode: ModeReadWrite, RedactSecrets: true}})
			req := httptest.NewRequest(method, clusterPath+"?dryRun=All", strings.NewReader(`{}`))
			req.Header.Set(headerContentType, "application/json-patch+json")
			rec := serve(h, req)
			assertNoNodeMetadata(t, rec.Body.Bytes())
			want, wantCalled := http.StatusForbidden, false
			if method == http.MethodDelete {
				want, wantCalled = http.StatusOK, true
			}
			if rec.Code != want || called != wantCalled {
				t.Errorf("code %d, upstream called %v: %s", rec.Code, called, rec.Body.String())
			}
		})
	}

	t.Run("a watch", func(t *testing.T) {
		events := `{"type":"ADDED","object":` + oneLine(containerClusterJSON) + "}\n" +
			`{"type":"MODIFIED","object":` + oneLine(containerClusterJSON) + "}\n"
		upstream := &recordingTransport{response: func(*http.Request) *http.Response { return jsonResponse([]byte(events), nil) }}
		h, _ := newTestHandler(t, Config{Upstream: upstream})
		rec := serve(h, httptest.NewRequest(http.MethodGet, poolsPath+"?watch=true", nil))
		assertNoNodeMetadata(t, rec.Body.Bytes())
		if strings.Count(rec.Body.String(), redactedNodeMetadataValue) < 2 {
			t.Errorf("code %d: %s", rec.Code, rec.Body.String())
		}
	})

	t.Run("a table and a metadata-only list keep the view asked for", func(t *testing.T) {
		for accept, body := range map[string]string{
			acceptTable: `{"apiVersion":"meta.k8s.io/v1","kind":"Table","columnDefinitions":[{"name":"Name"},{"name":"Age"}],
				"rows":[{"cells":["c","1d"],"object":` + containerClusterJSON + `}]}`,
			acceptPartialLst: `{"apiVersion":"meta.k8s.io/v1","kind":"PartialObjectMetadataList","items":[{"apiVersion":"meta.k8s.io/v1","kind":"PartialObjectMetadata",
				"metadata":{"name":"c","annotations":{"kubectl.kubernetes.io/last-applied-configuration":"planted-node-metadata-value"}}}]}`,
		} {
			upstream := &recordingTransport{response: func(*http.Request) *http.Response { return jsonResponse([]byte(body), nil) }}
			h, _ := newTestHandler(t, Config{Upstream: upstream})
			req := httptest.NewRequest(http.MethodGet, poolsPath, nil)
			req.Header.Set(headerAccept, accept)
			rec := serve(h, req)
			assertNoNodeMetadata(t, rec.Body.Bytes())
			if rec.Code != http.StatusOK || upstream.req.Header.Get(headerAccept) != accept {
				t.Errorf("%s: code %d, upstream Accept %q", accept, rec.Code, upstream.req.Header.Get(headerAccept))
			}
		}
	})

	t.Run("a cache hit is the redacted body", func(t *testing.T) {
		upstream := &recordingTransport{response: func(*http.Request) *http.Response { return jsonResponse([]byte(containerClusterJSON), nil) }}
		h, _ := newTestHandler(t, Config{Upstream: upstream, Cache: &CacheConfig{DefaultResourceTTL: testPartitionTTL}})
		for _, want := range []string{cacheStatusMiss, cacheStatusHit} {
			rec := serve(h, httptest.NewRequest(http.MethodGet, clusterPath, nil))
			assertNoNodeMetadata(t, rec.Body.Bytes())
			if rec.Code != http.StatusOK || rec.Header().Get(headerCacheStatus) != want {
				t.Fatalf("code %d, Cache-Status %q, want %q", rec.Code, rec.Header().Get(headerCacheStatus), want)
			}
		}
	})

	t.Run("without RedactSecrets nothing changes", func(t *testing.T) {
		upstream := &recordingTransport{response: func(*http.Request) *http.Response { return jsonResponse([]byte(containerClusterJSON), nil) }}
		h, _ := newTestHandler(t, Config{Upstream: upstream, Policy: Policy{Mode: ModeReadOnly}})
		rec := serve(h, httptest.NewRequest(http.MethodGet, clusterPath, nil))
		if !strings.Contains(rec.Body.String(), plantedNodeMetadata) {
			t.Errorf("the response changed without RedactSecrets: %s", rec.Body.String())
		}
	})

	t.Run("another Config Connector kind is untouched", func(t *testing.T) {
		body := `{"apiVersion":"sql.cnrm.cloud.google.com/v1beta1","kind":"SQLInstance","spec":{"settings":{"tier":"x"}}}`
		upstream := &recordingTransport{response: func(*http.Request) *http.Response { return jsonResponse([]byte(body), nil) }}
		h, _ := newTestHandler(t, Config{Upstream: upstream})
		req := httptest.NewRequest(http.MethodGet, "/clusters/in-cluster/apis/sql.cnrm.cloud.google.com/v1beta1/namespaces/infra/sqlinstances/s", nil)
		req.Header.Set(headerAccept, "application/yaml")
		rec := serve(h, req)
		if rec.Code != http.StatusOK || upstream.req.Header.Get(headerAccept) != "application/yaml" {
			t.Errorf("another kind was rewritten: code %d, Accept %q", rec.Code, upstream.req.Header.Get(headerAccept))
		}
	})
}

func mustRequestInfo(t *testing.T, method, target string) *request.RequestInfo {
	t.Helper()
	info, err := NewRequestInfoFactory().NewRequestInfo(httptest.NewRequest(method, target, nil))
	if err != nil {
		t.Fatal(err)
	}
	return info
}
