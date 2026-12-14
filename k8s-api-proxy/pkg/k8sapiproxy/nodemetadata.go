package k8sapiproxy

import (
	"errors"
	"fmt"
	"net/http"
	"strings"

	"k8s.io/apimachinery/pkg/util/sets"
	"k8s.io/apiserver/pkg/endpoints/request"
)

// Config Connector's GKE cluster and node pool objects carry the node metadata a customer sets
// on the cluster's nodes, at spec.nodeConfig.metadata, a map of string to string. With
// Policy.RedactSecrets, a read of either kind comes back with each of those values replaced by
// redactedNodeMetadataValue and every key kept, and so are the values of its annotations but a
// short list of Config Connector settings. The rule is written once, in
// docs/designs/config-connector-node-metadata.md, and the broker's MCP relay cites it.
const (
	kccContainerGroup     = "container.cnrm.cloud.google.com"
	kccClustersResource   = "containerclusters"
	kccNodePoolsResource  = "containernodepools"
	kindContainerCluster  = "ContainerCluster"
	kindContainerNodePool = "ContainerNodePool"

	fieldColumnDefinitions     = "columnDefinitions"
	fieldName                  = "name"
	initialEventsEndAnnotation = "k8s.io/initial-events-end"
	listKindSuffix             = "List"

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

// rewriteNodeMetadataRequest asks for a body the redaction can read: JSON, with no content
// encoding. The caller keeps the view it asked for (a Table, PartialObjectMetadata or the
// object itself), in its JSON form whatever form the caller named; a custom resource is served
// as JSON anyway.
func rewriteNodeMetadataRequest(h http.Header, info *request.RequestInfo) *nodeMetadataRedaction {
	h.Del(headerAcceptEncoding)
	switch callerSecretView(strings.Join(h.Values(headerAccept), ",")) {
	case viewTable:
		h.Set(headerAccept, acceptTable)
	case viewPartial:
		if info.Verb == verbList || info.Verb == verbDeleteCollection {
			h.Set(headerAccept, acceptPartialLst)
		} else {
			h.Set(headerAccept, acceptPartial)
		}
	default:
		h.Set(headerAccept, contentTypeJSON)
	}
	return &nodeMetadataRedaction{verb: info.Verb}
}

// redactNodeMetadataResponse redacts resp in place, or replaces it with a 502 Status (on a
// watch, ends it with an ERROR event) when it can't: a body that isn't JSON, an object of a
// kind this request doesn't return, or a nodeConfig.metadata that isn't a map.
func redactNodeMetadataResponse(resp *http.Response, plan *nodeMetadataRedaction, onRefuse func(error)) bool {
	stream := &nodeMetadataStream{}
	return redactJSONResponse(resp, plan.verb, stream.redactInStream, nodeMetadataRedactionFailed, onRefuse)
}

// nodeMetadataStream redacts the objects of one response: the one object of a buffered body, or
// each event of a watch, in order. columnsJudged is whether a Table in it has had its column
// definitions judged; in a watch the API server sends them on the first event alone.
type nodeMetadataStream struct {
	columnsJudged bool
}

// redactNodeMetadataObject redacts obj by its kind, as a response of its own.
func redactNodeMetadataObject(obj map[string]any) error {
	return (&nodeMetadataStream{}).redactInStream(obj)
}

// redactInStream redacts obj by its kind, as the next object of the stream.
func (s *nodeMetadataStream) redactInStream(obj map[string]any) error {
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
		return redactKCCObject(obj)
	case apiVersion == metaAPIVersion && kind == asPartialList:
		return eachItem(obj, redactKCCObject)
	case apiVersion == metaAPIVersion && kind == asTable:
		if err := s.checkTableColumns(obj); err != nil {
			return err
		}
		return eachTableObject(obj, redactNodeMetadataObject)
	default:
		return fmt.Errorf("unexpected kind %q in %q", kind, apiVersion)
	}
}

// redactKCCObject replaces each value of spec.nodeConfig.metadata, keeping its keys, and the
// values of the annotations redactAnnotations doesn't keep.
func redactKCCObject(obj map[string]any) error {
	redacted := redactAnnotations(obj)
	if spec, ok := obj[fieldSpec].(map[string]any); ok {
		if nodeConfig, ok := spec[fieldNodeConfig].(map[string]any); ok {
			switch metadata := nodeConfig[fieldMetadata].(type) {
			case nil:
			case map[string]any:
				for key := range metadata {
					metadata[key] = redactedNodeMetadataValue
					redacted = true
				}
			default:
				return errors.New("spec.nodeConfig.metadata is not a map")
			}
		} else if spec[fieldNodeConfig] != nil {
			return errors.New("spec.nodeConfig is not an object")
		}
	} else if obj[fieldSpec] != nil {
		return errors.New("spec is not an object")
	}
	if redacted {
		markRedacted(obj, redactedNodeMetadataAnnotationText)
	}
	return nil
}

// kccTableColumns are the columns a Table of either kind may have: the API server's Name, and the
// CRDs' printer columns, none of which reads spec. A Table with any other column is refused, so
// a printer column added to the CRD later can't carry a value out in a cell.
var kccTableColumns = sets.New("Name", "Age", "Ready", "Status", "Status Age")

// checkTableColumns refuses a Table whose columns aren't all kccTableColumns. A Table with no
// column definitions passes only after an earlier Table of the same stream had its definitions
// judged: a watch's later events, whose rows follow the columns already sent. A first Table, or
// the one Table of a buffered body, with none is refused, and definitions on a later event are
// judged again.
func (s *nodeMetadataStream) checkTableColumns(table map[string]any) error {
	raw := table[fieldColumnDefinitions]
	if raw == nil {
		if s.columnsJudged {
			return nil
		}
		return errors.New("table column definitions are missing")
	}
	columns, ok := raw.([]any)
	if !ok {
		return errors.New("table column definitions are not an array")
	}
	for _, c := range columns {
		column, _ := c.(map[string]any)
		name, _ := column[fieldName].(string)
		if !kccTableColumns.Has(name) {
			return fmt.Errorf("unexpected table column %q", name)
		}
	}
	s.columnsJudged = true
	return nil
}

// kccSettingAnnotations are the Config Connector annotations whose values a read keeps: settings
// Config Connector reads, each a short identifier or keyword. Others under its prefix aren't
// kept; mutable-but-unreadable-fields, for one, holds spec values.
var kccSettingAnnotations = sets.New(
	"cnrm.cloud.google.com/project-id",
	"cnrm.cloud.google.com/folder-id",
	"cnrm.cloud.google.com/organization-id",
	"cnrm.cloud.google.com/deletion-policy",
	"cnrm.cloud.google.com/state-into-spec",
	"cnrm.cloud.google.com/management-conflict-prevention-policy",
	"cnrm.cloud.google.com/reconcile-interval-in-seconds",
	"cnrm.cloud.google.com/remove-default-node-pool",
)

// redactAnnotations replaces the value of every annotation but kccSettingAnnotations, keeping
// its key. Any annotation can hold a copy of the object, in a form no check can be sure to spot
// (kubectl's last-applied-configuration, another deploy tool's record, a value escaped or
// encoded), and the response may carry no spec to compare it with. It reports whether it
// replaced any.
func redactAnnotations(obj map[string]any) bool {
	meta, _ := obj[fieldMetadata].(map[string]any)
	annotations, _ := meta[fieldAnnotations].(map[string]any)
	redacted := false
	for key, value := range annotations {
		// The API server marks a watch-list bookmark with initial-events-end "true", and a
		// client reads it to know its initial list is complete; any other value is redacted.
		if key == initialEventsEndAnnotation && value == "true" {
			continue
		}
		if !kccSettingAnnotations.Has(key) {
			annotations[key] = redactedNodeMetadataValue
			redacted = true
		}
	}
	return redacted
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
