package k8sapiproxy

import (
	"errors"
	"fmt"
	"net/http"
	"strings"

	"k8s.io/apimachinery/pkg/util/sets"
	"k8s.io/apiserver/pkg/endpoints/request"
)

// Config Connector objects that hold Compute Engine instance metadata (the key/value metadata a
// customer sets on VMs, startup scripts included): GKE clusters and node pools at
// spec.nodeConfig.metadata, VM instances and templates, project and zone metadata, and the
// kinds that create VMs (Dataproc, Notebooks, TPU, VM Migration, Cluster Director, Vertex AI
// runtime templates). With Policy.RedactSecrets, a read of any of them comes back with each of
// those values replaced by redactedNodeMetadataValue and every key kept, and so are the values of
// its annotations but a short list of Config Connector settings. The rule is written once, in
// docs/designs/config-connector-node-metadata.md, and the broker's MCP relay and kubectl cite it.
const (
	fieldColumnDefinitions     = "columnDefinitions"
	fieldCells                 = "cells"
	fieldName                  = "name"
	fieldKey                   = "key"
	fieldValue                 = "value"
	initialEventsEndAnnotation = "k8s.io/initial-events-end"
	listKindSuffix             = "List"
	eachListItem               = "[]"

	redactedNodeMetadataValue          = "[REDACTED]"
	redactedNodeMetadataAnnotationText = "true (VM metadata values are redacted by kube-proxy)"

	nodeMetadataRedactionFailed = "kube-proxy refused the Config Connector response: %s"
)

// kccMetadataShape is how a path's value holds instance metadata.
type kccMetadataShape string

const (
	// kccShapeMap is a map of key to value: each value is replaced and each key kept.
	kccShapeMap kccMetadataShape = "map"
	// kccShapePairs is a list of {key, value} objects: each value is replaced and each key kept.
	kccShapePairs kccMetadataShape = "pairs"
	// kccShapeString is one string, a startup script: it is replaced whole.
	kccShapeString kccMetadataShape = "string"
	// kccShapeStrings is a list of strings, scripts the VMs run: each is replaced whole.
	kccShapeStrings kccMetadataShape = "strings"
)

// kccMetadataPath is where a kind holds instance metadata: fields from the object's root,
// separated by dots, where a field followed by "[]" is a list whose every item is stepped into.
type kccMetadataPath struct {
	path  string
	shape kccMetadataShape
}

// kccMetadataKind is one Config Connector kind that holds instance metadata.
type kccMetadataKind struct {
	group    string
	resource string
	kind     string
	paths    []kccMetadataPath
}

// kccMetadataKinds is every Config Connector kind whose schema holds instance metadata, with
// every path that holds it. testdata/kcc-instance-metadata.json records the review of the
// Config Connector CRDs this table was taken from, and TestKCCMetadataKindsMatchTheReviewedSweep
// holds the two equal; hack/kcc-instance-metadata-sweep.py says how to re-run the review on a
// newer Config Connector.
var kccMetadataKinds = []kccMetadataKind{
	{"container.cnrm.cloud.google.com", "containerclusters", "ContainerCluster", []kccMetadataPath{
		{"spec.nodeConfig.metadata", kccShapeMap}}},
	{"container.cnrm.cloud.google.com", "containernodepools", "ContainerNodePool", []kccMetadataPath{
		{"spec.nodeConfig.metadata", kccShapeMap}}},
	{"compute.cnrm.cloud.google.com", "computeinstances", "ComputeInstance", []kccMetadataPath{
		{"spec.metadata", kccShapePairs}, {"spec.metadataStartupScript", kccShapeString}}},
	{"compute.cnrm.cloud.google.com", "computeinstancetemplates", "ComputeInstanceTemplate", []kccMetadataPath{
		{"spec.metadata", kccShapePairs}, {"spec.metadataStartupScript", kccShapeString}}},
	{"compute.cnrm.cloud.google.com", "computeprojectmetadatas", "ComputeProjectMetadata", []kccMetadataPath{
		{"spec.metadata", kccShapeMap}}},
	{"compute.cnrm.cloud.google.com", "computeinstancesettings", "ComputeInstanceSetting", []kccMetadataPath{
		{"spec.metadata.items", kccShapeMap}}},
	{"compute.cnrm.cloud.google.com", "computeperinstanceconfigs", "ComputePerInstanceConfig", []kccMetadataPath{
		{"spec.preservedState.metadata", kccShapeMap}}},
	{"compute.cnrm.cloud.google.com", "computeregionperinstanceconfigs", "ComputeRegionPerInstanceConfig", []kccMetadataPath{
		{"spec.preservedState.metadata", kccShapeMap}}},
	{"dataproc.cnrm.cloud.google.com", "dataprocclusters", "DataprocCluster", []kccMetadataPath{
		{"spec.config.gceClusterConfig.metadata", kccShapeMap}}},
	{"dataproc.cnrm.cloud.google.com", "dataprocworkflowtemplates", "DataprocWorkflowTemplate", []kccMetadataPath{
		{"spec.placement.managedCluster.config.gceClusterConfig.metadata", kccShapeMap}}},
	{"notebooks.cnrm.cloud.google.com", "notebookinstances", "NotebookInstance", []kccMetadataPath{
		{"spec.metadata", kccShapeMap}}},
	{"notebooks.cnrm.cloud.google.com", "notebookinstancev2s", "NotebookInstanceV2", []kccMetadataPath{
		{"spec.gceSetup.metadata", kccShapeMap}}},
	{"notebooks.cnrm.cloud.google.com", "notebooksruntimes", "NotebooksRuntime", []kccMetadataPath{
		{"spec.virtualMachine.virtualMachineConfig.metadata", kccShapeMap}}},
	{"tpu.cnrm.cloud.google.com", "tpuvirtualmachines", "TPUVirtualMachine", []kccMetadataPath{
		{"spec.metadata", kccShapeMap}}},
	{"tpu.cnrm.cloud.google.com", "tpuqueuedresources", "TPUQueuedResource", []kccMetadataPath{
		{"spec.tpu.nodeSpec[].node.metadata", kccShapeMap}}},
	{"vmmigration.cnrm.cloud.google.com", "vmmigrationmigratingvms", "VMMigrationMigratingVM", []kccMetadataPath{
		{"spec.computeEngineTargetDefaults.metadata", kccShapeMap},
		{"status.observedState.recentCloneJobs[].computeEngineTargetDetails.metadata", kccShapeMap},
		{"status.observedState.recentCutoverJobs[].computeEngineTargetDetails.metadata", kccShapeMap}}},
	{"hypercomputecluster.cnrm.cloud.google.com", "hypercomputeclusterclusters", "HypercomputeClusterCluster", []kccMetadataPath{
		{"spec.orchestrator.slurm.loginNodes.startupScript", kccShapeString},
		{"spec.orchestrator.slurm.nodeSets[].computeInstance.startupScript", kccShapeString},
		{"spec.orchestrator.slurm.prologBashScripts", kccShapeStrings},
		{"spec.orchestrator.slurm.epilogBashScripts", kccShapeStrings}}},
	{"aiplatform.cnrm.cloud.google.com", "aiplatformnotebookruntimetemplates", "AIPlatformNotebookRuntimeTemplate", []kccMetadataPath{
		{"spec.softwareConfig.postStartupScriptConfig.postStartupScript", kccShapeString}}},
}

// kccMetadataByResource and kccMetadataByKind index kccMetadataKinds by "group/resource" and
// "group/Kind".
var kccMetadataByResource, kccMetadataByKind = indexKCCMetadataKinds(kccMetadataKinds)

func indexKCCMetadataKinds(kinds []kccMetadataKind) (map[string]*kccMetadataKind, map[string]*kccMetadataKind) {
	byResource := make(map[string]*kccMetadataKind, len(kinds))
	byKind := make(map[string]*kccMetadataKind, len(kinds))
	for i := range kinds {
		k := &kinds[i]
		byResource[k.group+"/"+k.resource] = k
		byKind[k.group+"/"+k.kind] = k
	}
	return byResource, byKind
}

// isKCCNodeMetadataResource reports whether info addresses one of kccMetadataKinds, at any
// version, on any verb and subresource: each answers with the object.
func isKCCNodeMetadataResource(info *request.RequestInfo) bool {
	_, ok := kccMetadataByResource[info.APIGroup+"/"+info.Resource]
	return info.IsResourceRequest && ok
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
// kind this request doesn't return, or a metadata path of the wrong type.
func redactNodeMetadataResponse(resp *http.Response, plan *nodeMetadataRedaction, onRefuse func(error)) bool {
	stream := &nodeMetadataStream{}
	return redactJSONResponse(resp, plan.verb, stream.redactInStream, nodeMetadataRedactionFailed, onRefuse)
}

// nodeMetadataStream redacts the objects of one response: the one object of a buffered body, or
// each event of a watch, in order. columnsJudged is whether a Table in it has had its column
// definitions judged, and columns how many there were; in a watch the API server sends them on
// the first event alone.
type nodeMetadataStream struct {
	columnsJudged bool
	columns       int
}

// redactNodeMetadataObject redacts obj by its kind, as a response of its own.
func redactNodeMetadataObject(obj map[string]any) error {
	return (&nodeMetadataStream{}).redactInStream(obj)
}

// redactInStream redacts obj by its kind, as the next object of the stream. A typed list's
// items are redacted as the list's kind, whether or not each names its own.
func (s *nodeMetadataStream) redactInStream(obj map[string]any) error {
	apiVersion, _ := obj[fieldAPIVersion].(string)
	kind, _ := obj[fieldKind].(string)
	group, _, _ := strings.Cut(apiVersion, "/")
	if apiVersion == statusAPIVersion && kind == statusKind {
		return nil
	}
	if k, ok := kccMetadataByKind[group+"/"+kind]; ok {
		return redactKCCObject(obj, k)
	}
	if itemKind, ok := strings.CutSuffix(kind, listKindSuffix); ok {
		if k, ok := kccMetadataByKind[group+"/"+itemKind]; ok {
			return eachItem(obj, func(item map[string]any) error { return redactKCCObject(item, k) })
		}
	}
	switch {
	case apiVersion == metaAPIVersion && kind == asPartial:
		return redactKCCObject(obj, nil)
	case apiVersion == metaAPIVersion && kind == asPartialList:
		return eachItem(obj, func(item map[string]any) error { return redactKCCObject(item, nil) })
	case apiVersion == metaAPIVersion && kind == asTable:
		if err := s.checkTable(obj); err != nil {
			return err
		}
		return eachTableObject(obj, redactNodeMetadataObject)
	default:
		return fmt.Errorf("unexpected kind %q in %q", kind, apiVersion)
	}
}

// redactKCCObject replaces the values at each of k's paths, keeping keys, and the values of the
// annotations redactAnnotations doesn't keep. A nil k (PartialObjectMetadata, which carries no
// spec or status) redacts the annotations alone.
func redactKCCObject(obj map[string]any, k *kccMetadataKind) error {
	redacted := redactAnnotations(obj)
	if k != nil {
		for _, p := range k.paths {
			replaced, err := redactKCCPath(obj, strings.Split(p.path, "."), p.shape, "")
			if err != nil {
				return err
			}
			redacted = redacted || replaced
		}
	}
	if redacted {
		markRedacted(obj, redactedNodeMetadataAnnotationText)
	}
	return nil
}

// redactKCCPath follows steps from node and replaces the values it reaches, by shape. A field
// that is absent or null holds nothing, and so does a null list item; any other field of the
// wrong type is refused. It reports whether it replaced any value.
func redactKCCPath(node map[string]any, steps []string, shape kccMetadataShape, at string) (bool, error) {
	field, each := strings.CutSuffix(steps[0], eachListItem)
	if at != "" {
		at += "."
	}
	at += field
	value := node[field]
	if value == nil {
		return false, nil
	}
	if len(steps) == 1 {
		return redactKCCValue(node, field, value, shape, at)
	}
	children := []any{value}
	if each {
		list, ok := value.([]any)
		if !ok {
			return false, fmt.Errorf("%s is not a list", at)
		}
		children, at = list, at+eachListItem
	}
	redacted := false
	for _, c := range children {
		if c == nil {
			continue
		}
		child, ok := c.(map[string]any)
		if !ok {
			return false, fmt.Errorf("%s is not an object", at)
		}
		replaced, err := redactKCCPath(child, steps[1:], shape, at)
		if err != nil {
			return false, err
		}
		redacted = redacted || replaced
	}
	return redacted, nil
}

// redactKCCValue replaces the metadata values of node[field], by shape.
func redactKCCValue(node map[string]any, field string, value any, shape kccMetadataShape, at string) (bool, error) {
	switch shape {
	case kccShapeMap:
		metadata, ok := value.(map[string]any)
		if !ok {
			return false, fmt.Errorf("%s is not a map", at)
		}
		for key := range metadata {
			metadata[key] = redactedNodeMetadataValue
		}
		return len(metadata) > 0, nil
	case kccShapePairs:
		items, ok := value.([]any)
		if !ok {
			return false, fmt.Errorf("%s is not a list", at)
		}
		redacted := false
		for _, it := range items {
			pair, ok := it.(map[string]any)
			if !ok {
				return false, fmt.Errorf("%s holds an item that is not an object", at)
			}
			for name := range pair {
				if name != fieldKey && name != fieldValue {
					// A field this doesn't know could hold the value another way.
					return false, fmt.Errorf("%s holds an item with the field %q", at, name)
				}
			}
			if _, ok := pair[fieldValue]; ok {
				pair[fieldValue] = redactedNodeMetadataValue
				redacted = true
			}
		}
		return redacted, nil
	case kccShapeString:
		if _, ok := value.(string); !ok {
			return false, fmt.Errorf("%s is not a string", at)
		}
		node[field] = redactedNodeMetadataValue
		return true, nil
	case kccShapeStrings:
		items, ok := value.([]any)
		if !ok {
			return false, fmt.Errorf("%s is not a list", at)
		}
		for i, it := range items {
			if _, ok := it.(string); !ok {
				return false, fmt.Errorf("%s holds an item that is not a string", at)
			}
			items[i] = redactedNodeMetadataValue
		}
		return len(items) > 0, nil
	default:
		return false, fmt.Errorf("%s has an unknown shape %q", at, shape)
	}
}

// kccTableColumns are the columns a Table of any of kccMetadataKinds may have: the API server's
// Name, and the CRDs' printer columns (the same on every one of them), none of which reads spec. A Table with any other column is refused, so
// a printer column added to the CRD later can't carry a value out in a cell.
var kccTableColumns = sets.New("Name", "Age", "Ready", "Status", "Status Age")

// checkTable refuses a Table whose columns aren't all kccTableColumns, whose rows or cells aren't
// arrays, or with a row that has more cells than columns. A Table with no column definitions passes only after an earlier
// Table of the same stream had its definitions judged: a watch's later events, whose rows follow
// the columns already sent, and are counted against them. A first Table, or the one Table of a
// buffered body, with none is refused, and definitions on a later event are judged again.
func (s *nodeMetadataStream) checkTable(table map[string]any) error {
	if raw := table[fieldColumnDefinitions]; raw != nil {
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
		s.columnsJudged, s.columns = true, len(columns)
	} else if !s.columnsJudged {
		return errors.New("table column definitions are missing")
	}
	rows, ok := table[fieldRows].([]any)
	if !ok && table[fieldRows] != nil {
		return errors.New("table rows are not an array")
	}
	for _, r := range rows {
		row, ok := r.(map[string]any)
		if !ok {
			return errors.New("a table row is not an object")
		}
		cells, ok := row[fieldCells].([]any)
		if !ok {
			return errors.New("a table row's cells are not an array")
		}
		if len(cells) > s.columns {
			// kubectl's printer drops such a cell, but it would still cross this proxy.
			return fmt.Errorf("a table row has %d cells for %d columns", len(cells), s.columns)
		}
	}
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
