System.register(
  ["react", "@grafana/data", "@grafana/runtime", "@grafana/ui"],
  function (exports) {
    let React,
      AppPlugin,
      config,
      Alert,
      Button,
      Checkbox,
      Field,
      Input,
      LinkButton,
      Select,
      useTheme2;
    const active = new Set(["starting", "waiting", "running", "stopping"]);

    const runStatus = {
      starting: "시작 중",
      waiting: "Worker 대기 중",
      running: "학습 중",
      stopping: "중지 중",
      stopped: "중지됨",
      failed: "실패",
      complete: "완료",
    };

    const dataQuality = {
      COMPLETE: "학습·노드 지표 수집 완료",
      PARTIAL_RESOURCE: "노드 지표 부족",
      INCOMPLETE: "학습 지표 불완전",
    };

    const number = new Intl.NumberFormat("ko-KR", { maximumFractionDigits: 3 });
    const percent = new Intl.NumberFormat("ko-KR", {
      style: "percent",
      maximumFractionDigits: 2,
    });
    const line = "1px solid rgba(128, 128, 128, 0.32)";
    const panel = {
      border: line,
      borderRadius: 8,
      padding: "12px 16px",
      background: "rgba(128, 128, 128, 0.07)",
    };
    const hint = { fontSize: "0.875rem", opacity: 0.8 };
    const grid = {
      display: "grid",
      gridTemplateColumns: "repeat(auto-fit, minmax(min(100%, 240px), 1fr))",
      gap: 12,
    };

    function measure(value, unit = "") {
      if (!Number.isFinite(value)) return "—";
      const amount =
        value !== 0 && Math.abs(value) < 0.001
          ? value.toExponential(2)
          : number.format(value);
      return unit ? `${amount} ${unit}` : amount;
    }

    function duration(seconds) {
      if (!Number.isFinite(seconds) || seconds < 60)
        return measure(seconds, "초");
      const total = Math.round(seconds);
      const hours = Math.floor(total / 3600);
      const minutes = Math.floor(total / 60) % 60;
      const remainder = total % 60;
      return hours
        ? `${number.format(hours)}시간 ${minutes}분 ${remainder}초`
        : `${minutes}분 ${remainder}초`;
    }

    function breakdown(title, entries) {
      const h = React.createElement;
      return h(
        "section",
        { style: panel },
        h("h4", { style: { margin: "0 0 8px" } }, title),
        h(
          "dl",
          { style: { margin: 0 } },
          ...entries.map(([label, value]) =>
            h(
              "div",
              {
                key: label,
                style: {
                  display: "flex",
                  justifyContent: "space-between",
                  gap: 12,
                  padding: "7px 0",
                  borderBottom: line,
                },
              },
              h("dt", { style: { overflowWrap: "anywhere" } }, label),
              h(
                "dd",
                {
                  style: {
                    margin: 0,
                    flexShrink: 0,
                    fontVariantNumeric: "tabular-nums",
                  },
                },
                value,
              ),
            ),
          ),
        ),
      );
    }

    function BenchmarkResults({ run }) {
      const h = React.createElement;
      const benchmark = run.benchmark;
      if (!benchmark && run.status !== "complete" && !run.benchmark_error)
        return null;

      const headingId = `benchmark-${run.id}`;
      const heading = h(
        "h3",
        { id: headingId, style: { margin: "0 0 8px" } },
        "벤치마크 결과",
      );
      if (run.benchmark_error) {
        return h(
          "section",
          { "aria-labelledby": headingId, style: panel },
          heading,
          h(
            "p",
            { role: "alert" },
            `벤치마크 집계 실패 · ${run.benchmark_error}`,
          ),
        );
      }
      if (!benchmark) {
        return h(
          "section",
          { "aria-labelledby": headingId, style: panel },
          heading,
          h("p", { role: "status" }, "저장된 벤치마크 결과가 없어요."),
        );
      }

      const coverage =
        benchmark.resource_expected_samples > 0
          ? `노드 지표 ${measure(benchmark.resource_samples)} / ${measure(benchmark.resource_expected_samples)} 구간 수집`
          : "비교 가능한 노드 지표 구간 없음";
      const quality = dataQuality[benchmark.quality] ?? "수집 상태 미기록";
      const headline = [
        [
          "Learning Prep Time",
          duration(benchmark.learning_prep_seconds),
          "사전 프로파일링 시간 · 시도별 rank 최댓값의 합계",
        ],
        [
          "Total Learning Time",
          duration(benchmark.total_learning_seconds),
          "학습 시작 감지부터 학습 완료까지의 경과 시간",
        ],
        [
          "Total Computing Load",
          measure(benchmark.total_computing_load_core_seconds, "코어·초"),
          "CPU 대용 지표 · 학습 반복 중 Worker 프로세스 CPU 시간 합계",
        ],
        [
          "Node Load Imbalance",
          measure(benchmark.node_load_imbalance),
          "같은 시점에 수집한 노드 CPU 사용률(0–1) 분산의 평균",
        ],
        [
          "Node Computing Time Imbalance",
          measure(benchmark.node_computing_time_imbalance, "초²"),
          "같은 스텝의 rank별 로컬 연산 시간 분산의 평균",
        ],
      ];
      const evaluation = Object.entries(benchmark.evaluation ?? {}).map(
        ([key, value]) => {
          if (
            key === "accuracy" &&
            Number.isFinite(value) &&
            value >= 0 &&
            value <= 1
          ) {
            return ["정확도", percent.format(value)];
          }
          return [key, measure(value)];
        },
      );

      return h(
        "section",
        { "aria-labelledby": headingId, style: { margin: "20px 0 12px" } },
        heading,
        h(
          "p",
          { style: { ...hint, margin: "0 0 12px" } },
          h("strong", null, quality),
          " · ",
          coverage,
          benchmark.telemetry_failures > 0
            ? ` · 기록·전송 실패 ${measure(benchmark.telemetry_failures, "건")}`
            : "",
        ),
        h(
          "dl",
          { style: { ...grid, margin: "0 0 12px" } },
          ...headline.map(([label, value, scope]) =>
            h(
              "div",
              { key: label, style: panel },
              h("dt", { style: hint }, label),
              h(
                "dd",
                {
                  style: {
                    fontSize: "1.4rem",
                    fontWeight: 600,
                    margin: "4px 0 0",
                    fontVariantNumeric: "tabular-nums",
                  },
                },
                value,
              ),
              h("dd", { style: { ...hint, margin: "6px 0 0" } }, scope),
            ),
          ),
        ),
        h(
          "div",
          { style: grid },
          breakdown("시간 상세", [
            ["전체 실행 시간", duration(benchmark.total_run_seconds)],
            [
              "로컬 연산 · rank 합계",
              duration(benchmark.observed_local_work_seconds),
            ],
            [
              "그래디언트 동기화 · rank 합계",
              duration(benchmark.gradient_sync_rank_seconds),
            ],
            [
              "배치 결정 대기 · rank 합계",
              duration(benchmark.allocation_wait_rank_seconds),
            ],
          ]),
          breakdown("작업량과 관측 범위", [
            ["처리 샘플", measure(benchmark.processed_samples, "개")],
            ["재처리 샘플", measure(benchmark.replayed_samples, "개")],
            [
              "모든 rank의 관측이 있는 스텝",
              measure(benchmark.observed_iterations, "회"),
            ],
          ]),
          evaluation.length > 0 && breakdown("모델 평가", evaluation),
        ),
        h(
          "p",
          { style: { ...hint, margin: "10px 0 0" } },
          "전체 실행 시간에는 준비와 재시도가 포함돼요. 처리 샘플에는 재시도에서 다시 처리한 샘플이 포함돼요.",
        ),
      );
    }

    async function request(path, payload) {
      const route = payload === undefined ? "read" : "manage";
      const response = await fetch(
        `${config.appSubUrl}/api/plugin-proxy/ngds-training-app/${route}${path}`,
        {
          method: payload === undefined ? "GET" : "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        },
      );
      const data = await response.json();
      if (!response.ok) {
        throw new Error(
          data.error || data.message || `HTTP ${response.status}`,
        );
      }
      return data;
    }

    const defaults = {
      task: "worker.tasks.synthetic:SyntheticTask",
      calculator: "calculator.baselines.fixed_batch:FixedBatchCalculator",
    };
    const custom = "__custom__";
    const columns = (width) => ({
      display: "grid",
      gridTemplateColumns: `repeat(auto-fit, minmax(min(100%, ${width}px), 1fr))`,
      gap: 16,
    });

    function ImplementationSelect({ kind, label, options, disabled }) {
      const h = React.createElement;
      const [selection, setSelection] = React.useState(defaults[kind]);
      const id = `ngds-${kind}`;
      const choices = [...new Set([defaults[kind], ...options])].map(
        (value) => {
          const [description, label] = value.split(":");
          return { value, label, description };
        },
      );
      choices.push({ value: custom, label: "직접 입력" });

      return h(
        "div",
        { style: { minWidth: 0 } },
        h(
          Field,
          { label, htmlFor: id, noMargin: true },
          h(Select, {
            inputId: id,
            options: choices,
            value: selection,
            disabled,
            onChange: ({ value }) => setSelection(value),
          }),
        ),
        selection === custom
          ? h(
              Field,
              {
                label: `${label} 모듈과 클래스`,
                htmlFor: `${id}-custom`,
                noMargin: true,
                style: { marginTop: 12 },
              },
              h(Input, {
                id: `${id}-custom`,
                name: kind,
                placeholder: "module:Class",
                required: true,
                spellCheck: false,
                disabled,
              }),
            )
          : h("input", { type: "hidden", name: kind, value: selection }),
      );
    }

    function Training() {
      const h = React.createElement;
      const theme = useTheme2();
      const [data, setData] = React.useState(null);
      const [error, setError] = React.useState("");
      const [pending, setPending] = React.useState(false);
      const [device, setDevice] = React.useState("cpu");
      const [nodes, setNodes] = React.useState([]);
      const canManage = config.bootData.user.orgRole === "Admin";

      async function refresh() {
        try {
          setData(await request("/runs"));
        } catch (failure) {
          setError(failure.message);
        }
      }

      React.useEffect(() => {
        refresh();
        const timer = setInterval(refresh, 3000);
        return () => clearInterval(timer);
      }, []);

      async function change(path, payload) {
        setPending(true);
        setError("");
        try {
          await request(path, payload);
          await refresh();
        } catch (failure) {
          setError(failure.message);
        } finally {
          setPending(false);
        }
      }

      function submit(event) {
        event.preventDefault();
        const form = new FormData(event.currentTarget);
        const cpu = form.get("worker_cpu_cores");
        const memory = form.get("worker_memory_mib");
        change("/runs", {
          task: form.get("task").trim(),
          calculator: form.get("calculator").trim(),
          device,
          nodes,
          epochs: Number(form.get("epochs")),
          global_batch_size: Number(form.get("batch")),
          worker_cpu_cores: cpu === "" ? null : Number(cpu),
          worker_memory_mib: memory === "" ? null : Number(memory),
          worker_threads: Number(form.get("worker_threads")),
        });
      }

      if (!data) {
        return h(
          "main",
          { style: { padding: 24 } },
          error
            ? h(
                Alert,
                { severity: "error", title: "학습 상태 조회 실패" },
                error,
              )
            : h("p", { role: "status" }, "불러오는 중"),
        );
      }

      const nodeMap = new Map(data.nodes.map((node) => [node.name, node]));
      const group = nodes.length ? nodeMap.get(nodes[0])?.gpu_group : null;
      const blocked =
        pending ||
        data.runs.some((run) => active.has(run.status) || run.cleanup_pending);
      const surface = {
        border: `1px solid ${theme.colors.border.weak}`,
        borderRadius: theme.shape.radius.default,
        background: theme.colors.background.secondary,
        padding: 20,
        minWidth: 0,
      };
      const sectionTitle = { fontSize: "1.125rem", margin: "0 0 16px" };
      const numberField = (label, name, props, description) => {
        const id = `ngds-${name}`;
        return h(
          Field,
          { label, description, htmlFor: id, noMargin: true },
          h(Input, {
            id,
            name,
            type: "number",
            min: 1,
            ...props,
            disabled: blocked,
          }),
        );
      };
      const devices = [{ value: "cpu", label: "CPU" }];
      if (data.gpu_enabled)
        devices.push({ value: "cuda", label: "NVIDIA GPU" });

      const form =
        canManage &&
        h(
          "form",
          {
            onSubmit: submit,
            style: { display: "grid", gap: 16, marginBottom: 32 },
          },
          h(
            "section",
            { style: surface, "aria-labelledby": "ngds-training-settings" },
            h(
              "h2",
              { style: sectionTitle, id: "ngds-training-settings" },
              "학습 설정",
            ),
            h(
              "div",
              { style: { ...columns(290), marginBottom: 16 } },
              h(ImplementationSelect, {
                kind: "task",
                label: "Training Task",
                options: data.implementations?.task ?? [],
                disabled: blocked,
              }),
              h(ImplementationSelect, {
                kind: "calculator",
                label: "Calculator",
                options: data.implementations?.calculator ?? [],
                disabled: blocked,
              }),
            ),
            h(
              "div",
              { style: columns(170) },
              h(
                Field,
                { label: "학습 장치", htmlFor: "ngds-device", noMargin: true },
                h(Select, {
                  inputId: "ngds-device",
                  options: devices,
                  value: device,
                  disabled: blocked,
                  onChange: ({ value }) => {
                    setDevice(value);
                    setNodes([]);
                  },
                }),
              ),
              numberField("Epoch", "epochs", {
                defaultValue: 1,
                required: true,
              }),
              numberField("글로벌 배치 크기", "batch", {
                min: Math.max(1, nodes.length),
                defaultValue: 32,
                required: true,
              }),
            ),
          ),
          h(
            "section",
            { style: surface, "aria-labelledby": "ngds-worker-resources" },
            h(
              "h2",
              { style: sectionTitle, id: "ngds-worker-resources" },
              "Worker당 자원",
            ),
            h(
              "div",
              { style: columns(170) },
              numberField("CPU 코어", "worker_cpu_cores", {
                min: 0.001,
                step: 0.001,
                placeholder: "기본 1",
              }),
              numberField("메모리 (MiB)", "worker_memory_mib", {
                placeholder: "기본 1024",
              }),
              numberField("PyTorch 스레드", "worker_threads", {
                defaultValue: 1,
                required: true,
              }),
            ),
            h(
              "p",
              {
                style: {
                  margin: "12px 0 0",
                  color: theme.colors.text.secondary,
                },
              },
              "CPU와 메모리를 지정하면 요청량과 상한에 같은 값을 적용해요.",
            ),
          ),
          h(
            "section",
            { style: surface, "aria-labelledby": "ngds-compute-nodes" },
            h(
              "h2",
              { style: sectionTitle, id: "ngds-compute-nodes" },
              "컴퓨팅 노드",
            ),
            data.nodes.length > 0
              ? h(
                  "div",
                  { style: columns(180) },
                  ...data.nodes.map((node) =>
                    h(
                      "div",
                      {
                        key: node.name,
                        style: {
                          ...surface,
                          padding: "10px 12px",
                          background: theme.colors.background.primary,
                          borderColor: nodes.includes(node.name)
                            ? theme.colors.primary.border
                            : theme.colors.border.weak,
                        },
                      },
                      h(Checkbox, {
                        label: node.name,
                        description: node.gpu_group || undefined,
                        value: nodes.includes(node.name),
                        disabled:
                          blocked ||
                          (device === "cuda" &&
                            (!node.gpu_group ||
                              (group && group !== node.gpu_group))),
                        onChange: (event) => {
                          const checked = event.currentTarget.checked;
                          setNodes((previous) =>
                            checked
                              ? [...previous, node.name]
                              : previous.filter((name) => name !== node.name),
                          );
                        },
                      }),
                    ),
                  ),
                )
              : h(
                  "p",
                  { style: { ...hint, margin: 0 } },
                  "사용 가능한 컴퓨팅 노드가 없어요.",
                ),
          ),
          h(
            "div",
            {
              style: {
                display: "flex",
                alignItems: "center",
                gap: 12,
                flexWrap: "wrap",
              },
            },
            h(
              Button,
              {
                type: "submit",
                icon: "play",
                disabled: blocked || !nodes.length,
              },
              "학습 시작",
            ),
            h(
              "span",
              { role: "status", style: hint },
              nodes.length
                ? `노드 ${nodes.length}대 선택`
                : "컴퓨팅 노드를 선택하세요.",
            ),
          ),
        );

      return h(
        "main",
        {
          style: {
            width: "100%",
            boxSizing: "border-box",
            maxWidth: 1120,
            padding: "clamp(16px, 3vw, 32px)",
            margin: "0 auto",
          },
        },
        h(
          "header",
          {
            style: {
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              flexWrap: "wrap",
              gap: 12,
              marginBottom: 20,
            },
          },
          h("h1", { style: { margin: 0 } }, "NGDS 학습"),
          h(
            LinkButton,
            {
              variant: "secondary",
              icon: "chart-line",
              href: `${config.appSubUrl}/d/ngds-metrics`,
            },
            "학습 지표",
          ),
        ),
        (error || data.cluster_error) &&
          h(
            Alert,
            {
              severity: "error",
              title: "학습 요청 오류",
            },
            error || data.cluster_error,
          ),
        form,
        h("h2", { style: sectionTitle }, "실행 기록"),
        !data.runs.length && h("p", { style: hint }, "실행 기록이 없어요."),
        ...data.runs.map((run, index) =>
          h(
            "details",
            {
              key: run.id,
              open: index === 0,
              style: { ...panel, background: "transparent", marginBottom: 12 },
            },
            h(
              "summary",
              {
                style: {
                  cursor: "pointer",
                  overflowWrap: "anywhere",
                  padding: "4px 0",
                },
              },
              h("strong", null, runStatus[run.status] ?? run.status),
              ` · ${run.calculator} · ${run.device === "cuda" ? "GPU" : "CPU"}`,
              h("span", { style: hint }, ` · ${run.id}`),
            ),
            h(
              "p",
              null,
              `노드 ${run.nodes.join(", ")} · 등록 ${run.registered.length}/${run.nodes.length}`,
            ),
            h(
              "p",
              null,
              `Worker당 CPU ${run.settings?.worker_cpu_cores ?? "기본 1"}코어 · 메모리 ${run.settings?.worker_memory_mib ?? "기본 1024"}MiB · PyTorch ${run.settings?.worker_threads ?? 1}스레드`,
            ),
            run.detail && h("p", null, run.detail),
            h(BenchmarkResults, { run }),
            canManage &&
              active.has(run.status) &&
              h(
                Button,
                {
                  variant: "destructive",
                  type: "button",
                  disabled: pending || run.status === "stopping",
                  onClick: () => change(`/runs/${run.id}/stop`, {}),
                },
                "중지",
              ),
            canManage &&
              ["failed", "stopped"].includes(run.status) &&
              h(
                Button,
                {
                  variant: "secondary",
                  type: "button",
                  disabled: pending || run.cleanup_pending,
                  onClick: () => change(`/runs/${run.id}/retry`, {}),
                },
                "재시도",
              ),
          ),
        ),
      );
    }

    return {
      setters: [
        (module) => {
          React = module.default || module;
        },
        (module) => {
          AppPlugin = module.AppPlugin;
        },
        (module) => {
          config = module.config;
        },
        (module) => {
          ({
            Alert,
            Button,
            Checkbox,
            Field,
            Input,
            LinkButton,
            Select,
            useTheme2,
          } = module);
        },
      ],
      execute() {
        exports("plugin", new AppPlugin().setRootPage(Training));
      },
    };
  },
);
