import { useCallback, useMemo, useRef, useState, type ReactNode } from "react";
import { ArrowRight, ChevronDown } from "lucide-react";
import type { InterfaceContract, ProjectDetailResponse, UnifiedSpec } from "../types/api";
import { memberLabel, roleLabel } from "../utils/format";
import { ReviewBadge, ReviewNav, ReviewSearch } from "./ReviewPage";

type Section = "clauses" | "criteria" | "reviews" | "contracts";
type Jump = (section: Section, id: string, filter?: string) => void;
interface RecordsProps {
  detail: ProjectDetailResponse;
  spec: UnifiedSpec;
  historical: boolean;
  onEvidence?: (criterion: string) => void;
}
interface RecordRow {
  key: string;
  id?: string;
  title: string;
  meta: string;
  badge?: ReactNode;
  filter?: string;
  related?: string[];
  terms: string[];
  body: ReactNode;
}

function Field({label, children}: {label: string; children: ReactNode}) {
  return <div className="spec-field"><dt>{label}</dt><dd>{children}</dd></div>;
}

function Examples({contract}: {contract: InterfaceContract}) {
  return <div className="spec-examples">
    {(["normal", "error"] as const).map(kind => {
      const examples = contract.examples.filter(item => item.kind === kind);
      return <section key={kind}>
        <h2>{kind === "normal" ? "正常样例" : "异常样例"}</h2>
        {!examples.length && <p>未提供样例</p>}
        {examples.map((example, i) => <div key={i}>
          <strong>{example.name}</strong>
          {example.notes && <p>{example.notes}</p>}
          <pre><code>{JSON.stringify({input: example.request_or_input, expected: example.expected_output}, null, 2)}</code></pre>
        </div>)}
      </section>;
    })}
  </div>;
}

function contractRows(spec: UnifiedSpec, person: (id: string) => string): RecordRow[] {
  const rows: RecordRow[] = spec.contracts.map(contract => {
    const {provider_instance_id, consumer_instance_ids} = contract;
    const provider = person(provider_instance_id);
    const consumers = consumer_instance_ids.map(person).join("、");
    return {
      key: "interface-" + contract.contract_id, id: contract.contract_id, title: contract.title,
      meta: provider + " → " + consumers, filter: "interface",
      terms: [contract.spec_summary, ...contract.examples.map(ex =>
        JSON.stringify([ex.name, ex.notes, ex.request_or_input, ex.expected_output]))],
      body: <>
        <p>{contract.spec_summary}</p>
        <dl><Field label="提供方">{provider}</Field><Field label="消费方">{consumers || "未指定"}</Field></dl>
        <Examples contract={contract}/>
      </>,
    };
  });
  const preservation = spec.preservation_contract;
  if (preservation) {
    const sections = Object.entries({
      保留接口: preservation.preserved_interfaces, 保留行为: preservation.preserved_behaviors,
      允许变更: preservation.allowed_changes, 基线检查: preservation.baseline_checks, 回归检查: preservation.regression_checks,
    });
    rows.push({
      key: "preservation", title: "重构行为保真契约", meta: "接口、行为与回归检查", filter: "preservation",
      terms: sections.flatMap(([label, values]) => [label, ...values]),
      body: <dl>{sections.map(([label, values]) => <Field key={label} label={label}>
        {values.length ? <ul>{values.map((line, i) => <li key={i}>{line}</li>)}</ul> : "未指定"}
      </Field>)}</dl>,
    });
  }
  if (spec.contract_paths?.length) rows.push({
    key: "contract-paths", title: "契约文件范围", meta: spec.contract_paths.length + " 个路径", filter: "path",
    terms: spec.contract_paths,
    body: <ul>{spec.contract_paths.map((path, i) => <li key={i}><code>{path}</code></li>)}</ul>,
  });
  for (const [path, owner] of Object.entries(spec.shared_file_owners)) {
    rows.push({
      key: "shared-" + path, title: path, meta: "共享文件 · " + person(owner), filter: "shared", terms: [],
      body: <dl><Field label="共享文件路径"><code>{path}</code></Field><Field label="唯一写入负责人">{person(owner)}</Field></dl>,
    });
  }
  return rows;
}

export function specRows({detail, spec, historical, onEvidence}: RecordsProps, jump: Jump) {
  const reviews = (detail.spec_reviews[String(spec.version)] ?? []).filter(r => r.spec_version === spec.version);
  const feedbacks = reviews.flatMap(review => review.clause_feedbacks.map(feedback => ({review, feedback})));
  const members = historical ? [] : detail.brief?.selected_members ?? [];
  const orders = detail.view.work_orders.filter(order => order.spec_version === spec.version);
  const roles = new Map([...members, ...orders].map(m => [m.instance_id, m.role_id]));
  for (const review of reviews) roles.set(review.reviewer_instance_id, review.role_id);
  const name = (id: string) => memberLabel(roles.get(id) ?? "", id);
  const person = (id: string) => {
    const label = name(id);
    return label === id ? id : label + "（" + id + "）";
  };
  const clauseNames = new Map(spec.clauses.map(c => [c.clause_id, c.title]));
  const criteriaNames = new Map(spec.acceptance_criteria.map(c => [c.id, c.description]));

  function links(section: "clauses" | "criteria", ids: string[]) {
    const names = section === "clauses" ? clauseNames : criteriaNames;
    const label = section === "clauses" ? "条款" : "验收项";
    return ids.length ? <div className="spec-links">{ids.map(id => names.has(id) ?
      <button type="button" key={id} title={names.get(id)} aria-label={"查看" + label + " " + id}
        onClick={() => jump(section, id)}>{id}<ArrowRight size={13} aria-hidden/></button> : <code key={id}>{id}</code>)}</div> : "无";
  }

  const clauses: RecordRow[] = spec.clauses.map(clause => {
    const {clause_id, owner_instance_id, required_reviewers, related_criteria_ids} = clause;
    const responses = feedbacks.filter(({feedback}) => feedback.clause_id === clause_id);
    const objections = responses.filter(({feedback}) => feedback.decision === "object").length;
    const owner = person(owner_instance_id);
    const reviewers = required_reviewers.map(person).join("、");
    return {
      key: clause_id, id: clause_id, title: clause.title, related: related_criteria_ids,
      meta: [name(owner_instance_id), related_criteria_ids.length + " 项验收", responses.length + " 条评审"].join(" · "),
      filter: objections ? "object" : "", badge: objections > 0 && <ReviewBadge tone="warning">{objections} 条异议</ReviewBadge>,
      terms: [clause.details, owner, reviewers, ...related_criteria_ids.map(id => criteriaNames.get(id) ?? "")],
      body: <>
        <p>{clause.details}</p>
        <dl>
          <Field label="负责人">{owner}</Field><Field label="定向评审者">{reviewers || "无"}</Field>
          <Field label="关联验收项">{links("criteria", related_criteria_ids)}</Field>
          {responses.length > 0 && <Field label="评审意见">
            <button className="review-link" type="button" onClick={() => jump("reviews", clause_id)}>
              查看 {responses.length} 条评审意见<ArrowRight size={14} aria-hidden/>
            </button>
          </Field>}
        </dl>
      </>,
    };
  });
  const criteria: RecordRow[] = spec.acceptance_criteria.map(criterion => {
    const {id, mandatory, description, verifiable_by} = criterion;
    const linked = spec.clauses.filter(c => c.related_criteria_ids.includes(id));
    const owners = members.filter(m => m.deliverable_owner_for.includes(id)).map(m => m.instance_id);
    const related = [...new Set(linked.map(c => c.owner_instance_id))];
    const labels = (owners.length ? owners : related).map(name).join("、");
    const relatedIds = linked.map(c => c.clause_id);
    return {
      key: id, id, title: description, related: relatedIds,
      meta: [labels, linked.length + " 条关联条款"].filter(Boolean).join(" · "),
      filter: mandatory ? "required" : "optional", badge: <ReviewBadge tone={mandatory ? "accent" : "neutral"}>
        {mandatory ? "必选" : "可选"}
      </ReviewBadge>,
      terms: [mandatory ? "必选" : "可选", verifiable_by, roleLabel(verifiable_by), ...owners.map(person),
        ...related.map(person), ...linked.map(c => c.title)],
      body: <dl>
        <Field label="验收方法">{verifiable_by ? roleLabel(verifiable_by) : "未指定"}</Field>
        {owners.length > 0 && <Field label="交付负责人">{owners.map(person).join("、")}</Field>}
        {related.length > 0 && <Field label="条款负责人">{related.map(person).join("、")}</Field>}
        <Field label="关联条款">{links("clauses", relatedIds)}</Field>
        {!historical && onEvidence && <Field label="核验结果">
          <button type="button" className="review-link" aria-label={"查看 " + id + " 的验收证据"} onClick={() => onEvidence(id)}>
            查看本项证据<ArrowRight size={14} aria-hidden/>
          </button>
        </Field>}
      </dl>,
    };
  });
  const opinions: RecordRow[] = feedbacks.map(({review, feedback}, i) => {
    const {clause_id, decision, basis_or_conflict, consequence, resolution_condition} = feedback;
    const reviewer = person(review.reviewer_instance_id);
    const objection = decision === "object";
    return {
      key: [review.round_number, review.reviewer_instance_id, clause_id, i].join("-"), id: clause_id,
      title: basis_or_conflict, meta: name(review.reviewer_instance_id) + " · 第 " + review.round_number + " 轮",
      filter: decision, badge: <ReviewBadge tone={objection ? "warning" : "success"}>{objection ? "提出异议" : "同意签核"}</ReviewBadge>,
      terms: [objection ? "提出异议" : "同意签核", reviewer, consequence, resolution_condition, clauseNames.get(clause_id) ?? ""],
      body: <dl>
        <Field label="评审成员">{reviewer}</Field>
        <Field label="关联条款">{links("clauses", [clause_id])}{clauseNames.get(clause_id)}</Field>
        {consequence && <Field label="可能后果">{consequence}</Field>}
        {(objection || resolution_condition) && <Field label="解除条件">{resolution_condition || "未说明"}</Field>}
      </dl>,
    };
  });
  return {clauses, criteria, reviews: opinions, contracts: contractRows(spec, person)};
}

// A complete identifier must link to exactly its own record, including when AC-10 also exists.
export function filterSpecRows(rows: RecordRow[], query: string, filter: string) {
  const term = query.trim().toLowerCase();
  const exact = term && rows.some(row => row.id?.toLowerCase() === term);
  const related = !exact && term && rows.some(row => row.related?.some(id => id.toLowerCase() === term));
  return rows.filter(row => {
    if (filter && filter !== row.filter) return false;
    if (!term) return true;
    if (exact) return row.id?.toLowerCase() === term;
    if (related) return row.related?.some(id => id.toLowerCase() === term);
    return [row.id, row.title, row.meta, ...row.terms, ...(row.related ?? [])].some(value => value?.toLowerCase().includes(term));
  });
}

const sections = [
  {id: "clauses", label: "条款", placeholder: "编号、条款内容、成员或验收项"},
  {id: "criteria", label: "验收项", placeholder: "验收描述、验证方法、成员或条款"},
  {id: "reviews", label: "评审意见", placeholder: "评审成员、条款、异议或解除条件"},
  {id: "contracts", label: "契约与文件", placeholder: "契约、样例、成员或文件路径"},
] as const;
const filters: Record<Section, Record<string, string>> = {
  clauses: {object: "有异议"}, criteria: {required: "必选", optional: "可选"},
  reviews: {object: "提出异议", approve: "同意签核"},
  contracts: {interface: "接口契约", preservation: "保真契约", path: "契约路径", shared: "共享文件"},
};

export function SpecRecords({detail, spec, historical, onEvidence}: RecordsProps) {
  const [section, setSection] = useState<Section>("clauses");
  const [query, setQuery] = useState("");
  const [filter, setFilter] = useState("");
  const panel = useRef<HTMLElement>(null);
  const select = useCallback((next: Section, id = "", option = "") => {
    setSection(next);
    setQuery(id);
    setFilter(option);
  }, []);
  const jump = useCallback<Jump>((next, id, option) => {
    select(next, id, option);
    requestAnimationFrame(() => {
      const first = panel.current?.querySelector<HTMLDetailsElement>(".spec-record");
      if (!first) return;
      first.open = true;
      panel.current?.scrollIntoView({block: "start"});
      first.querySelector("summary")?.focus();
    });
  }, [select]);
  const rows = useMemo(() => specRows({detail, spec, historical, onEvidence}, jump), [detail, spec, historical, onEvidence, jump]);
  const scope = rows[section];
  const tab = sections.find(s => s.id === section)!;
  const visible = filterSpecRows(scope, query, filter);
  const objections = rows.reviews.filter(r => r.filter === "object").length;
  const choices = Object.entries(filters[section]).filter(([value]) => scope.some(row => row.filter === value));
  const hasChoices = choices.length > 1 || (section === "clauses" && choices.length > 0);
  const filtered = !!(query.trim() || filter);
  return <section className="review-panel spec-records" aria-label="方案明细" ref={panel}>
    <div className="spec-tabs">
      <ReviewNav label="方案内容" items={sections.map(s => ({...s, count: rows[s.id].length}))}
        value={section} onChange={next => { if (next !== section) select(next); }}/>
      {objections > 0 && !(section === "reviews" && filter === "object") &&
        <button className="review-link" type="button" onClick={() => jump("reviews", "", "object")}>
          查看 {objections} 条异议<ArrowRight size={14} aria-hidden/>
        </button>}
    </div>
    {scope.length > 0 && <div className="review-tools">
      <ReviewSearch label={"搜索" + tab.label} placeholder={tab.placeholder} value={query} onChange={setQuery}/>
      {(hasChoices || filter) &&
        <select className="review-select" aria-label={"筛选" + tab.label} value={filter} onChange={e => setFilter(e.target.value)}>
          <option value="">全部{tab.label}</option>
          {choices.map(([value, label]) => <option key={value} value={value}>
            {label}（{scope.filter(row => row.filter === value).length}）
          </option>)}
        </select>}
      <span role="status" className={filtered ? "review-context" : "visually-hidden"}>
        匹配 {visible.length} / {scope.length} 条
      </span>
    </div>}
    {visible.map(row => <details className="spec-record" key={section + "-" + row.key}>
      <summary>
        {row.id && <code className="spec-id">{row.id}</code>}
        <span className="spec-row-text"><strong>{row.title}</strong><span>{row.meta}</span></span>
        {row.badge}<ChevronDown className="spec-chevron" size={17} aria-hidden/>
      </summary>
      <div className="spec-record-body">{row.body}</div>
    </details>)}
    {!visible.length && <div className="review-empty">
      {filtered ? <><h2>没有匹配的{tab.label}</h2><button type="button" className="review-link" onClick={() => {
        select(section); panel.current?.querySelector("input")?.focus();
      }}>清除筛选</button></> : <p>此版本暂未记录{tab.label}</p>}
    </div>}
    {section === "contracts" && detail.workspace_path && <div className="spec-workspace review-context">
      工作目录 <code>{detail.workspace_path}</code>
    </div>}
  </section>;
}
