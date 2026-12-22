FROM alpine:3.20

# Minimal image for the owner-guarded VIP sidecar. It only needs iproute2 for
# address and route inspection and iputils for gratuitous ARP.
RUN apk add --no-cache iproute2 iputils-arping

COPY vip-agent.sh /vip-agent.sh
RUN chmod 0755 /vip-agent.sh

ENTRYPOINT ["/vip-agent.sh"]
