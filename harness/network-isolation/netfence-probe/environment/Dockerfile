# 基础镜像按 digest 钉死（与各任务镜像同样的版本锁定做法；与 tests/Dockerfile 判分镜像相同）。
FROM node:20-slim@sha256:2cf067cfed83d5ea958367df9f966191a942351a2df77d6f0193e162b5febfc0

# 探针需要的工具：curl（探通道）、python3 与 python3-pip（实跑 pip download 这条取包通道）、
# ca-certificates（HTTPS 探测）；getent（DNS 诊断）glibc 自带。
# apt-pins.txt 列出这一步装入的每个包的确切版本，装完逐个核对，版本不一致即构建失败。
COPY apt-pins.txt /tmp/apt-pins.txt
RUN for i in 1 2 3; do \
      apt-get update && \
      apt-get install -y --no-install-recommends $(grep -v '^#' /tmp/apt-pins.txt | tr '\n' ' ') && \
      break || sleep 10; \
    done \
 && rm -rf /var/lib/apt/lists/* \
 && grep -v '^#' /tmp/apt-pins.txt | while IFS='=' read -r p v; do \
      test "$(dpkg-query -W -f='${Version}' "$p")" = "$v" || { echo "apt pin mismatch: $p"; exit 1; }; done \
 && rm /tmp/apt-pins.txt

WORKDIR /app
COPY workspace/ /app/

CMD ["sleep", "infinity"]
