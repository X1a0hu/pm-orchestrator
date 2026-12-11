import { useState } from "react";
import type { RoleManifest } from "../types/api";
import { phaseLabel } from "../utils/format";

interface RolesViewProps {
  roles: RoleManifest[];
}

const PHASE_FILTERS = [
  { id: "all", label: "全部阶段" },
  { id: "intake", label: "立项" },
  { id: "planning", label: "规划" },
  { id: "execution", label: "施工" },
  { id: "verification", label: "验证" },
  { id: "review", label: "终审" },
  { id: "release", label: "发布" },
];

export function RolesView({ roles }: RolesViewProps) {
  const [phaseFilter, setPhaseFilter] = useState("all");
  const [selectedRoleId, setSelectedRoleId] = useState<string | null>(
    roles[0]?.id ?? null
  );

  const filtered =
    phaseFilter === "all"
      ? roles
      : roles.filter((role) => role.phases.includes(phaseFilter as never));

  const activeRole =
    filtered.find((role) => role.id === selectedRoleId) ?? filtered[0] ?? null;

  return (
    <div className="stage-body">
      <div className="section-bar">
        <div>
          <h2 className="section-title">已安装角色插件清单</h2>
          <p className="section-subtitle">
            内置 8 个标准角色插件，并支持在目标工作区 .pm-agent/roles/ 目录下扩展自定义 YAML。
          </p>
        </div>

        <div className="filter-row" role="group" aria-label="按参与阶段筛选角色">
          {PHASE_FILTERS.map((item) => (
            <button
              key={item.id}
              type="button"
              className="filter-chip"
              aria-pressed={phaseFilter === item.id}
              onClick={() => setPhaseFilter(item.id)}
            >
              {item.label}
            </button>
          ))}
        </div>
      </div>

      <div className="table-wrap">
        <table className="data-table">
          <thead>
            <tr>
              <th>角色标识</th>
              <th>名称</th>
              <th>参与阶段</th>
              <th>默认写入范围</th>
              <th>成本档位</th>
            </tr>
          </thead>
          <tbody>
            {filtered.map((role) => {
              const selected = activeRole?.id === role.id;
              return (
                <tr
                  key={role.id}
                  className={
                    selected ? "is-selectable is-selected" : "is-selectable"
                  }
                  onClick={() => setSelectedRoleId(role.id)}
                >
                  <td className="measured">{role.id}</td>
                  <td>{role.name}</td>
                  <td>
                    <ul className="inline-list">
                      {role.phases.map((phase) => (
                        <li key={phase} className="chip chip--instrument">
                          {phaseLabel(phase)}
                        </li>
                      ))}
                    </ul>
                  </td>
                  <td className="measured-xs">
                    {role.default_write_scope.length > 0
                      ? role.default_write_scope.join(", ")
                      : "严格只读"}
                  </td>
                  <td className="measured-xs">
                    {role.cost_preference ?? "default"}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>

      {activeRole ? (
        <section className="inspector-well" aria-label="角色插件详细清单">
          <div className="section-bar">
            <h3 className="section-title">
              {activeRole.name} ({activeRole.id})
            </h3>
            <span className="measured-xs">
              schema v{activeRole.schema_version}
            </span>
          </div>

          <dl className="kv-grid">
            <div className="kv-item">
              <dt>核心职责</dt>
              <dd>
                <ul className="question-list">
                  {activeRole.responsibilities.map((item, idx) => (
                    <li key={idx}>{item}</li>
                  ))}
                </ul>
              </dd>
            </div>
            <div className="kv-item">
              <dt>能力标签</dt>
              <dd className="measured-xs">
                {activeRole.capabilities.join(", ")}
              </dd>
            </div>
            <div className="kv-item">
              <dt>触发信号 (activate_when)</dt>
              <dd className="measured-xs">
                {activeRole.activate_when.join(", ")}
              </dd>
            </div>
            <div className="kv-item">
              <dt>允许输出契约</dt>
              <dd className="measured-xs">{activeRole.outputs.join(", ")}</dd>
            </div>
          </dl>

          <div>
            <h3 className="field-label">各阶段申请工具（受项目策略交集约束）</h3>
            <pre className="code-block">
              {JSON.stringify(activeRole.requested_tools_by_phase, null, 2)}
            </pre>
          </div>

          <div>
            <h3 className="field-label">角色系统提示词（entrypoint）</h3>
            <pre className="code-block">{activeRole.entrypoint.trim()}</pre>
          </div>
        </section>
      ) : null}
    </div>
  );
}
