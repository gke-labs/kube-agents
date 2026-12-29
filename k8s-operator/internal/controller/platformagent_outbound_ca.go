package controller

import (
	"path"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/resource"
	"k8s.io/utils/ptr"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The CA bundle of a proxy that re-signs HTTPS (spec.proxy.caBundleRef).
const (
	// outboundCAVolumeName is the bundle's volume in every pod that gets it.
	// Outside the reserved vcs-forge-ca- prefix, and not the bus CA's or the
	// LiteLLM endpoint bundle's name.
	outboundCAVolumeName = "outbound-ca"
	// outboundCADir holds the one projected key, as outboundCAFileName.
	outboundCADir      = "/etc/kube-agents/outbound-ca"
	outboundCAFileName = "ca.crt"
	// outboundCADefaultKey is the CRD default for spec.proxy.caBundleRef.key,
	// for an object written before the default applied.
	outboundCADefaultKey = "ca.crt"

	// sslCertDirEnv is where Go's default transport reads further CA
	// certificates: every file in the directory, beside the image's bundle
	// file. Measured on distroless/static: the public roots stay trusted.
	sslCertDirEnv = "SSL_CERT_DIR"

	// The broker's clients read one CA file, and naming the bundle alone
	// would replace the public roots (measured in the broker image). So an
	// init container writes the image's own bundle followed by the proxy's
	// into outboundCATrustFile, on a volume the broker mounts read-only: a
	// brokered command can write the broker's scratch volumes, and a trust
	// file there could be changed by one.
	outboundCATrustVolumeName   = "outbound-ca-trust"
	outboundCATrustDir          = "/etc/kube-agents/outbound-ca-trust"
	outboundCATrustFileName     = "ca-bundle.pem"
	outboundCATrustSizeLimit    = "8Mi"
	outboundCAInitContainerName = "outbound-ca-trust"
	outboundCAInitCPU           = "10m"
	outboundCAInitMemory        = "32Mi"
	outboundCASystemBundle      = "/etc/ssl/certs/ca-certificates.crt"
	// outboundCAInitScript takes the image's bundle, the proxy's bundle and
	// the file to write. A missing proxy bundle (the Secret is optional)
	// leaves the public roots alone in the file and says so in the log;
	// requests through the proxy then fail on its certificate.
	outboundCAInitScript = `set -eu
cat "$1" > "$3"
if [ -s "$2" ]; then
  echo >> "$3"
  cat "$2" >> "$3"
else
  echo "outbound-ca-trust: $2 is missing or empty; trusting the public CAs only" >&2
fi
`

	// sslCertFileEnv is the one CA file OpenSSL-backed clients read (Python's
	// default context, curl, and gh through Go). The broker's other clients
	// each read a name of their own and ignore sslCertFileEnv, measured in
	// the broker image: requestsCABundleEnv is Python's requests, which
	// google-auth and gcloud use; httplib2CACertsEnv is httplib2, under the
	// Google Chat API client; grpcRootsFileEnv is gRPC, under the Pub/Sub
	// client. credentialProxyOutboundCABundleEnv names the file to the
	// broker, which pins git to it: git in the broker image is built on
	// GnuTLS and reads none of them.
	sslCertFileEnv                     = "SSL_CERT_FILE"
	requestsCABundleEnv                = "REQUESTS_CA_BUNDLE"
	httplib2CACertsEnv                 = "HTTPLIB2_CA_CERTS"
	grpcRootsFileEnv                   = "GRPC_DEFAULT_SSL_ROOTS_FILE_PATH"
	credentialProxyOutboundCABundleEnv = "CREDENTIAL_PROXY_OUTBOUND_CA_BUNDLE" // #nosec G101 -- Environment variable name, not hardcoded credentials
)

// outboundCAFileMode is read-only for every user: the certificates are public.
const outboundCAFileMode int32 = 0o444

// outboundCAConfigured reports whether the pods that get the proxy also get
// its CA bundle. The CRD refuses a bundle with no httpsProxy; the same test
// here covers an object stored before that rule.
func outboundCAConfigured(agent *agentv1alpha1.PlatformAgent) bool {
	return proxyConfigured(agent) && agent.Spec.Proxy.HTTPSProxy != "" &&
		agent.Spec.Proxy.CABundleRef != nil && agent.Spec.Proxy.CABundleRef.Name != ""
}

// outboundCAVolumes is the bundle's volume, or nothing. The one named key, as
// ca.crt, and no other key of the Secret: Go trusts every file in an
// SSL_CERT_DIR directory. Optional, so a missing Secret does not keep a pod
// from starting; its requests through the proxy fail on the certificate until
// the Secret exists and the pod restarts. The operator does not read the
// Secret, so it needs no RBAC on it: kubelet projects it.
func outboundCAVolumes(agent *agentv1alpha1.PlatformAgent) []corev1.Volume {
	if !outboundCAConfigured(agent) {
		return nil
	}
	ref := agent.Spec.Proxy.CABundleRef
	key := ref.Key
	if key == "" {
		key = outboundCADefaultKey
	}
	return []corev1.Volume{{
		Name: outboundCAVolumeName,
		VolumeSource: corev1.VolumeSource{Secret: &corev1.SecretVolumeSource{
			SecretName:  ref.Name,
			Items:       []corev1.KeyToPath{{Key: key, Path: outboundCAFileName}},
			DefaultMode: ptr.To(outboundCAFileMode),
			Optional:    ptr.To(true),
		}},
	}}
}

// outboundCAMounts is the bundle's mount, or nothing.
func outboundCAMounts(agent *agentv1alpha1.PlatformAgent) []corev1.VolumeMount {
	if !outboundCAConfigured(agent) {
		return nil
	}
	return []corev1.VolumeMount{{Name: outboundCAVolumeName, MountPath: outboundCADir, ReadOnly: true}}
}

// outboundCAGoEnv makes a Go binary on the default transport trust the bundle
// beside the public roots: the A2A gateway, the Teams inbound receiver and
// kube-proxy.
func outboundCAGoEnv(agent *agentv1alpha1.PlatformAgent) []corev1.EnvVar {
	if !outboundCAConfigured(agent) {
		return nil
	}
	return []corev1.EnvVar{{Name: sslCertDirEnv, Value: outboundCADir}}
}

// outboundCABrokerEnv points the broker's clients, and through the executor's
// forwarded list the commands it runs, at the combined file. The Cloud API
// relay's own CA variable is added only when the admin opts in through
// spec.proxy.trustCABundleForCloudAPIRelay.
func outboundCABrokerEnv(agent *agentv1alpha1.PlatformAgent) []corev1.EnvVar {
	if !outboundCAConfigured(agent) {
		return nil
	}
	file := path.Join(outboundCATrustDir, outboundCATrustFileName)
	env := []corev1.EnvVar{
		{Name: sslCertFileEnv, Value: file},
		{Name: requestsCABundleEnv, Value: file},
		{Name: httplib2CACertsEnv, Value: file},
		{Name: grpcRootsFileEnv, Value: file},
		{Name: credentialProxyOutboundCABundleEnv, Value: file},
	}
	if agent.Spec.Proxy.TrustCABundleForCloudAPIRelay {
		env = append(env, corev1.EnvVar{Name: agentv1alpha1.CredentialProxyCloudAPIRelayCABundleEnv, Value: file})
	}
	return env
}

// outboundCABrokerVolumes is the proxy's bundle and the volume the combined
// file is written to, or nothing.
func outboundCABrokerVolumes(agent *agentv1alpha1.PlatformAgent) []corev1.Volume {
	if !outboundCAConfigured(agent) {
		return nil
	}
	return append(outboundCAVolumes(agent), corev1.Volume{
		Name: outboundCATrustVolumeName,
		VolumeSource: corev1.VolumeSource{EmptyDir: &corev1.EmptyDirVolumeSource{
			SizeLimit: ptr.To(resource.MustParse(outboundCATrustSizeLimit)),
		}},
	})
}

// outboundCABrokerMounts is the combined file's directory, read-only, or
// nothing. The broker reads no file of the proxy's bundle itself.
func outboundCABrokerMounts(agent *agentv1alpha1.PlatformAgent) []corev1.VolumeMount {
	if !outboundCAConfigured(agent) {
		return nil
	}
	return []corev1.VolumeMount{{Name: outboundCATrustVolumeName, MountPath: outboundCATrustDir, ReadOnly: true}}
}

// outboundCABrokerInitContainers writes the combined file, from the broker's
// own image under the broker's own pull policy, so the public roots in it are
// the ones the running broker's image ships.
func outboundCABrokerInitContainers(agent *agentv1alpha1.PlatformAgent) []corev1.Container {
	if !outboundCAConfigured(agent) {
		return nil
	}
	return []corev1.Container{{
		Name:            outboundCAInitContainerName,
		Image:           resolveCredentialProxyImage(agent.Spec.Deployment),
		ImagePullPolicy: credentialProxyImagePullPolicy(agent),
		Command: []string{
			"sh", "-c", outboundCAInitScript, outboundCAInitContainerName,
			outboundCASystemBundle, path.Join(outboundCADir, outboundCAFileName), path.Join(outboundCATrustDir, outboundCATrustFileName),
		},
		VolumeMounts: []corev1.VolumeMount{
			{Name: outboundCAVolumeName, MountPath: outboundCADir, ReadOnly: true},
			{Name: outboundCATrustVolumeName, MountPath: outboundCATrustDir},
		},
		SecurityContext: hardenedSecurityContext(),
		Resources:       a2aResources(outboundCAInitCPU, outboundCAInitMemory, outboundCAInitCPU, outboundCAInitMemory),
	}}
}
