FROM alpine:3.20

RUN apk add --no-cache iproute2 jq

COPY run.sh /run.sh
RUN chmod 0755 /run.sh

CMD ["/run.sh"]
