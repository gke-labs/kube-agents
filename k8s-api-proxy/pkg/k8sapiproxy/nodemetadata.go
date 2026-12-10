package k8sapiproxy

import (
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"strings"

	"k8s.io/apiserver/pkg/endpoints/request"
)

// Config Connector's GKE cluster and node pool objects carry the node metadata a customer sets
// on the cluster's nodes, at spec.nodeConfig.metadata, a map of string to string. With
// Policy.RedactSecrets, a read of either kind comes back with each of those values replaced by
// redactedNodeMetadataValue and every key kept, and without the annotations that hold a copy of
// the object (kubectl's last-applied-configuration and the like). The rule is written once, in
// docs/designs/config-connector-node-metadata.md, and the broker's MCP relay cites it.
const (
	kccContainerGroup     = "container.cnrm.cloud.google.com"
	kccClustersResource   = "containerclusters"
	kccNodePoolsResource  = "containernodepools"
	kindContainerCluster  = "ContainerCluster"
	kindContainerNodePool = "ContainerNodePool"
	listKindSuffix        = "List"

	fieldSpec       = "spec"
	fieldNodeConfig = "nodeConfig"

	redactedNodeMetadataValue          = "[REDACTED]"
	redactedNodeMetadataAnnotationText = "true (node metadata values are redacted by kube-proxy)"

	nodeMetadataRedactionFailed = "kube-proxy refused the Config Connector response: %s"
)

// isKCCNodeMetadataResource reports whether info addresses a Config Connector GKE cluster or
// node pool, at any version, on any verb and subresource: each answers with the object.
func isKCCNodeMetadataResource(info *request.RequestInfo) bool {
	return info.IsResourceRequest && info.APIGroup == kccContainerGroup &&
		(info.Resource == kccClustersResource || info.Resource == kccNodePoolsResource)
}

type nodeMetadataRedaction struct {
	verb string
}

type nodeMetadataRedactionKey struct{}

// rewriteNodeMetadataRequest asks for a body the redaction can read: JSON, without a content
// encoding other than gzip. A Table or PartialObjectMetadata the caller asked for is JSON and
// kept; anything else becomes plain JSON, which a custom resource is served as anyway.
func rewriteNodeMetadataRequest(h http.Header, info *request.RequestInfo) *nodeMetadataRedaction {
	h.Del(headerAcceptEncoding)
	if callerSecretView(strings.Join(h.Values(headerAccept), ",")) == viewObject {
		h.Set(headerAccept, contentTypeJSON)
	}
	return &nodeMetadataRedaction{verb: info.Verb}
}

// redactNodeMetadataResponse redacts resp in place, or replaces it with a 502 Status (on a
// watch, ends it with an ERROR event) when it can't: a body that isn't JSON, an object of a
// kind this request doesn't return, or a nodeConfig.metadata that isn't a map.
func redactNodeMetadataResponse(resp *http.Response, plan *nodeMetadataRedaction, onRefuse func(error)) bool {
	return redactJSONResponse(resp, plan.verb, redactNodeMetadataObject, nodeMetadataRedactionFailed, onRefuse)
}

// redactNodeMetadataObject redacts obj by its kind.
func redactNodeMetadataObject(obj map[string]any) error {
	apiVersion, _ := obj[fieldAPIVersion].(string)
	kind, _ := obj[fieldKind].(string)
	group, _, _ := strings.Cut(apiVersion, "/")
	switch {
	case apiVersion == statusAPIVersion && kind == statusKind:
		return nil
	case group == kccContainerGroup && (kind == kindContainerCluster || kind == kindContainerNodePool):
		return redactKCCObject(obj)
	case group == kccContainerGroup && (kind == kindContainerCluster+listKindSuffix || kind == kindContainerNodePool+listKindSuffix):
		return eachItem(obj, redactKCCObject)
	case apiVersion == metaAPIVersion && kind == asPartial:
		stripObjectCopies(obj, nil)
		return nil
	case apiVersion == metaAPIVersion && kind == asPartialList:
		return eachItem(obj, func(item map[string]any) error {
			stripObjectCopies(item, nil)
			return nil
		})
	case apiVersion == metaAPIVersion && kind == asTable:
		return eachTableObject(obj, redactNodeMetadataObject)
	default:
		return fmt.Errorf("unexpected kind %q in %q", kind, apiVersion)
	}
}

// redactKCCObject replaces each value of spec.nodeConfig.metadata, keeping its keys, and
// redacts the annotations that copy them.
func redactKCCObject(obj map[string]any) error {
	var metadata map[string]any
	if spec, ok := obj[fieldSpec].(map[string]any); ok {
		if nodeConfig, ok := spec[fieldNodeConfig].(map[string]any); ok {
			switch m := nodeConfig[fieldMetadata].(type) {
			case nil:
			case map[string]any:
				metadata = m
			default:
				return errors.New("spec.nodeConfig.metadata is not a map")
			}
		} else if spec[fieldNodeConfig] != nil {
			return errors.New("spec.nodeConfig is not an object")
		}
	} else if obj[fieldSpec] != nil {
		return errors.New("spec is not an object")
	}
	// The values, read before they're replaced, so an annotation holding one is found.
	var values []string
	for _, value := range metadata {
		if s, ok := value.(string); ok && s != "" {
			values = append(values, s)
		}
	}
	redacted := stripObjectCopies(obj, values)
	for key := range metadata {
		metadata[key] = redactedNodeMetadataValue
		redacted = true
	}
	if redacted {
		markRedacted(obj, redactedNodeMetadataAnnotationText)
	}
	return nil
}

// stripObjectCopies removes the annotations that hold a copy of the object: kubectl's
// last-applied-configuration, and any other whose value is a JSON object with a spec, as other
// deploy tools record what they applied. Any other annotation that names nodeConfig, or holds
// one of values, keeps its key and has its value replaced. It reports whether it changed any.
func stripObjectCopies(obj map[string]any, values []string) bool {
	meta, _ := obj[fieldMetadata].(map[string]any)
	annotations, _ := meta[fieldAnnotations].(map[string]any)
	changed := false
	for key, value := range annotations {
		switch {
		case key == lastAppliedAnnotation || holdsObjectCopy(value):
			delete(annotations, key)
			changed = true
		case mentionsNodeMetadata(value, values):
			annotations[key] = redactedNodeMetadataValue
			changed = true
		}
	}
	if annotations != nil && len(annotations) == 0 {
		delete(meta, fieldAnnotations)
	}
	return changed
}

// mentionsNodeMetadata reports whether an annotation's value names nodeConfig, in any case, or
// holds one of values. A value that isn't a string is refused by the API server, so it's
// redacted as one that might.
func mentionsNodeMetadata(value any, values []string) bool {
	s, ok := value.(string)
	if !ok {
		return true
	}
	if strings.Contains(strings.ToLower(s), strings.ToLower(fieldNodeConfig)) {
		return true
	}
	for _, v := range values {
		if strings.Contains(s, v) {
			return true
		}
	}
	return false
}

func holdsObjectCopy(value any) bool {
	s, ok := value.(string)
	if !ok {
		return false
	}
	var copied map[string]any
	if json.Unmarshal([]byte(s), &copied) != nil {
		return false
	}
	_, hasSpec := copied[fieldSpec]
	return hasSpec
}

// markRedacted sets redactedAnnotation on obj, so a reader knows the values it sees aren't
// the stored ones.
func markRedacted(obj map[string]any, text string) {
	meta, _ := obj[fieldMetadata].(map[string]any)
	if meta == nil {
		meta = map[string]any{}
		obj[fieldMetadata] = meta
	}
	annotations, _ := meta[fieldAnnotations].(map[string]any)
	if annotations == nil {
		annotations = map[string]any{}
		meta[fieldAnnotations] = annotations
	}
	annotations[redactedAnnotation] = text
}

// eachTableObject runs fn on each row's embedded object, which the API server includes when
// the caller asked for includeObject=Object (or Metadata).
func eachTableObject(table map[string]any, fn func(map[string]any) error) error {
	raw, ok := table[fieldRows]
	if !ok || raw == nil {
		return nil
	}
	rows, ok := raw.([]any)
	if !ok {
		return errors.New("table rows are not an array")
	}
	for _, r := range rows {
		row, ok := r.(map[string]any)
		if !ok {
			return errors.New("a table row is not an object")
		}
		embedded, ok := row[fieldObject]
		if !ok || embedded == nil {
			continue
		}
		obj, ok := embedded.(map[string]any)
		if !ok {
			return errors.New("a table row's object is not an object")
		}
		if err := fn(obj); err != nil {
			return err
		}
	}
	return nil
}
