FROM debian:trixie-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0
RUN apt-get update -o APT::Update::Error-Mode=any && apt-get upgrade -y --no-install-recommends && held="$(apt-mark showhold)" && if [ -n "${held}" ]; then echo "held packages block the upgrade: ${held}" >&2; exit 1; fi && simulated="$(apt-get -s dist-upgrade)" && if printf "%s\n" "${simulated}" | grep "^Inst" >&2; then echo "the upgrade kept a package back" >&2; exit 1; fi && rm -rf /var/lib/apt/lists/*
COPY files/platforms/pubsub/ /

