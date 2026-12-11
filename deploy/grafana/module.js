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

    const stages = [
      "Coordinator 준비",
      "Worker 배치",
      "rank 등록·준비",
      "학습",
      "결과 집계",
    ];
    const stageInfo = {
      coordinator: [0, "Coordinator 준비 중"],
      worker_creation: [1, "Worker 생성 대기 중"],
      scheduling: [1, "Worker 배치 대기 중"],
      worker_startup: [1, "Worker 시작 중"],
      registration: [2, "rank 등록 대기 중"],
      preparing: [2, "학습 준비 중"],
      training: [3, "학습 중"],
      finishing: [4, "결과 집계 중"],
    };
    const podPhase = {
      Pending: "대기 중",
      Running: "실행 중",
      Succeeded: "완료",
      Failed: "실패",
      Unknown: "확인 필요",
    };
    const issueTitle = {
      Unschedulable: "Worker 배치 불가",
      FailedScheduling: "Worker 배치 불가",
      InsufficientResources: "Worker 자원 부족",
      ErrImagePull: "Worker 이미지 다운로드 실패",
      ImagePullBackOff: "Worker 이미지 다시 받는 중",
      FailedMount: "Worker 저장소 연결 실패",
      CrashLoopBackOff: "Worker 반복 종료",
      JobCreationFailed: "Worker Job 생성 실패",
    };

    function runLabel(run) {
      if (!["starting", "waiting", "running"].includes(run.status)) {
        const label = runStatus[run.status] ?? run.status;
        return run.cleanup_pending ? `${label} · 정리 중` : label;
      }
      const issue = run.progress?.issues?.[0];
      return issue
        ? (issueTitle[issue.reason] ?? "실행 중 오류 감지")
        : (stageInfo[run.progress?.phase]?.[1] ?? runStatus[run.status]);
    }

    function schedulingExplanation(issue) {
      if (!["Unschedulable", "FailedScheduling"].includes(issue.reason))
        return null;
      const resources = [];
      if (issue.message.includes("Insufficient cpu")) resources.push("CPU");
      if (issue.message.includes("Insufficient memory"))
        resources.push("메모리");
      return resources.length
        ? `선택한 노드에 요청한 ${resources.join("와 ")}를 할당할 여유가 없어요.`
        : null;
    }

    function WorkerStatusTable({ workers, registered, statusLabel }) {
      const h = React.createElement;
      return (
        workers.length > 0 &&
        h(
          "div",
          { style: { overflowX: "auto" } },
          h(
            "table",
            {
              "aria-label": `Worker ${statusLabel}`,
              style: { width: "100%", borderCollapse: "collapse" },
            },
            h(
              "thead",
              null,
              h(
                "tr",
                null,
                ...["Worker", "배치 노드", statusLabel, "rank 등록"].map(
                  (label) =>
                    h(
                      "th",
                      {
                        key: label,
                        scope: "col",
                        style: { textAlign: "left", padding: "6px 8px" },
                      },
                      label,
                    ),
                ),
              ),
            ),
            h(
              "tbody",
              null,
              ...workers.map((worker) =>
                h(
                  "tr",
                  {
                    key: worker.name,
                    style: { borderTop: line },
                  },
                  h(
                    "th",
                    {
                      scope: "row",
                      style: { textAlign: "left", padding: "6px 8px" },
                    },
                    worker.rank === null ? worker.name : `Rank ${worker.rank}`,
                  ),
                  h(
                    "td",
                    { style: { padding: "6px 8px" } },
                    worker.node ?? "미배치",
                  ),
                  h(
                    "td",
                    { style: { padding: "6px 8px" } },
                    worker.issue
                      ? (issueTitle[worker.issue.reason] ?? worker.issue.reason)
                      : (podPhase[worker.phase] ?? worker.phase),
                  ),
                  h(
                    "td",
                    { style: { padding: "6px 8px" } },
                    registered.includes(worker.rank) ? "등록됨" : "대기",
                  ),
                ),
              ),
            ),
          ),
        )
      );
    }

    const historyTime = new Intl.DateTimeFormat("ko-KR", {
      dateStyle: "medium",
      timeStyle: "medium",
    });

    function StageSnapshot({ snapshot, worldSize }) {
      const h = React.createElement;
      return h(
        React.Fragment,
        null,
        h(
          "p",
          { style: { margin: "6px 0" } },
          `${runStatus[snapshot.status] ?? snapshot.status} · rank 등록 ${snapshot.registered.length}/${worldSize}`,
        ),
        snapshot.issues.length > 0 &&
          h(
            "ul",
            { style: { paddingLeft: 20 } },
            ...snapshot.issues.map((issue) =>
              h(
                "li",
                {
                  key: `${issue.reason}:${issue.message}`,
                  style: { overflowWrap: "anywhere" },
                },
                issueTitle[issue.reason] ?? issue.reason,
                " · ",
                issue.message,
              ),
            ),
          ),
        snapshot.detail &&
          h("p", { style: { overflowWrap: "anywhere" } }, snapshot.detail),
        snapshot.observation_error &&
          h(
            "p",
            { style: { overflowWrap: "anywhere" } },
            snapshot.observation_error,
          ),
        h(WorkerStatusTable, {
          workers: snapshot.workers,
          registered: snapshot.registered,
          statusLabel: "관측 당시 상태",
        }),
      );
    }

    function StageHistory({ run, stage, panelId }) {
      const h = React.createElement;
      const [attemptId, setAttemptId] = React.useState(null);
      const attempts = run.attempts ?? [];
      const attempt =
        attempts.find((item) => item.id === (attemptId ?? run.attempt_id)) ??
        attempts.at(-1);
      const entries = Object.entries(attempt?.progress_history ?? {})
        .filter(([phase]) => stageInfo[phase]?.[0] === stage)
        .sort(([, a], [, b]) => a.first_observed_at - b.first_observed_at);
      const titleId = `${panelId}-title`;
      return h(
        "section",
        {
          id: panelId,
          "aria-labelledby": titleId,
          style: { ...panel, marginBottom: 12 },
        },
        h(
          "h4",
          { id: titleId, style: { margin: "0 0 10px" } },
          `${stages[stage]} 기록`,
        ),
        attempts.length > 1 &&
          h(
            Field,
            { label: "실행 시도", noMargin: true },
            h(Select, {
              inputId: `${panelId}-attempt`,
              options: attempts.map((item, index) => ({
                value: item.id,
                label: `시도 ${index + 1}`,
              })),
              value: attempt?.id,
              onChange: ({ value }) => setAttemptId(value),
            }),
          ),
        entries.length === 0 &&
          h(
            "p",
            { style: { ...hint, margin: "8px 0 0" } },
            "이 시도의 해당 단계에 저장된 관측 정보가 없어요.",
          ),
        ...entries.map(([phase, entry]) =>
          h(
            "div",
            {
              key: phase,
              style: { borderTop: line, paddingTop: 8, marginTop: 10 },
            },
            h("strong", null, stageInfo[phase][1]),
            h(
              "p",
              { style: { ...hint, margin: "4px 0 0" } },
              `첫 관측 ${historyTime.format(entry.first_observed_at * 1000)}`,
              entry.last_observed_at &&
                ` · 마지막 변경 ${historyTime.format(entry.last_observed_at * 1000)}`,
            ),
            h(StageSnapshot, {
              snapshot: entry.last ?? entry.first,
              worldSize: attempt.world_size,
            }),
            entry.last &&
              h(
                "details",
                { style: { marginTop: 10 } },
                h("summary", { style: { cursor: "pointer" } }, "첫 관측 상태"),
                h(StageSnapshot, {
                  snapshot: entry.first,
                  worldSize: attempt.world_size,
                }),
              ),
          ),
        ),
      );
    }

    function RunSettings({ run }) {
      const h = React.createElement;
      const entries = [
        ["Task", run.task ?? run.settings?.task ?? "—"],
        ["Epoch", measure(run.epochs ?? run.settings?.epochs)],
        [
          "글로벌 배치 크기",
          measure(run.global_batch_size ?? run.settings?.global_batch_size),
        ],
        [
          "중간 체크포인트 저장",
          run.settings?.checkpoint_enabled === false ? "꺼짐" : "켜짐",
        ],
      ];

      return h(
        "details",
        { style: panel },
        h("summary", { style: { cursor: "pointer" } }, "세부 설정"),
        h(
          "dl",
          { style: { ...grid, margin: "12px 0 0" } },
          ...entries.map(([label, value]) =>
            h(
              "div",
              { key: label },
              h("dt", { style: hint }, label),
              h(
                "dd",
                { style: { margin: "4px 0 0", overflowWrap: "anywhere" } },
                value,
              ),
            ),
          ),
        ),
      );
    }

    function RunProgress({ run }) {
      const h = React.createElement;
      const theme = useTheme2();
      const [selectedStage, setSelectedStage] = React.useState(null);
      const panelId = `stage-history-${run.id}`;
      const {
        phase,
        workers = [],
        issues = [],
        observation_error: observationError,
      } = run.progress ?? {};
      const finished = run.status === "complete";
      const activeStage =
        stageInfo[phase]?.[0] ??
        (run.status === "starting" || run.status === "waiting"
          ? 0
          : run.status === "running"
            ? 3
            : null);
      const interrupted = ["failed", "stopped", "stopping"].includes(
        run.status,
      );
      const headingId = `progress-${run.id}`;
      const training = run.training_progress;
      const totalSteps = training?.total_steps
        ? ` / ${measure(training.total_steps)}`
        : "";
      const trainingStatus = training
        ? `Epoch ${measure(training.epoch)} / ${measure(run.epochs)} · ${measure(training.completed_steps)}${totalSteps} 스텝`
        : "학습 진행 정보 수집 중";
      return h(
        "section",
        { "aria-labelledby": headingId, style: { margin: "16px 0" } },
        h(
          "h3",
          { id: headingId, style: { fontSize: "1rem", margin: "0 0 8px" } },
          "실행 과정",
        ),
        run.status === "running" &&
          h(
            "p",
            { style: { ...hint, margin: "0 0 12px" } },
            trainingStatus,
            training?.remaining_seconds > 0 &&
              ` · 예상 남은 학습 시간 약 ${duration(training.remaining_seconds)}`,
            training?.remaining_seconds === 0 && " · 평가 및 결과 저장 중",
          ),
        (finished || activeStage !== null) &&
          h(
            "ol",
            {
              style: {
                ...columns(130),
                listStyle: "none",
                margin: "0 0 12px",
                padding: 0,
                gap: 8,
              },
            },
            ...stages.map((label, index) => {
              const completed = finished || index < activeStage;
              const current = !finished && index === activeStage;
              const status = completed
                ? "완료"
                : current
                  ? runLabel(run)
                  : "대기";
              const color = completed
                ? theme.colors.success.border
                : current
                  ? issues.length || interrupted
                    ? theme.colors.warning.border
                    : theme.colors.primary.border
                  : theme.colors.border.weak;
              const selectionColor =
                selectedStage === index
                  ? theme.colors.primary.border
                  : theme.colors.border.weak;
              return h(
                "li",
                {
                  key: label,
                  "aria-current": current ? "step" : undefined,
                  style: { minWidth: 0 },
                },
                h(
                  "button",
                  {
                    type: "button",
                    "aria-label": `${label} 기록`,
                    "aria-expanded": selectedStage === index,
                    "aria-controls":
                      selectedStage === index ? panelId : undefined,
                    onClick: () =>
                      setSelectedStage(selectedStage === index ? null : index),
                    style: {
                      display: "block",
                      width: "100%",
                      boxSizing: "border-box",
                      color: "inherit",
                      textAlign: "left",
                      cursor: "pointer",
                      padding: "10px 10px 8px",
                      border: `1px solid ${selectionColor}`,
                      boxShadow: `inset 0 3px 0 ${color}`,
                      background: theme.colors.background.secondary,
                    },
                  },
                  h("strong", null, label),
                  h("span", { style: { ...hint, display: "block" } }, status),
                ),
              );
            }),
          ),
        selectedStage === null
          ? h(
              React.Fragment,
              null,
              ...issues.map((issue) => {
                const explanation = schedulingExplanation(issue);
                return h(
                  Alert,
                  {
                    key: `${issue.reason}:${issue.message}`,
                    severity: run.status === "failed" ? "error" : "warning",
                    title: issueTitle[issue.reason] ?? issue.reason,
                  },
                  explanation && h("div", null, explanation),
                  h(
                    "div",
                    { style: { overflowWrap: "anywhere" } },
                    issue.message,
                  ),
                );
              }),
              run.detail &&
                h(
                  Alert,
                  {
                    severity: run.status === "failed" ? "error" : "warning",
                    title:
                      run.status === "failed" ? "실행 실패" : "실행 메시지",
                  },
                  run.detail,
                ),
              observationError &&
                h(
                  Alert,
                  {
                    severity: "warning",
                    title: "Kubernetes 상태 조회 실패",
                  },
                  observationError,
                ),
              h(WorkerStatusTable, {
                workers,
                registered: run.registered,
                statusLabel: active.has(run.status)
                  ? "현재 상태"
                  : "마지막 관측 상태",
              }),
            )
          : h(StageHistory, { run, stage: selectedStage, panelId }),
        run.cleanup_pending &&
          h(
            Alert,
            { severity: "info", title: "실행 리소스 정리 중" },
            "이전 Worker와 Coordinator가 종료되면 새 학습을 시작할 수 있어요.",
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
      if (!response.ok) {
        const data = await response.json().catch(() => ({}));
        throw new Error(
          data.error || data.message || `HTTP ${response.status}`,
        );
      }
      return response.json();
    }

    function MetricsExportLink({ runId, size }) {
      const path = runId ? `/runs/${runId}/export` : "/runs/export";
      return React.createElement(
        Button,
        {
          type: "button",
          variant: "secondary",
          size,
          icon: "download-alt",
          onClick: () =>
            downloadFile(
              `${config.appSubUrl}/api/plugin-proxy/ngds-training-app/read${path}`,
              `${runId || "ngds"}-metrics.zip`,
            ),
        },
        runId ? "지표 ZIP 내보내기" : "지표 일괄 내보내기",
      );
    }

    function canExportMetrics(run) {
      return run.status === "complete" && !run.cleanup_pending;
    }

    function downloadFile(url, name) {
      const link = document.createElement("a");
      link.href = url;
      link.download = name;
      link.click();
    }

    function saveFile(name, source, contentType) {
      const url = URL.createObjectURL(
        new Blob([source], { type: contentType }),
      );
      downloadFile(url, name);
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    }

    function ImplementationFile({ file, specs, busy, manage }) {
      const h = React.createElement;
      const names = specs.map((spec) => spec.split(":").at(-1));
      const remove = () => {
        const prompt = file.builtin
          ? `${file.path}을 학습 선택 목록에서 제거할까요?`
          : `${file.path} 파일을 삭제할까요?`;
        if (window.confirm(prompt)) manage("delete", { path: file.path });
      };

      return h(
        "li",
        {
          style: {
            ...panel,
            padding: 16,
            display: "grid",
            gap: 12,
            minWidth: 0,
          },
        },
        h(
          "div",
          { style: { display: "grid", gap: 4, minWidth: 0 } },
          h(
            "strong",
            { style: { fontSize: "1rem", overflowWrap: "anywhere" } },
            names.join(", ") || file.path.split("/").at(-1),
          ),
          h(
            "code",
            { style: { ...hint, overflowWrap: "anywhere" } },
            file.path,
          ),
        ),
        h(
          "div",
          {
            style: {
              display: "flex",
              flexWrap: "wrap",
              alignItems: "center",
              gap: 8,
            },
          },
          h(
            "span",
            { style: { ...hint, marginRight: "auto" } },
            file.builtin ? "기본 제공" : "업로드",
          ),
          h(
            Button,
            {
              size: "sm",
              variant: "secondary",
              disabled: busy,
              onClick: () => manage("download", { path: file.path }),
            },
            "다운로드",
          ),
          h(
            Button,
            {
              size: "sm",
              variant: file.removed ? "secondary" : "destructive",
              disabled: busy,
              onClick: file.removed
                ? () => manage("restore", { path: file.path })
                : remove,
            },
            file.removed ? "복원" : file.builtin ? "제거" : "삭제",
          ),
        ),
      );
    }

    function Implementations() {
      const h = React.createElement;
      const [files, setFiles] = React.useState([]);
      const [file, setFile] = React.useState(null);
      const [busy, setBusy] = React.useState(false);
      const [error, setError] = React.useState("");
      const [loaded, setLoaded] = React.useState(false);
      const [uploaded, setUploaded] = React.useState(null);
      const fileInput = React.useRef(null);
      const base = `${config.appSubUrl}/a/ngds-training-app`;

      async function manage(action, payload) {
        setBusy(true);
        setError("");
        try {
          const result = await request(`/implementations/${action}`, payload);
          if (result.files) {
            setFiles(result.files);
            setLoaded(true);
          }
          if (action === "upload") setUploaded(result.upload);
          if (action === "download") {
            saveFile(
              payload.path.split("/").at(-1),
              result.source,
              "text/x-python",
            );
          }
          return true;
        } catch (failure) {
          setError(failure.message);
          return false;
        } finally {
          setBusy(false);
        }
      }

      React.useEffect(() => {
        if (config.bootData.user.orgRole === "Admin") manage("list", {});
      }, []);

      async function upload(event) {
        event.preventDefault();
        if (!file) return;
        setUploaded(null);
        if (file.size > 256 * 1024) {
          setError("256 KiB 이하의 Python 파일을 선택하세요.");
          return;
        }
        const form = event.currentTarget;
        let source;
        try {
          source = new TextDecoder("utf-8", { fatal: true }).decode(
            await file.arrayBuffer(),
          );
        } catch {
          setError("UTF-8 Python 파일을 선택하세요.");
          return;
        }
        if (await manage("upload", { name: file.name, source })) {
          form.reset();
          setFile(null);
        }
      }

      const activeFiles = files.filter((entry) => !entry.removed);
      const removedFiles = files.filter((entry) => entry.removed);
      const listStyle = {
        listStyle: "none",
        display: "grid",
        gap: 10,
        padding: 0,
        margin: 0,
      };
      const groups = [
        {
          key: "task",
          title: "Training Task",
          entries: activeFiles.filter(
            (entry) => entry.implementations.task.length,
          ),
        },
        {
          key: "calculator",
          title: "Calculator",
          entries: activeFiles.filter(
            (entry) => entry.implementations.calculator.length,
          ),
        },
      ];
      const rows = (entries, kind) =>
        h(
          "ul",
          { style: listStyle },
          ...entries.map((entry) =>
            h(ImplementationFile, {
              key: entry.path,
              file: entry,
              specs: kind
                ? (entry.implementations[kind] ?? [])
                : Object.values(entry.implementations).flat(),
              busy,
              manage,
            }),
          ),
        );

      return h(
        "main",
        {
          style: {
            width: "100%",
            maxWidth: 1280,
            boxSizing: "border-box",
            padding: "24px clamp(16px, 4vw, 48px) 48px",
            margin: "0 auto",
          },
        },
        h(
          "header",
          {
            style: {
              display: "flex",
              justifyContent: "space-between",
              alignItems: "baseline",
              flexWrap: "wrap",
              gap: 16,
              marginBottom: 24,
            },
          },
          h("h1", { style: { margin: 0 } }, "Task·Calculator 파일"),
          h(LinkButton, { href: base, variant: "secondary" }, "학습 실행"),
        ),
        config.bootData.user.orgRole !== "Admin"
          ? h(Alert, { severity: "warning", title: "관리자 권한이 필요해요" })
          : h(
              React.Fragment,
              null,
              error &&
                h(Alert, { severity: "error", title: "파일 작업 실패" }, error),
              uploaded &&
                h(
                  Alert,
                  {
                    severity: "success",
                    title: `${uploaded.path} 업로드 완료`,
                  },
                  Object.entries(uploaded.imports).map(([oldPath, newPath]) =>
                    h("div", { key: oldPath }, `${oldPath} → ${newPath}`),
                  ),
                ),
              h(
                "form",
                {
                  onSubmit: upload,
                  style: { ...panel, padding: 20, marginBottom: 28 },
                },
                h(
                  "h2",
                  { style: { fontSize: "1rem", margin: "0 0 16px" } },
                  "구현 파일 업로드",
                ),
                h(
                  "div",
                  {
                    style: {
                      display: "flex",
                      flexWrap: "wrap",
                      alignItems: "center",
                      gap: 12,
                    },
                  },
                  h("input", {
                    id: "ngds-source-file",
                    ref: fileInput,
                    type: "file",
                    accept: ".py,text/x-python",
                    hidden: true,
                    disabled: busy,
                    onChange: (event) =>
                      setFile(event.currentTarget.files?.[0] ?? null),
                  }),
                  h(
                    Button,
                    {
                      id: "ngds-select-source",
                      type: "button",
                      variant: "secondary",
                      disabled: busy,
                      onClick: () => fileInput.current.click(),
                    },
                    "파일 선택",
                  ),
                  h(
                    "span",
                    {
                      style: {
                        ...hint,
                        marginRight: "auto",
                        overflowWrap: "anywhere",
                      },
                      role: "status",
                    },
                    file?.name ?? "선택한 파일 없음",
                  ),
                  h(
                    Button,
                    { type: "submit", disabled: busy || !file },
                    "업로드",
                  ),
                ),
              ),
              !loaded &&
                !error &&
                h("p", { role: "status" }, "목록을 불러오는 중"),
              loaded &&
                h(
                  "div",
                  { style: columns(365) },
                  ...groups.map(({ key, title, entries }) =>
                    h(
                      "section",
                      { key, "aria-labelledby": `ngds-library-${key}` },
                      h(
                        "h2",
                        {
                          id: `ngds-library-${key}`,
                          style: { fontSize: "1.2rem", margin: "0 0 12px" },
                        },
                        title,
                      ),
                      entries.length
                        ? rows(entries, key)
                        : h("p", { style: hint }, "등록된 구현 파일이 없어요."),
                    ),
                  ),
                ),
              removedFiles.length > 0 &&
                h(
                  "details",
                  { style: { ...panel, marginTop: 24 } },
                  h(
                    "summary",
                    { style: { cursor: "pointer", marginBottom: 12 } },
                    `제거된 기본 구현 (${removedFiles.length})`,
                  ),
                  rows(removedFiles),
                ),
            ),
      );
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
      const [selected, setSelected] = React.useState(null);
      const preferred = options.includes(defaults[kind])
        ? defaults[kind]
        : (options[0] ?? custom);
      const selection =
        selected === custom || options.includes(selected)
          ? selected
          : preferred;
      const id = `ngds-${kind}`;
      const choices = options.map((value) => {
        const [description, label] = value.split(":");
        return { value, label, description };
      });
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
            onChange: ({ value }) => setSelected(value),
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

    const workerResourceFields = [
      {
        key: "worker_cpu_cores",
        label: "CPU 코어",
        defaultValue: 1,
        input: { min: 0.001, step: 0.001 },
      },
      {
        key: "worker_memory_mib",
        label: "메모리 (MiB)",
        defaultValue: 1024,
        input: { step: 1 },
      },
      {
        key: "worker_threads",
        label: "PyTorch 스레드",
        defaultValue: 1,
        input: { step: 1, max: 2147483647 },
      },
    ];

    function nodeResourceName(node, key) {
      return `${node}:${key}`;
    }

    function workerResourceSummary(settings = {}) {
      const [cpu, memory, threads] = workerResourceFields.map(
        ({ key, defaultValue }) => settings[key] ?? defaultValue,
      );
      return `CPU ${cpu}코어 · 메모리 ${memory}MiB · PyTorch ${threads}스레드`;
    }

    function eventLoadPercent(pattern, event) {
      const load = event.load_percent ?? pattern.load_percent;
      return Number.isInteger(load) && load >= 1 && load <= 100 ? load : null;
    }

    function patternLoadLabel(pattern) {
      const loads = pattern.events.map((event) =>
        eventLoadPercent(pattern, event),
      );
      if (!loads.length || loads.includes(null)) return "기록 없음";
      const min = Math.min(...loads);
      const max = Math.max(...loads);
      return min === max ? `${min}%` : `${min}–${max}%`;
    }

    function PatternTimeline({ pattern, nodes, observed }) {
      const h = React.createElement;
      const theme = useTheme2();
      const targets = [...new Set(pattern.events.map((event) => event.node))];
      const included = (event) => !nodes || nodes.includes(event.node);
      const labels = {
        display: "grid",
        gridTemplateColumns: "minmax(90px, 160px) minmax(0, 1fr)",
        gap: 12,
      };

      return h(
        "div",
        { style: { display: "grid", gap: 8 } },
        h(
          "div",
          { style: labels, "aria-hidden": true },
          h("span", null, "노드"),
          h(
            "div",
            {
              style: {
                ...hint,
                display: "flex",
                justifyContent: "space-between",
              },
            },
            ...[0, 25, 50, 75, 100].map((value) =>
              h("span", { key: value }, `${value}%`),
            ),
          ),
        ),
        ...targets.map((node) =>
          h(
            "div",
            { key: node, style: labels, "aria-hidden": true },
            h("span", { style: { overflowWrap: "anywhere" } }, node),
            h(
              "div",
              {
                style: {
                  position: "relative",
                  minHeight: 18,
                  border: line,
                  borderRadius: 4,
                  background:
                    "repeating-linear-gradient(to right, transparent 0, transparent calc(25% - 1px), rgba(128,128,128,0.25) calc(25% - 1px), rgba(128,128,128,0.25) 25%)",
                },
              },
              ...pattern.events
                .filter((event) => event.node === node)
                .map((event) =>
                  h("span", {
                    key: event.id,
                    style: {
                      position: "absolute",
                      left: `${event.start_percent}%`,
                      width: `${event.end_percent - event.start_percent}%`,
                      top: 2,
                      bottom: 2,
                      borderRadius: 3,
                      background: included(event)
                        ? theme.colors.primary.main
                        : theme.colors.text.disabled,
                      opacity: included(event) ? 1 : 0.6,
                    },
                  }),
                ),
            ),
          ),
        ),
        h(
          "ul",
          { style: { margin: "4px 0 0", paddingLeft: 20 } },
          ...pattern.events.map((event) => {
            const applied = observed?.find(({ id }) => id === event.id);
            let status = included(event) ? "" : " · 미선택 노드";
            if (applied) {
              status = ` · 적용 스텝 ${number.format(applied.start_step + 1)}–${number.format(applied.end_step)} (${number.format(applied.steps)}개 관측)`;
            } else if (observed && included(event)) {
              status = " · 적용 기록 없음";
            }
            const load = eventLoadPercent(pattern, event);
            return h(
              "li",
              { key: event.id },
              `${event.node} · ${event.start_percent}–${event.end_percent}% · CPU 부하 ${load === null ? "기록 없음" : `${load}%`}${status}`,
            );
          }),
        ),
      );
    }

    const patternRanges = [
      {
        title: "발생 횟수",
        description:
          "한 번의 학습에서 발생할 이벤트 수를 범위 안에서 뽑아요. 각 이벤트의 대상도 전체 컴퓨팅 노드에서 뽑아요.",
        fields: [
          ["min_events", "최소 횟수", 1, 1, 16],
          ["max_events", "최대 횟수", 3, 1, 16],
        ],
      },
      {
        title: "시작 위치",
        description:
          "전체 스텝 중 몇 %를 마친 뒤 부하를 시작할지 정해요. 25%는 1,580스텝 중 395스텝을 마친 시점이에요.",
        fields: [
          ["start_min_percent", "가장 이른 시작 (%)", 20, 0, 99],
          ["start_max_percent", "가장 늦은 시작 (%)", 75, 0, 99],
        ],
      },
      {
        title: "지속 길이",
        description:
          "전체 학습 스텝 대비 이벤트의 길이예요. 10%는 1,580스텝 학습에서 약 158스텝에 해당해요.",
        fields: [
          ["min_duration_percent", "최소 지속 길이 (%)", 6, 1, 100],
          ["max_duration_percent", "최대 지속 길이 (%)", 12, 1, 100],
        ],
      },
      {
        title: "CPU 부하 강도",
        description:
          "75%면 부하 프로세스가 20ms 주기 중 15ms 동안 CPU 사용을 시도하고 나머지 시간에는 쉬어요. 실제 학습 속도는 Worker의 CPU 제한과 다른 작업의 영향을 받아요.",
        fields: [
          ["min_load_percent", "최소 강도 (%)", 60, 1, 100],
          ["max_load_percent", "최대 강도 (%)", 90, 1, 100],
        ],
      },
    ];

    function TestPatterns() {
      const h = React.createElement;
      const [patterns, setPatterns] = React.useState(null);
      const [error, setError] = React.useState("");
      const [busy, setBusy] = React.useState(false);
      const [expanded, setExpanded] = React.useState(null);
      const importInput = React.useRef(null);

      async function refresh() {
        const view = await request("/test-patterns");
        setPatterns(view.patterns);
      }

      React.useEffect(() => {
        refresh().catch((failure) => setError(failure.message));
      }, []);

      async function manage(path, payload) {
        setError("");
        setBusy(true);
        try {
          const result = await request(path, payload);
          await refresh();
          if (result.id) setExpanded(result.id);
          return true;
        } catch (failure) {
          setError(failure.message);
          return false;
        } finally {
          setBusy(false);
        }
      }

      async function submit(event) {
        event.preventDefault();
        const form = event.currentTarget;
        const fields = new FormData(form);
        const payload = { name: fields.get("name").trim() };
        for (const [key, value] of fields) {
          if (key !== "name" && value !== "") payload[key] = Number(value);
        }
        if (await manage("/test-patterns", payload)) form.reset();
      }

      async function importFile(event) {
        const [file] = event.currentTarget.files;
        event.currentTarget.value = "";
        if (!file) return;
        if (file.size > 128 * 1024) {
          setError("128 KiB 이하의 테스트 패턴 JSON을 선택하세요.");
          return;
        }
        let pattern;
        try {
          pattern = JSON.parse(await file.text());
        } catch {
          setError("파일을 읽을 수 없어요. 테스트 패턴 JSON을 확인하세요.");
          return;
        }
        await manage("/test-patterns/import", pattern);
      }

      const numericField = ([name, label, value, min, max], description) =>
        h(
          Field,
          {
            key: name,
            label,
            description,
            htmlFor: `pattern-${name}`,
            noMargin: true,
          },
          h(Input, {
            id: `pattern-${name}`,
            name,
            type: "number",
            min,
            max,
            defaultValue: value,
            required: value !== undefined,
            disabled: busy,
          }),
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
              justifyContent: "space-between",
              alignItems: "center",
              flexWrap: "wrap",
              gap: 12,
              marginBottom: 20,
            },
          },
          h("h1", { style: { margin: 0 } }, "테스트 패턴"),
          h(
            "div",
            { style: { display: "flex", flexWrap: "wrap", gap: 8 } },
            h("input", {
              type: "file",
              accept: ".json,application/json",
              ref: importInput,
              hidden: true,
              onChange: importFile,
            }),
            h(
              Button,
              {
                type: "button",
                variant: "secondary",
                disabled: busy,
                onClick: () => importInput.current.click(),
              },
              "패턴 가져오기",
            ),
            h(
              LinkButton,
              {
                variant: "secondary",
                href: `${config.appSubUrl}/a/ngds-training-app`,
              },
              "학습 실행",
            ),
          ),
        ),
        error &&
          h(Alert, { severity: "error", title: "테스트 패턴 오류" }, error),
        h(
          "form",
          {
            onSubmit: submit,
            style: { ...panel, display: "grid", gap: 16, marginBottom: 28 },
          },
          h(
            "div",
            { style: columns(300) },
            h(
              Field,
              {
                label: "패턴 이름",
                htmlFor: "ngds-pattern-name",
                noMargin: true,
              },
              h(Input, {
                id: "ngds-pattern-name",
                name: "name",
                required: true,
                maxLength: 100,
                disabled: busy,
              }),
            ),
            numericField(
              ["seed", "랜덤 seed (선택)", undefined, 0, 4294967295],
              "같은 노드 목록과 설정에 같은 seed를 입력하면 같은 패턴이 생성돼요.",
            ),
          ),
          h(
            "div",
            { style: columns(360) },
            ...patternRanges.map(({ title, description, fields }) =>
              h(
                "fieldset",
                { key: title, style: { ...panel, margin: 0, minWidth: 0 } },
                h(
                  "legend",
                  { style: { padding: "0 5px", fontWeight: 600 } },
                  title,
                ),
                h("p", { style: { ...hint, margin: "0 0 12px" } }, description),
                h(
                  "div",
                  { style: columns(125) },
                  ...fields.map((field) => numericField(field)),
                ),
              ),
            ),
          ),
          h(
            "div",
            null,
            h(Button, { type: "submit", disabled: busy }, "패턴 생성"),
          ),
        ),
        h("h2", { style: { fontSize: "1.125rem" } }, "저장된 패턴"),
        patterns === null &&
          !error &&
          h("p", { role: "status" }, "불러오는 중"),
        patterns?.length === 0 &&
          h("p", { style: hint }, "저장된 패턴이 없어요."),
        ...(patterns ?? []).map((pattern) =>
          h(
            "details",
            {
              key: pattern.id,
              open: expanded === pattern.id,
              onToggle: (event) => {
                if (event.currentTarget.open) setExpanded(pattern.id);
                else
                  setExpanded((current) =>
                    current === pattern.id ? null : current,
                  );
              },
              style: { ...panel, marginBottom: 12 },
            },
            h(
              "summary",
              { style: { cursor: "pointer", overflowWrap: "anywhere" } },
              h("strong", null, pattern.name),
              ` · ${pattern.events.length}회 · CPU 부하 ${patternLoadLabel(pattern)} · seed ${pattern.seed}`,
            ),
            h(
              "div",
              { style: { margin: "12px 0" } },
              h(PatternTimeline, { pattern }),
            ),
            h(
              "div",
              { style: { display: "flex", flexWrap: "wrap", gap: 8 } },
              h(
                Button,
                {
                  type: "button",
                  size: "sm",
                  variant: "secondary",
                  onClick: () =>
                    saveFile(
                      `${pattern.id}.json`,
                      JSON.stringify(pattern, null, 2),
                      "application/json",
                    ),
                },
                "패턴 내보내기",
              ),
              h(
                Button,
                {
                  type: "button",
                  size: "sm",
                  variant: "destructive",
                  disabled: busy,
                  onClick: () => {
                    if (
                      window.confirm(`“${pattern.name}” 패턴을 삭제할까요?`)
                    ) {
                      manage(`/test-patterns/${pattern.id}/delete`, {});
                    }
                  },
                },
                "패턴 삭제",
              ),
            ),
          ),
        ),
      );
    }

    function Training() {
      const h = React.createElement;
      const theme = useTheme2();
      const [data, setData] = React.useState(null);
      const [readError, setReadError] = React.useState("");
      const [error, setError] = React.useState("");
      const [pending, setPending] = React.useState(false);
      const [device, setDevice] = React.useState("cpu");
      const [checkpointEnabled, setCheckpointEnabled] = React.useState(true);
      const [patternId, setPatternId] = React.useState(null);
      const [nodes, setNodes] = React.useState([]);
      const canManage = config.bootData.user.orgRole === "Admin";

      async function refresh() {
        try {
          setData(await request("/runs"));
          setReadError("");
        } catch (failure) {
          setReadError(failure.message);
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
        const nodeResources = {};
        for (const node of nodes) {
          const overrides = {};
          for (const { key } of workerResourceFields) {
            const value = form.get(nodeResourceName(node, key));
            if (value !== null && value !== "") overrides[key] = Number(value);
          }
          if (Object.keys(overrides).length) nodeResources[node] = overrides;
        }
        change("/runs", {
          task: form.get("task").trim(),
          calculator: form.get("calculator").trim(),
          device,
          nodes,
          epochs: Number(form.get("epochs")),
          global_batch_size: Number(form.get("batch")),
          checkpoint_enabled: checkpointEnabled,
          ...(selectedPattern ? { test_pattern_id: selectedPattern.id } : {}),
          ...(Object.keys(nodeResources).length
            ? { node_resources: nodeResources }
            : {}),
        });
      }

      if (!data) {
        return h(
          "main",
          { style: { padding: 24 } },
          readError
            ? h(
                Alert,
                { severity: "error", title: "학습 상태 조회 실패" },
                readError,
              )
            : h("p", { role: "status" }, "불러오는 중"),
        );
      }

      const selectedPattern = data.test_patterns?.find(
        ({ id }) => id === patternId,
      );
      const nodeMap = new Map(data.nodes.map((node) => [node.name, node]));
      const group = nodes.length ? nodeMap.get(nodes[0])?.gpu_group : null;
      const cleanupPending = data.runs.some((run) => run.cleanup_pending);
      const blocked =
        pending ||
        cleanupPending ||
        data.runs.some((run) => active.has(run.status));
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
            onInvalidCapture: (event) => {
              const settings = event.target.closest("details");
              if (settings) settings.open = true;
            },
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
            h(
              "div",
              { style: { marginTop: 16 } },
              h(Checkbox, {
                label: "중간 체크포인트 저장",
                description: "끄면 재시도 시 처음부터 학습해요.",
                value: checkpointEnabled,
                disabled: blocked,
                onChange: (event) =>
                  setCheckpointEnabled(event.currentTarget.checked),
              }),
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
            h(
              "p",
              { style: { ...hint, margin: "0 0 12px" } },
              `Worker 기본값 · ${workerResourceSummary()}`,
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
                      nodes.includes(node.name) &&
                        h(
                          "details",
                          {
                            style: {
                              borderTop: line,
                              marginTop: 10,
                              paddingTop: 8,
                            },
                          },
                          h(
                            "summary",
                            {
                              style: {
                                cursor: "pointer",
                                width: "fit-content",
                              },
                            },
                            "자원 설정",
                          ),
                          h(
                            "div",
                            { style: { ...columns(130), marginTop: 12 } },
                            ...workerResourceFields.map(
                              ({ key, label, defaultValue, input }) =>
                                h(
                                  "div",
                                  { key },
                                  numberField(
                                    label,
                                    nodeResourceName(node.name, key),
                                    {
                                      ...input,
                                      placeholder: String(defaultValue),
                                    },
                                  ),
                                ),
                            ),
                          ),
                        ),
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
            "section",
            { style: surface },
            h(
              Field,
              {
                label: "테스트 패턴",
                htmlFor: "ngds-run-pattern",
                noMargin: true,
              },
              h(Select, {
                inputId: "ngds-run-pattern",
                options: [
                  { value: "", label: "적용 안 함" },
                  ...(data.test_patterns ?? []).map((pattern) => ({
                    value: pattern.id,
                    label: pattern.name,
                    description: `${pattern.events.length}회 · CPU 부하 ${patternLoadLabel(pattern)} · seed ${pattern.seed}`,
                  })),
                ],
                value: selectedPattern?.id ?? "",
                disabled: blocked,
                onChange: ({ value }) => setPatternId(value),
              }),
            ),
            selectedPattern &&
              h(
                "div",
                { style: { marginTop: 12 } },
                h(PatternTimeline, { pattern: selectedPattern, nodes }),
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
                disabled:
                  blocked || !nodes.length || (patternId && !selectedPattern),
              },
              "학습 시작",
            ),
            h(
              "span",
              { role: "status", style: hint },
              cleanupPending
                ? "이전 실행 리소스 정리 중"
                : patternId && !selectedPattern
                  ? "선택한 테스트 패턴이 삭제됐어요. 패턴을 다시 선택하세요."
                  : nodes.length
                    ? `노드 ${nodes.length}대 선택`
                    : "컴퓨팅 노드를 선택하세요.",
            ),
          ),
        );

      return h(
        "main",
        {
          id: "ngds-training",
          style: {
            width: "100%",
            boxSizing: "border-box",
            maxWidth: 1120,
            padding: "clamp(16px, 3vw, 32px)",
            margin: "0 auto",
          },
        },
        h(
          "style",
          null,
          "#ngds-training input[type=number] { box-sizing: border-box; }",
        ),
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
          canManage &&
            h(
              LinkButton,
              {
                variant: "secondary",
                href: `${config.appSubUrl}/a/ngds-training-app/implementations`,
              },
              "Task·Calculator 파일",
            ),
          canManage &&
            h(
              LinkButton,
              {
                variant: "secondary",
                href: `${config.appSubUrl}/a/ngds-training-app/test-patterns`,
              },
              "테스트 패턴",
            ),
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
        (readError || data.cluster_error) &&
          h(
            Alert,
            { severity: "error", title: "학습 상태 조회 실패" },
            readError || data.cluster_error,
          ),
        error &&
          h(
            Alert,
            {
              severity: "error",
              title: "학습 요청 오류",
            },
            error,
          ),
        form,
        h(
          "div",
          {
            style: {
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              flexWrap: "wrap",
              gap: 8,
              marginBottom: 8,
            },
          },
          h("h2", { style: { ...sectionTitle, margin: 0 } }, "실행 기록"),
          data.runs.some(canExportMetrics) &&
            h(MetricsExportLink, { size: "sm" }),
        ),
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
              h("strong", null, runLabel(run)),
              ` · ${run.calculator} · ${run.device === "cuda" ? "GPU" : "CPU"}`,
              h("span", { style: hint }, ` · ${run.id}`),
            ),
            h(
              "p",
              null,
              `노드 ${run.nodes.join(", ")} · 등록 ${run.registered.length}/${run.nodes.length}`,
            ),
            run.settings?.node_resources
              ? h(
                  "ul",
                  { style: { paddingLeft: 20 } },
                  ...run.nodes.map((node) =>
                    h(
                      "li",
                      { key: node },
                      `${node} · ${workerResourceSummary({
                        ...run.settings,
                        ...run.settings.node_resources[node],
                      })}`,
                    ),
                  ),
                )
              : h("p", null, `Worker당 ${workerResourceSummary(run.settings)}`),
            h(RunSettings, { run }),
            run.test_pattern &&
              h(
                "details",
                { style: { ...panel, marginTop: 8 } },
                h(
                  "summary",
                  { style: { cursor: "pointer" } },
                  `테스트 패턴 · ${run.test_pattern.name}`,
                ),
                h(
                  "div",
                  { style: { marginTop: 12 } },
                  h(PatternTimeline, {
                    pattern: run.test_pattern,
                    nodes: run.nodes,
                    observed: run.attempts?.at(-1)?.test_pattern_observed,
                  }),
                ),
              ),
            h(RunProgress, { run }),
            h(BenchmarkResults, { run }),
            h(
              "div",
              {
                style: {
                  display: "flex",
                  gap: 8,
                  flexWrap: "wrap",
                  marginTop: 8,
                },
              },
              h(
                Button,
                {
                  variant: "secondary",
                  size: "sm",
                  type: "button",
                  onClick: () =>
                    saveFile(
                      `${run.id}.json`,
                      JSON.stringify(run, null, 2),
                      "application/json",
                    ),
                },
                "실행 기록 내보내기",
              ),
              canExportMetrics(run) &&
                h(MetricsExportLink, { runId: run.id, size: "sm" }),
              canManage &&
                !active.has(run.status) &&
                !run.cleanup_pending &&
                h(
                  Button,
                  {
                    variant: "destructive",
                    size: "sm",
                    type: "button",
                    disabled: pending,
                    onClick: () => {
                      if (
                        window.confirm(
                          `${run.id} 실행 기록과 결과 파일을 삭제할까요?`,
                        )
                      )
                        change(`/runs/${run.id}/delete`, {});
                    },
                  },
                  "실행 기록 삭제",
                ),
            ),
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
        const Root = () => {
          const page = window.location.pathname
            .split("/")
            .filter(Boolean)
            .at(-1);
          const component =
            {
              implementations: Implementations,
              "test-patterns": TestPatterns,
            }[page] ?? Training;
          return React.createElement(component);
        };
        exports("plugin", new AppPlugin().setRootPage(Root));
      },
    };
  },
);
