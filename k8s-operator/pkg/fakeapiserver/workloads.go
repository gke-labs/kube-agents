// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package fakeapiserver

import (
	"fmt"
	"math"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	autoscalingv2 "k8s.io/api/autoscaling/v2"
	batchv1 "k8s.io/api/batch/v1"
	corev1 "k8s.io/api/core/v1"
	policyv1 "k8s.io/api/policy/v1"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/util/intstr"
)

const (
	workloadAgeStep = 5 * time.Minute

	hashKindNamespace      = "namespace"
	hashKindService        = "service"
	hashKindDeployment     = "deployment"
	hashKindReplicaSetItem = "replicaset-item"
	hashKindStatefulSet    = "statefulset"
	hashKindDaemonSet      = "daemonset"
	hashKindJob            = "job"
	hashKindCronJob        = "cronjob"
	hashKindHPA            = "hpa"
	hashKindPDB            = "pdb"
	hashKindResourceQuota  = "resourcequota"
	hashKindSecret         = "secret"

	serviceNameFormat       = "svc-%05d"
	deploymentNameFormat    = "deploy-%05d"
	replicaSetNameFormat    = "rs-%05d"
	statefulSetNameFormat   = "sts-%05d"
	daemonSetNameFormat     = "ds-%05d"
	jobNameFormat           = "job-%05d"
	cronJobNameFormat       = "cj-%05d"
	hpaNameFormat           = "hpa-%05d"
	pdbNameFormat           = "pdb-%05d"
	resourceQuotaNameFormat = "quota-%05d"
	secretNameFormat        = "secret-%05d"
	secretDataKey           = "value"
	clusterIPFormat         = "10.96.%d.%d"
	cronScheduleDefault     = "*/5 * * * *"
	defaultReplicas         = int32(2)
	hpaMinReplicas          = int32(2)
	hpaMaxReplicas          = int32(10)
	hpaTargetCPUUtil        = int32(80)
	pdbMinAvailable         = int32(1)
	quotaCPULimit           = "64"
	quotaMemoryLimit        = "128Gi"
	quotaPodsLimit          = "200"
	servicePort             = int32(80)
	deploymentKindName      = "Deployment"
	httpPortName            = "http"
	capabilityDropAll       = "ALL"
	namespaceMetadataLabel  = "kubernetes.io/metadata.name"
)

func (g *Generator) workloadPodTemplate(appName string, i int) corev1.PodTemplateSpec {
	nonRoot := true
	noEscalation := false
	return corev1.PodTemplateSpec{
		ObjectMeta: metav1.ObjectMeta{
			Labels: map[string]string{labelApp: appName},
		},
		Spec: corev1.PodSpec{
			ServiceAccountName: serviceAccountName,
			Containers: []corev1.Container{{
				Name:            containerName,
				Image:           g.image(i),
				ImagePullPolicy: corev1.PullIfNotPresent,
				Ports:           []corev1.ContainerPort{{Name: httpPortName, ContainerPort: podPort, Protocol: corev1.ProtocolTCP}},
				Resources: corev1.ResourceRequirements{
					Requests: corev1.ResourceList{
						corev1.ResourceCPU:    resource.MustParse(podCPURequest),
						corev1.ResourceMemory: resource.MustParse(podMemoryRequest),
					},
					Limits: corev1.ResourceList{
						corev1.ResourceCPU:    resource.MustParse(podCPULimit),
						corev1.ResourceMemory: resource.MustParse(podMemoryLimit),
					},
				},
				LivenessProbe:  probe(),
				ReadinessProbe: probe(),
				SecurityContext: &corev1.SecurityContext{
					RunAsNonRoot:             &nonRoot,
					AllowPrivilegeEscalation: &noEscalation,
					Capabilities:             &corev1.Capabilities{Drop: []corev1.Capability{capabilityDropAll}},
				},
			}},
		},
	}
}

// Namespace generates the i-th Namespace.
func (g *Generator) Namespace(i int) *corev1.Namespace {
	name := fmt.Sprintf(namespaceFormat, i)
	return &corev1.Namespace{
		ObjectMeta: metav1.ObjectMeta{
			Name:              name,
			UID:               g.uid(hashKindNamespace, i),
			CreationTimestamp: g.at(workloadAgeStep, i),
			Labels:            map[string]string{namespaceMetadataLabel: name},
		},
		Status: corev1.NamespaceStatus{Phase: corev1.NamespaceActive},
	}
}

// Service generates the i-th Service.
func (g *Generator) Service(i int) *corev1.Service {
	name := fmt.Sprintf(serviceNameFormat, i)
	ns := g.namespace(i)
	ip := fmt.Sprintf(clusterIPFormat, (i/(octetCount-1))%octetCount, 1+i%(octetCount-1))
	return &corev1.Service{
		ObjectMeta: metav1.ObjectMeta{
			Name:              name,
			Namespace:         ns,
			UID:               g.uid(hashKindService, i),
			CreationTimestamp: g.at(workloadAgeStep, i),
			Labels:            map[string]string{labelApp: name},
		},
		Spec: corev1.ServiceSpec{
			Type:      corev1.ServiceTypeClusterIP,
			ClusterIP: ip,
			Selector:  map[string]string{labelApp: fmt.Sprintf(deploymentNameFormat, i)},
			Ports: []corev1.ServicePort{{
				Name:       httpPortName,
				Port:       servicePort,
				TargetPort: intstr.FromInt32(podPort),
				Protocol:   corev1.ProtocolTCP,
			}},
		},
	}
}

// Deployment generates the i-th Deployment.
func (g *Generator) Deployment(i int) *appsv1.Deployment {
	name := fmt.Sprintf(deploymentNameFormat, i)
	ns := g.namespace(i)
	replicas := defaultReplicas
	return &appsv1.Deployment{
		ObjectMeta: metav1.ObjectMeta{
			Name:              name,
			Namespace:         ns,
			UID:               g.uid(hashKindDeployment, i),
			CreationTimestamp: g.at(workloadAgeStep, i),
			Labels:            map[string]string{labelApp: name},
		},
		Spec: appsv1.DeploymentSpec{
			Replicas: &replicas,
			Selector: &metav1.LabelSelector{MatchLabels: map[string]string{labelApp: name}},
			Template: g.workloadPodTemplate(name, i),
		},
		Status: appsv1.DeploymentStatus{
			Replicas:          replicas,
			ReadyReplicas:     replicas,
			AvailableReplicas: replicas,
			UpdatedReplicas:   replicas,
		},
	}
}

// ReplicaSet generates the i-th ReplicaSet with a unique name and UID.
func (g *Generator) ReplicaSet(i int) *appsv1.ReplicaSet {
	name := fmt.Sprintf(replicaSetNameFormat, i)
	uid := g.uid(hashKindReplicaSetItem, i)
	ns := g.namespace(i)
	replicas := defaultReplicas
	return &appsv1.ReplicaSet{
		ObjectMeta: metav1.ObjectMeta{
			Name:              name,
			Namespace:         ns,
			UID:               uid,
			CreationTimestamp: g.at(workloadAgeStep, i),
			Labels:            map[string]string{labelApp: name},
		},
		Spec: appsv1.ReplicaSetSpec{
			Replicas: &replicas,
			Selector: &metav1.LabelSelector{MatchLabels: map[string]string{labelApp: name}},
			Template: g.workloadPodTemplate(name, i),
		},
		Status: appsv1.ReplicaSetStatus{
			Replicas:          replicas,
			ReadyReplicas:     replicas,
			AvailableReplicas: replicas,
		},
	}
}

// StatefulSet generates the i-th StatefulSet.
func (g *Generator) StatefulSet(i int) *appsv1.StatefulSet {
	name := fmt.Sprintf(statefulSetNameFormat, i)
	ns := g.namespace(i)
	replicas := defaultReplicas
	return &appsv1.StatefulSet{
		ObjectMeta: metav1.ObjectMeta{
			Name:              name,
			Namespace:         ns,
			UID:               g.uid(hashKindStatefulSet, i),
			CreationTimestamp: g.at(workloadAgeStep, i),
			Labels:            map[string]string{labelApp: name},
		},
		Spec: appsv1.StatefulSetSpec{
			ServiceName: name,
			Replicas:    &replicas,
			Selector:    &metav1.LabelSelector{MatchLabels: map[string]string{labelApp: name}},
			Template:    g.workloadPodTemplate(name, i),
		},
		Status: appsv1.StatefulSetStatus{
			Replicas:        replicas,
			ReadyReplicas:   replicas,
			CurrentReplicas: replicas,
			UpdatedReplicas: replicas,
		},
	}
}

// DaemonSet generates the i-th DaemonSet.
func (g *Generator) DaemonSet(i int) *appsv1.DaemonSet {
	name := fmt.Sprintf(daemonSetNameFormat, i)
	ns := g.namespace(i)
	nodeCount := g.sizes.Nodes
	if nodeCount < 1 {
		nodeCount = 1
	} else if nodeCount > math.MaxInt32 {
		nodeCount = math.MaxInt32
	}
	// #nosec G115 -- clamped to [1, math.MaxInt32] above
	nodes := int32(nodeCount)
	return &appsv1.DaemonSet{
		ObjectMeta: metav1.ObjectMeta{
			Name:              name,
			Namespace:         ns,
			UID:               g.uid(hashKindDaemonSet, i),
			CreationTimestamp: g.at(workloadAgeStep, i),
			Labels:            map[string]string{labelApp: name},
		},
		Spec: appsv1.DaemonSetSpec{
			Selector: &metav1.LabelSelector{MatchLabels: map[string]string{labelApp: name}},
			Template: g.workloadPodTemplate(name, i),
		},
		Status: appsv1.DaemonSetStatus{
			DesiredNumberScheduled: nodes,
			CurrentNumberScheduled: nodes,
			NumberReady:            nodes,
			NumberAvailable:        nodes,
		},
	}
}

// Job generates the i-th batch Job.
func (g *Generator) Job(i int) *batchv1.Job {
	name := fmt.Sprintf(jobNameFormat, i)
	ns := g.namespace(i)
	tmpl := g.workloadPodTemplate(name, i)
	tmpl.Spec.RestartPolicy = corev1.RestartPolicyOnFailure
	return &batchv1.Job{
		ObjectMeta: metav1.ObjectMeta{
			Name:              name,
			Namespace:         ns,
			UID:               g.uid(hashKindJob, i),
			CreationTimestamp: g.at(workloadAgeStep, i),
			Labels:            map[string]string{labelApp: name},
		},
		Spec:   batchv1.JobSpec{Template: tmpl},
		Status: batchv1.JobStatus{Succeeded: 1},
	}
}

// CronJob generates the i-th batch CronJob.
func (g *Generator) CronJob(i int) *batchv1.CronJob {
	name := fmt.Sprintf(cronJobNameFormat, i)
	ns := g.namespace(i)
	tmpl := g.workloadPodTemplate(name, i)
	tmpl.Spec.RestartPolicy = corev1.RestartPolicyOnFailure
	return &batchv1.CronJob{
		ObjectMeta: metav1.ObjectMeta{
			Name:              name,
			Namespace:         ns,
			UID:               g.uid(hashKindCronJob, i),
			CreationTimestamp: g.at(workloadAgeStep, i),
			Labels:            map[string]string{labelApp: name},
		},
		Spec: batchv1.CronJobSpec{
			Schedule: cronScheduleDefault,
			JobTemplate: batchv1.JobTemplateSpec{
				Spec: batchv1.JobSpec{Template: tmpl},
			},
		},
	}
}

// HPA generates the i-th HorizontalPodAutoscaler.
func (g *Generator) HPA(i int) *autoscalingv2.HorizontalPodAutoscaler {
	name := fmt.Sprintf(hpaNameFormat, i)
	ns := g.namespace(i)
	minRep := hpaMinReplicas
	targetUtil := hpaTargetCPUUtil
	return &autoscalingv2.HorizontalPodAutoscaler{
		ObjectMeta: metav1.ObjectMeta{
			Name:              name,
			Namespace:         ns,
			UID:               g.uid(hashKindHPA, i),
			CreationTimestamp: g.at(workloadAgeStep, i),
		},
		Spec: autoscalingv2.HorizontalPodAutoscalerSpec{
			ScaleTargetRef: autoscalingv2.CrossVersionObjectReference{
				APIVersion: ownerAPIVersion,
				Kind:       deploymentKindName,
				Name:       fmt.Sprintf(deploymentNameFormat, i),
			},
			MinReplicas: &minRep,
			MaxReplicas: hpaMaxReplicas,
			Metrics: []autoscalingv2.MetricSpec{{
				Type: autoscalingv2.ResourceMetricSourceType,
				Resource: &autoscalingv2.ResourceMetricSource{
					Name:   corev1.ResourceCPU,
					Target: autoscalingv2.MetricTarget{Type: autoscalingv2.UtilizationMetricType, AverageUtilization: &targetUtil},
				},
			}},
		},
		Status: autoscalingv2.HorizontalPodAutoscalerStatus{
			CurrentReplicas: minRep,
			DesiredReplicas: minRep,
		},
	}
}

// PDB generates the i-th PodDisruptionBudget.
func (g *Generator) PDB(i int) *policyv1.PodDisruptionBudget {
	name := fmt.Sprintf(pdbNameFormat, i)
	ns := g.namespace(i)
	minAvail := intstr.FromInt32(pdbMinAvailable)
	return &policyv1.PodDisruptionBudget{
		ObjectMeta: metav1.ObjectMeta{
			Name:              name,
			Namespace:         ns,
			UID:               g.uid(hashKindPDB, i),
			CreationTimestamp: g.at(workloadAgeStep, i),
		},
		Spec: policyv1.PodDisruptionBudgetSpec{
			MinAvailable: &minAvail,
			Selector:     &metav1.LabelSelector{MatchLabels: map[string]string{labelApp: fmt.Sprintf(deploymentNameFormat, i)}},
		},
		Status: policyv1.PodDisruptionBudgetStatus{
			CurrentHealthy:     defaultReplicas,
			DesiredHealthy:     pdbMinAvailable,
			DisruptionsAllowed: defaultReplicas - pdbMinAvailable,
			ExpectedPods:       defaultReplicas,
		},
	}
}

// ResourceQuota generates the i-th ResourceQuota.
func (g *Generator) ResourceQuota(i int) *corev1.ResourceQuota {
	name := fmt.Sprintf(resourceQuotaNameFormat, i)
	ns := g.namespace(i)
	hard := corev1.ResourceList{
		corev1.ResourceLimitsCPU:    resource.MustParse(quotaCPULimit),
		corev1.ResourceLimitsMemory: resource.MustParse(quotaMemoryLimit),
		corev1.ResourcePods:         resource.MustParse(quotaPodsLimit),
	}
	return &corev1.ResourceQuota{
		ObjectMeta: metav1.ObjectMeta{
			Name:              name,
			Namespace:         ns,
			UID:               g.uid(hashKindResourceQuota, i),
			CreationTimestamp: g.at(workloadAgeStep, i),
		},
		Spec: corev1.ResourceQuotaSpec{Hard: hard},
		Status: corev1.ResourceQuotaStatus{
			Hard: hard,
			Used: corev1.ResourceList{},
		},
	}
}

// Secret generates the i-th Secret: one small value, and the annotations
// Sizes.SecretPayloadBytes asks for (payload.go).
func (g *Generator) Secret(i int) *corev1.Secret {
	name := fmt.Sprintf(secretNameFormat, i)
	return &corev1.Secret{
		ObjectMeta: metav1.ObjectMeta{
			Name:              name,
			Namespace:         g.namespace(i),
			UID:               g.uid(hashKindSecret, i),
			CreationTimestamp: g.at(workloadAgeStep, i),
			Labels:            map[string]string{labelApp: name},
			Annotations:       secretPayload(g.seed, i, g.sizes.SecretPayloadBytes),
		},
		Type: corev1.SecretTypeOpaque,
		Data: map[string][]byte{secretDataKey: []byte(name)},
	}
}
