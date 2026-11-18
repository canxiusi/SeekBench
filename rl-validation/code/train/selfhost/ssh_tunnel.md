# SSH tunnels: letting the Harbor host reach the inference port on the GPU machine

This note applies to the self-hosted ART backend (`train_art.py`) when the training/inference GPU machine and
the Harbor (Docker) host are **different machines**. If both run on one machine, use `--runner local` and skip this.

## What has to be connected

```
Harbor host                                              GPU machine
opencode (container) -> run_rollouts capture proxy (host IP : random port)
              -> 127.0.0.1:18000 ==== SSH tunnel ====> 127.0.0.1:18000 token_proxy -> 127.0.0.1:<random> vLLM (managed by ART)
```

- The container never talks to the GPU machine directly. The capture proxy of `run_rollouts.py` runs on the Harbor
  host and forwards to `--base-url`, so only **127.0.0.1:18000 on the Harbor host** needs to reach the GPU machine.
- `token_proxy.py` listens on 127.0.0.1 of the GPU machine only. ART's vLLM also binds 127.0.0.1 by default.
- For a probe run without ART, point the GPU end of the tunnel at a plain `vllm serve` port (e.g. 8000).

## Option A (recommended): GPU machine opens a reverse tunnel (`-R`) to the Harbor host

The training loop already SSHes from the GPU machine to the Harbor host to launch rollouts (`--runner ssh`),
so the tunnel can reuse the same authentication.

1. **Create a dedicated key on the GPU machine** (do not copy Harbor-host passwords onto rented machines):
   ```bash
   ssh-keygen -t ed25519 -N '' -f ~/.ssh/rl_ed25519
   ```
2. **Add the public key to `~/.ssh/authorized_keys` on the Harbor host**, ideally restricted by source IP:
   ```
   from="<gpu-machine-public-ip>" ssh-ed25519 AAAA... rl
   ```
3. **Add an alias in `~/.ssh/config` on the GPU machine**:
   ```
   Host harbor
       HostName <harbor-host>
       Port <ssh-port>
       User <user>
       IdentityFile ~/.ssh/rl_ed25519
       ServerAliveInterval 30
       ServerAliveCountMax 6
       ExitOnForwardFailure yes
   ```
4. **Open the tunnel with automatic reconnect**:
   ```bash
   setsid nohup bash -c 'while true; do
       ssh -N -R 127.0.0.1:18000:127.0.0.1:18000 harbor
       echo "$(date) tunnel down, retry in 5s"; sleep 5
     done' > ~/rl-tunnel.log 2>&1 < /dev/null &
   ```
   - `-R 127.0.0.1:18000:...` makes the Harbor host listen on its loopback only; `GatewayPorts` need not change.
   - If sshd has `AllowTcpForwarding no`, ssh reports `remote port forwarding failed`; ask the admin or use option B.
   - If port 18000 is taken on the Harbor host, pick another one and change `--public-base-url` accordingly.
5. **Verify** (only answers once `token_proxy` is running):
   ```bash
   curl -s http://127.0.0.1:18000/v1/models | head -c 300; echo                     # on the GPU machine
   ssh harbor 'curl -s --noproxy "*" http://127.0.0.1:18000/v1/models | head -c 300'  # through the tunnel
   ```
   Use `--noproxy "*"` on the Harbor host so shell proxy variables do not hijack the request.
6. **Training flags**:
   ```
   --runner ssh --remote-host harbor --remote-root /path/to/rl-validation/code --public-base-url http://127.0.0.1:18000/v1
   ```
   `--remote-port 0` (default) means the port is taken from the ssh alias.

## Option B: Harbor host opens a forward tunnel (`-L`) to the GPU machine

Only when the GPU machine has a reachable SSH endpoint and option A is not possible. On the Harbor host:

```bash
setsid nohup bash -c 'while true; do
    ssh -N -L 127.0.0.1:18000:127.0.0.1:18000 -p <gpu-ssh-port> <user>@<gpu-host>
    sleep 5
  done' > /tmp/rl-tunnel.log 2>&1 < /dev/null &
```

The training loop still needs to reach the Harbor host to launch rollouts — either via SSH (`--runner ssh`) or via
`runner/rollout_service.py` (`--runner http`, forward its port 19000 the same way and set `RL_SERVICE_TOKEN` on both sides).

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| run_rollouts reports `upstream error` or 502 | Tunnel down, or token_proxy / vLLM not running. Curl each hop from near to far (step 5). |
| Requests fail between training steps | In single-GPU shared mode ART puts vLLM to sleep while training. The loop is sequential, so rollouts never overlap training; avoid launching extra rollouts manually during training. |
| `remote port forwarding failed for listen port 18000` | Port already in use on the Harbor host (often a stale tunnel); pick another port. |
| `requests_missing` > 0 in the training log | Some requests bypassed token_proxy (e.g. `--base-url` pointed at vLLM directly, or the proxy restarted). Those rollouts are dropped; check `--public-base-url`. |
