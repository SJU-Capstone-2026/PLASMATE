/* global document, fetch, URL, setInterval */
"use strict";

const number = new Intl.NumberFormat("ko-KR");
const date = new Intl.DateTimeFormat("ko-KR", {
  timeZone: "Asia/Seoul", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit",
});
const statuses = {
  eligible: "검증 통과", below_threshold: "기준 미달", no_change: "수정 보류",
  no_editable_failures: "수정 대상 없음", error: "실행 오류",
};
const failedSplits = {learning: "학습 미달", evaluation: "평가 미달"};
const arms = {
  "learning-candidate": "학습용 · 수정본", "evaluation-original": "평가용 · 기존본",
  "evaluation-candidate": "평가용 · 수정본",
};
const phases = {
  PLAN_INITIAL: "최초 계획", REPLAN: "재계획", PLAN_REVIEW: "계획 검토 (Decisions)",
  COMPOSE: "답변 생성", REVIEW: "답변 검토", PARTIAL_COMPOSE: "부분 답변",
  ANSWER_REWRITE: "답변 재작성", EDITOR: "지시문 수정",
};
const content = document.querySelector("#content");
const runsPanel = document.querySelector("#runs");
const error = document.querySelector("#error");
const connection = document.querySelector("#connection");
let baseline, run, selected = "baseline", historyKey, history = [], armName;
let loading = false;
let detailVersion = 0;

function el(tag, cls = "", ...children) {
  const node = document.createElement(tag);
  node.className = cls;
  node.append(...children);
  return node;
}

function stamp(value) {
  return value && Number.isFinite(Date.parse(value)) ? date.format(Date.parse(value)) + " KST" : "시간 미기록";
}

function evaluationMeta(data) {
  return [data.planner, data.effort, stamp(data.startedAt)].filter(Boolean).join(" · ");
}

function percent(passed, total) {
  return total ? (100 * passed / total).toLocaleString("ko-KR", {maximumFractionDigits: 1}) + "%" : "—";
}

function metric(label, value, caption) {
  return el("div", "metric", el("span", "", label), el("strong", "", value), el("small", "", caption));
}

function scores(data, headline, meta, selector) {
  const score = data.score;
  const bars = Object.entries(score.steps).map(([step, row]) => {
    const bar = el("progress");
    bar.max = row.trials;
    bar.value = row.firstPass;
    bar.setAttribute("aria-label", step + "스텝 최초 계획 통과율");
    return el("div", "bar", el("span", "", step + "스텝"), bar,
      el("span", "num", row.firstPass + "/" + row.trials));
  });
  const title = el("div", "score-title", el("h2", "", headline), el("p", "", meta));
  const overview = el("div", "score-hero",
    selector ? el("div", "score-heading", title, selector) : title,
    el("div", "metrics", metric("최초 계획 통과율", percent(score.firstPass, score.trials),
      score.firstPass + " / " + score.trials + "문항"),
    metric("최종 검증 통과율", percent(score.finalPass, score.trials),
      score.finalPass + " / " + score.trials + "문항"),
    metric("평가 문항", number.format(score.trials), "일반 V2")));
  if (!bars.length) return overview;
  return el("div", "overview", overview,
    el("section", "card breakdown", el("h2", "", "스텝별 최초 계획"), ...bars));
}

function table(headers, rows, label) {
  const head = el("thead", "", el("tr", "", ...headers.map(label => {
    const th = el("th", "", label);
    th.scope = "col";
    return th;
  })));
  const body = el("tbody", "", ...rows.map(([name, ...values]) => {
    const th = el("th", "", name);
    th.scope = "row";
    return el("tr", "", th, ...values.map(value => el("td", "num", value)));
  }));
  const data = el("table", "", head, body);
  data.setAttribute("aria-label", label);
  return el("div", "table-wrap", data);
}

function stepRecheckDetails(rechecks, step, change) {
  const cases = (rechecks ?? []).filter(row => row.steps === step);
  if (!cases.length) return [];
  const reproduced = cases.filter(row => row.repeatedErrors.length).length;
  const notReproduced = cases.length - reproduced;
  const status = el("span", "step-recheck", "회귀 실패 " + cases.length + "건 중 핵심 회귀 ");
  if (notReproduced) status.append(el("strong", "", "미재현 " + notReproduced + "건"));
  if (reproduced) {
    status.append(notReproduced ? " · " : "", el("strong", "", "재현 " + reproduced + "건"));
  }

  // Completed rechecks include every new first-plan failure in this step.
  const gained = change === null ? null : change + cases.length;
  if (gained === null || gained < 0) return [status];
  const changes = el("span", "step-changes",
    "새 통과 " + (gained > 0 ? "+" : "") + gained + " · 회귀 실패 -" + cases.length);
  return [changes, status];
}

function stepComparison(round) {
  const splits = ["learning", "evaluation"];
  const title = "수정본 스텝별 최초 계획 통과";
  const rows = [1, 2, 3, 4].map(step => [step + "스텝", ...splits.map(split => {
    const compared = round.splits[split]?.steps?.[step];
    const change = compared ? compared.candidatePass - compared.basePass : null;
    let score;
    if (compared) {
      const direction = change > 0 ? "increase" : change < 0 ? "decrease" : "unchanged";
      const delta = "(" + (change > 0 ? "+" : "") + change + ")";
      score = el("span", "step-score", compared.candidatePass + "/" + compared.trials + " ",
        el("span", "step-delta " + direction, delta));
    } else {
      const row = round.arms[split + "-candidate"]?.score.steps?.[step];
      if (!row?.trials) return "—";
      score = el("span", "step-score", row.firstPass + "/" + row.trials);
    }
    const details = stepRecheckDetails(round.regressionRechecks?.[split], step, change);
    return details.length ? el("span", "step-result", score, " ", ...details) : score;
  })]);
  if (rows.every(([, learning, evaluation]) => learning === "—" && evaluation === "—")) return null;

  const comparison = round.baselineRound ? `자동개선 ${round.baselineRound}회 대비`
    : round.round === 1 ? "초기 기준본 대비" : "기준본 회차 미기록";
  return el("section", "card", el("h2", "", title),
    el("p", "note", el("strong", "", comparison), " · 괄호 안 ±는 이 기준본 대비 증감입니다."),
    table(["스텝", "학습용", "평가용"], rows, title));
}

function usage(data, editor) {
  const tools = Object.entries(data?.tools ?? {}).sort((a, b) => b[1].calls - a[1].calls);
  const skills = el("section", "card", el("h2", "", "스킬 실행"),
    el("p", "note", "실행 기록 기준입니다. 검색 결과 0건은 정상 실행으로 집계합니다."));
  if (tools.length) {
    skills.append(table(["스킬", "호출", "성공", "성공률", "부분", "실패", "미확인", "평균 실행 시간"],
      tools.map(([name, row]) => [name, number.format(row.calls), number.format(row.successes),
        percent(row.successes, row.calls), number.format(row.partial), number.format(row.failed),
        number.format(row.unknown), row.timed ? number.format(Math.round(row.milliseconds / row.timed)) + " ms" : "—"]),
      "도구별 실행 지표"),
    el("p", "note foot", "실행 시간은 계측된 호출의 평균입니다. — 표시는 시간 기록이 없는 항목입니다."));
  } else {
    skills.append(el("p", "empty", "저장된 평가 실행 기록이 없습니다."));
  }
  const allModels = {...data?.models};
  if (editor) allModels.EDITOR = editor.tokens;
  const tokens = el("section", "card", el("h2", "", "모델 토큰"),
    el("p", "note", "계획과 검토처럼 개별 모델 호출에서 기록된 값을 집계합니다."));
  const rows = Object.entries(allModels).map(([name, row]) => [phases[name] || name, number.format(row.calls),
    row.measured ? number.format(row.input) : "—", row.measured ? number.format(row.output) : "—",
    row.measured + " / " + row.calls]);
  tokens.append(rows.length ? table(["모델 단계", "호출", "입력", "출력", "측정 건수"], rows, "모델 단계별 토큰")
    : el("p", "empty", "저장된 모델 호출 기록이 없습니다."));
  return el("div", "usage", skills, tokens);
}

function promptEvidence(editor) {
  const card = el("section", "card evidence", el("h2", "", "지시문 수정 기록"));
  if (!editor) {
    card.append(el("p", "note", "이 회차에는 수정용 LLM 호출 기록이 없습니다."));
    return card;
  }
  const about = [editor.model, editor.effort].filter(Boolean).join(" · ");
  if (about) card.append(el("p", "note", about));
  if (editor.section) card.append(el("h3", "", editor.section));
  if (editor.rule_id) card.append(el("p", "note", el("code", "", editor.rule_id)));
  if (editor.reason) card.append(el("p", "reason", editor.reason));
  if (editor.error) card.append(el("p", "reason", editor.error));
  const evidence = [editor.failure_ids?.length ? "실패 근거 " + editor.failure_ids.join(", ") : "",
    editor.success_ids?.length ? "성공 근거 " + editor.success_ids.join(", ") : ""].filter(Boolean);
  if (evidence.length) card.append(el("p", "note", evidence.join(" · ")));
  if (editor.before != null && editor.after != null) {
    card.append(el("div", "diff", el("section", "before", el("h3", "", "수정 전"), el("pre", "", editor.before)),
      el("section", "after", el("h3", "", "수정 후"), el("pre", "", editor.after))));
  }
  const details = el("details", "packet", el("summary", "", "수정용 LLM 입력 보기"),
    el("h3", "", "편집 지침"), el("pre", "", editor.instructions),
    el("h3", "", "전송 데이터"), el("pre", "", JSON.stringify(editor.input, null, 2)));
  card.append(details);
  return card;
}

function diagnosticCards(diagnostics) {
  return Object.values(diagnostics ?? {}).map(summary => {
    const label = summary.case + " 최초 계획 반복 비교";
    return el("section", "card", el("h2", "", label),
      el("p", "note", stamp(summary.finishedAt) + " · Luna low · Decisions 활성화"),
      table(["지시문", "최초 통과", "forward_lookup 오선택", "Decisions 지적", "Decisions 후 복구", "기타 재계획 복구", "최종 통과"],
        Object.entries(summary.arms).map(([name, row]) => [
          name === "round1" ? "1회차 수정본" : "2회차 수정본",
          row.firstPass + "/" + row.trials, String(row.forwardLookup), String(row.decisionsFlagged),
          String(row.decisionRecovered), String(row.otherRecovered ?? 0), row.finalPass + "/" + row.trials,
        ]), label));
  });
}

function regressionCards(rechecks) {
  return Object.entries(rechecks ?? {}).map(([split, rows]) => {
    const title = (split === "learning" ? "학습용" : "평가용") + " 회귀 재검증";
    const confirmed = rows.filter(row => row.repeatedErrors.length).length;
    return el("section", "card", el("h2", "", title),
      el("p", "note", rows.length + "문항 재검증 · 핵심 회귀 " + confirmed + "건"),
      ...(rows.length ? [table(["문항", "기준본 최초 통과", "수정본 최초 통과", "반복 오류"],
        rows.map(row => [row.case, row.basePass + "/" + row.trialsPerArm, row.candidatePass + "/" + row.trialsPerArm,
          row.repeatedErrors.map(error => error.check + " " + error.trials + "회").join(", ") || "—"]), title)] : []));
  });
}

function renderBaseline() {
  content.replaceChildren(scores(baseline, "학습용 기준 평가", evaluationMeta(baseline)),
  usage(baseline), promptEvidence(null));
}

function statusLabel(row) {
  if (row.status === "below_threshold") {
    const failed = row.failedSplit ?? Object.keys(row.splits ?? {}).find(split => !row.splits[split].passed);
    return failedSplits[failed] ?? statuses.below_threshold;
  }
  return statuses[row.status] ?? row.status;
}

function failureText(reason) {
  switch (reason.code) {
    case "minimum_gain":
      return "최초 계획 통과 건수 증감 " + (reason.actual > 0 ? "+" : "") + reason.actual
        + "문항 · 최소 +" + reason.required + "문항 필요";
    case "single_step_regression":
      return "1스텝 회귀 " + reason.cases.length + "문항 · " + reason.cases.join(", ");
    case "confirmed_regression":
      return "반복 핵심 회귀 " + reason.cases.length + "문항 · " + reason.cases.join(", ");
    default:
      return "";
  }
}

function validationCriteria(criteria) {
  const rows = Object.entries(criteria ?? {}).map(([split, rule]) => {
    const regression = rule.regression === "confirmed_regression" ? "반복 핵심 회귀 0건" : "1스텝 회귀 0건";
    return el("p", "", el("strong", "", split === "learning" ? "학습용" : "평가용"),
      " · 최초 계획 +" + rule.minimumGain + "문항 이상 · " + regression);
  });
  return rows.length ? el("section", "criteria", el("h3", "", "통과 기준"), ...rows) : null;
}

function renderRun() {
  const review = el("section", "card", el("div", "run-title", el("h2", "", "자동개선 결과"),
    el("span", "pill " + (run.status === "eligible" ? "success" : ""), statusLabel(run))),
    el("p", "note", stamp(run.finishedAt)));
  const comparisons = Object.entries(run.splits).map(([name, row]) => [name === "learning" ? "학습용" : "평가용",
    row.basePass + "/" + row.trials, row.candidatePass + "/" + row.trials, row.passed ? "통과" : "미달"]);
  if (comparisons.length) {
    review.append(table(["문항 세트", "기존본 최초 통과", "수정본 최초 통과", "검증"], comparisons, "원본과 수정본 비교"));
  }
  const criteria = validationCriteria(run.criteria);
  if (criteria) review.append(criteria);
  const reasons = (run.failureReasons ?? []).map(failureText).filter(Boolean);
  if (reasons.length) {
    review.append(el("ul", "reason", ...reasons.map(text => el("li", "", text))));
  }
  if (run.pullRequest) {
    try {
      const url = new URL(run.pullRequest);
      if (url.origin === "https://github.com") {
        const link = el("a", "pr-link", "GitHub PR 열기");
        link.href = url.href;
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        review.append(link);
      }
    } catch {
      // The evaluation data may predate PR support.
    }
  }
  if (run.publicationError) review.append(el("p", "note", "PR 게시 오류 · " + run.publicationError));
  const options = Object.keys(run.arms);
  if (!options.includes(armName)) armName = options[0];
  let selector;
  if (options.length) {
    const select = el("select", "", ...options.map(key => {
      const option = el("option", "", arms[key]);
      option.value = key;
      return option;
    }));
    select.value = armName;
    select.addEventListener("change", () => {
      armName = select.value;
      renderRun();
      content.querySelector(".arm select").focus();
    });
    selector = el("label", "arm", "지표 보기 ", select);
  }
  const arm = run.arms[armName];
  const steps = stepComparison(run);
  const summary = arm ? [scores(arm, arms[armName], evaluationMeta(arm), selector)] : [];
  content.replaceChildren(review, ...(steps ? [steps] : []), ...summary, usage(arm, run.editor), promptEvidence(run.editor),
    ...regressionCards(run.regressionRechecks), ...diagnosticCards(run.diagnostics));
}

function renderHistory() {
  const entries = [{id: "baseline", title: "학습용 기준 평가", when: baseline?.startedAt}, ...history.map(row => ({
    id: row.id, title: row.round ? "자동개선 " + row.round + "회 · " + statusLabel(row)
      : statusLabel(row), when: row.finishedAt,
  }))];
  runsPanel.replaceChildren(...entries.map(item => {
    const button = el("button", "run-entry", el("span", "", item.title), el("small", "", stamp(item.when)));
    button.type = "button";
    button.dataset.run = item.id;
    button.setAttribute("aria-pressed", String(selected === item.id));
    button.addEventListener("click", () => selectRun(item.id));
    return button;
  }));
}

async function get(path) {
  const response = await fetch(path);
  if (!response.ok) throw new Error("Request failed");
  return response.json();
}

async function selectRun(id) {
  const version = ++detailVersion;
  selected = id;
  armName = undefined;
  for (const button of runsPanel.querySelectorAll("button")) {
    button.setAttribute("aria-pressed", String(button.dataset.run === id));
  }
  content.setAttribute("aria-busy", "true");
  error.hidden = true;
  try {
    if (id === "baseline") {
      renderBaseline();
    } else {
      const result = await get("/api/runs/" + id);
      if (version !== detailVersion) return;
      run = result;
      renderRun();
    }
  } catch {
    if (version !== detailVersion) return;
    error.textContent = "회차를 불러올 수 없습니다. 다시 선택하거나 새로고침하세요.";
    error.hidden = false;
    content.replaceChildren();
  } finally {
    if (version === detailVersion) content.setAttribute("aria-busy", "false");
  }
}

async function refresh() {
  if (loading) return;
  loading = true;
  try {
    const [index, firstBaseline] = await Promise.all([get("/api/runs"), baseline ? null : get("/api/baseline")]);
    if (firstBaseline) baseline = firstBaseline;
    const nextKey = JSON.stringify(index);
    if (nextKey !== historyKey) {
      const old = history.find(row => row.id === selected);
      history = index;
      historyKey = nextKey;
      renderHistory();
      const updated = history.find(row => row.id === selected);
      if (firstBaseline || (updated?.updatedAt || updated?.finishedAt) !== (old?.updatedAt || old?.finishedAt)) {
        await selectRun(selected);
      }
    } else if (!content.firstChild) {
      await selectRun(selected);
    }
    connection.replaceChildren(el("span", "dot"), "자동 갱신 중");
    connection.classList.remove("disconnected");
  } catch {
    connection.replaceChildren(el("span", "dot"), "연결 끊김");
    connection.classList.add("disconnected");
    if (!content.firstChild) {
      error.textContent = "관리자 서버에 연결할 수 없습니다.";
      error.hidden = false;
    }
    content.setAttribute("aria-busy", "false");
  } finally {
    loading = false;
  }
}

document.querySelector("#refresh").addEventListener("click", refresh);
refresh();
setInterval(refresh, 5000);
