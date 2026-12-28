FROM eclipse-temurin:21-jre-noble
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates aria2 lbzip2 util-linux \
    && useradd --create-home --uid 10001 photon
WORKDIR /opt/photon
RUN curl --fail --silent --show-error --location --retry 3 \
    https://github.com/komoot/photon/releases/download/1.3.0/photon-1.3.0.jar -o photon.jar \
    && echo 'a89707c0045e4807b2a1180e132e68e108d998709f48b6c94b98a6e281f571a5  photon.jar' | sha256sum -c -
COPY start.sh /opt/photon/start.sh
RUN sed -i 's/\r$//' start.sh
ENTRYPOINT ["/bin/bash", "/opt/photon/start.sh"]
