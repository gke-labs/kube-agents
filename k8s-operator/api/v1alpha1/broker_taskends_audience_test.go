package v1alpha1

import (
	"testing"

	corev1 "k8s.io/api/core/v1"
)

// A user volume projecting a token for the broker's task credential end
// reader is a bus credential route, as one for the bus audience is.
func TestTheBrokerTaskEndsAudienceIsABusCredentialRoute(t *testing.T) {
	v := corev1.Volume{Name: "innocent", VolumeSource: corev1.VolumeSource{Projected: &corev1.ProjectedVolumeSource{
		Sources: []corev1.VolumeProjection{{ServiceAccountToken: &corev1.ServiceAccountTokenProjection{Audience: A2ABrokerTaskEndsBusTokenAudience}}},
	}}}
	routes := BusCredentialRoutes(v)
	if len(routes) != 1 || routes[0].Kind != BusCredentialRouteAudience {
		t.Fatalf("routes %+v, want one audience route", routes)
	}
}
