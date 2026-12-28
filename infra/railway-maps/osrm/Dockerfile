FROM ghcr.io/project-osrm/osrm-backend:v26.11.0-debian
USER root
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl util-linux
COPY start.sh /opt/start.sh
RUN sed -i 's/\r$//' /opt/start.sh
ENTRYPOINT ["/bin/bash", "/opt/start.sh"]
