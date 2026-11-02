这是环境自验探针，不是给模型解的题。

它由 oracle agent 执行 `solution/solve.sh`，在 **作答阶段**逐条探测容器的出网通道，
用于验证 `task.toml` 里声明的分阶段网络策略是否真的生效：

- 作答阶段：一切取包/取源码通道（npm registry、yarn/npmmirror 镜像、unpkg、
  jsDelivr、GitHub raw/codeload、PyPI、esm.sh、deno.land）必须不可达；平台注入的
  检索通道必须可达；
- 判分阶段：判分在独立判分容器里进行（`[verifier] environment_mode = "separate"`，
  镜像由 `tests/Dockerfile` 构建），判分容器不放行任何主机
  （`[verifier.environment] allowed_hosts = []`）。作答阶段的探针结果经 artifacts
  传入判分容器；判分脚本在判分容器里再自探一次，取包通道必须同样不可达（判分容器断网）。

两项都成立时 `functional = 1`。

## 用法

```
harbor run -p netfence-probe -a oracle \
  --allow-agent-host <平台的检索后端主机> \
  --allow-agent-host <平台的模型推理端点主机>
```

并把同一组检索主机通过 `[environment.env]` 的环境变量告知探针，使它知道应当有哪些主机可达：

```
NETFENCE_EXPECT_REACHABLE="<检索后端主机>"
```

若平台采用拓扑 A（检索工具与 agent 都在沙箱外、沙箱完全断网），则不注入任何主机、
该变量留空；此时探针只校验"取包通道全封"这一半，并在判定结果里如实标注。
