FROM python:3.13-slim-trixie AS build
WORKDIR /build
RUN apt-get update && apt-get install -y --no-install-recommends g++ ca-certificates
COPY deploy/open-bamboo/fetch.py deploy/open-bamboo/agent.cpp ./
RUN python fetch.py && g++ -std=c++17 -D_GLIBCXX_USE_CXX11_ABI=1 -shared -fPIC agent.cpp -o agent.so

FROM python:3.13-slim-trixie
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates libstdc++6 libssl3t64 libcurl4t64 && rm -rf /var/lib/apt/lists/*
WORKDIR /opt/obn
COPY --from=build /build/*.so ./
COPY deploy/open-bamboo/monitor.py backend/app/services/obn_status.py ./
ENV HOME=/session XDG_CONFIG_HOME=/session XDG_DATA_HOME=/session
USER 1000:1000
RUN python -B monitor.py --check-library
CMD ["python", "-Bu", "monitor.py"]
