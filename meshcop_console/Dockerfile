ARG BUILD_FROM
FROM ${BUILD_FROM}

RUN apk add --no-cache python3

COPY app /app
RUN chmod 0755 /app/run.sh

CMD ["/app/run.sh"]
