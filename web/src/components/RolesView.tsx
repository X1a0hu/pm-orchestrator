import { useState } from "react";
import type { RoleManifest } from "../types/api";
import { phaseLabel } from "../utils/format";
import { BotAvatar } from "./BotAvatar";
import { MenuIcon } from "./Icons";

interface RolesViewProps {
  roles: RoleManifest[];
  onOpenMobileSidebar: () => void;
}

const PHASE_FILTERS = [
  { id: "all", label: "全部" },
  { id: "intake", label: "立项" },
  { id: "planning", label: "规划" },
  { id: "execution", label: "施工" },
  { id: "verification", label: "验证" },
  { id: "review", label: "终审" },
  { id: "release", label: "发布" },
];

export function RolesView({ roles, onOpenMobileSidebar }: RolesViewProps) {
  const [phaseFilter, setPhaseFilter] = useState("all");
  const [selectedRoleId, setSelectedRoleId] = useState<string | null>(
    roles[0]?.id ?? null
  );

  const filtered =
    phaseFilter === "all"
      ? roles
      : roles.filter((r) => r.phases.includes(phaseFilter as never));

  const activeRole =
    filtered.find((r) => r.id === selectedRoleId) ?? filtered[0] ?? null;

  return (
    <section className="main-stage" aria-label="角色插件池">
      <header className="stage-header">
        <div className="stage-header-left">
          <button
            type="button"
            className="icon-btn mobile-menu-btn"
            aria-label="打开侧栏"
            onClick={onOpenMobileSidebar}
          >
            <MenuIcon size={16} />
          </button>
          <div className="stage-title-stack">
            <span className="stage-title">角色插件池</span>
            <span className="stage-subtitle">
              内置 8 个标准角色插件，支持在工作区 .pm-agent/roles/ 自由扩展 YAML
            </span>
          </div>
        </div>
      </header>

      <div className="page-scroll">
        <div className="page-inner">
          <div className="page-head">
            <div>
              <h1 className="page-title">AI 研发团队插件目录</h1>
              <p className="page-desc">
                每个插件声明职责、能力、触发信号与默认写范围，工具权限受项目级 PolicyEngine 交集强制约束。
              </p>
            </div>

            <div className="segment-row" role="group" aria-label="按阶段筛选">
              {PHASE_FILTERS.map((item) => (
                <button
                  key={item.id}
                  type="button"
                  className="segment-btn"
                  aria-pressed={phaseFilter === item.id}
                  onClick={() => setPhaseFilter(item.id)}
                >
                  {item.label}
                </button>
              ))}
            </div>
          </div>

          <div className="panel-card">
            <div className="table-wrap">
              <table className="data-table">
                <thead>
                  <tr>
                    <th>角色</th>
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
                          selected
                            ? "is-selectable is-selected"
                            : "is-selectable"
                        }
                        onClick={() => setSelectedRoleId(role.id)}
                      >
                        <td>
                          <div className="activity-order-main">
                            <BotAvatar roleId={role.id} size={24} />
                            <span className="mono">{role.id}</span>
                          </div>
                        </td>
                        <td>{role.name}</td>
                        <td>
                          <ul className="inline-tags">
                            {role.phases.map((p) => (
                              <li key={p} className="chip chip--accent">
                                {phaseLabel(p)}
                              </li>
                            ))}
                          </ul>
                        </td>
                        <td className="mono-xs">
                          {role.default_write_scope.length > 0
                            ? role.default_write_scope.join(", ")
                            : "严格只读"}
                        </td>
                        <td className="mono-xs">
                          {role.cost_preference ?? "default"}
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          </div>

          {activeRole ? (
            <div className="panel-card panel-card-pad">
              <div className="page-head">
                <div className="activity-order-main">
                  <BotAvatar roleId={activeRole.id} size={42} />
                  <div>
                    <h2 className="ask-card-title">
                      {activeRole.name} ({activeRole.id})
                    </h2>
                    <p className="page-desc">
                      schema v{activeRole.schema_version} · 输出契约：
                      {activeRole.outputs.join(", ")}
                    </p>
                  </div>
                </div>
              </div>

              <dl className="approval-detail-box">
                <div className="approval-kv">
                  <dt>能力标签</dt>
                  <dd className="mono-xs">
                    {activeRole.capabilities.join(", ")}
                  </dd>
                </div>
                <div className="approval-kv">
                  <dt>激活信号 (activate_when)</dt>
                  <dd className="mono-xs">
                    {activeRole.activate_when.join(", ")}
                  </dd>
                </div>
              </dl>

              <div>
                <div className="drawer-section-label">各阶段申请工具</div>
                <pre className="code-block">
                  {JSON.stringify(activeRole.requested_tools_by_phase, null, 2)}
                </pre>
              </div>

              <div>
                <div className="drawer-section-label">
                  角色指令 (entrypoint)
                </div>
                <pre className="code-block">{activeRole.entrypoint.trim()}</pre>
              </div>
            </div>
          ) : null}
        </div>
      </div>
    </section>
  );
}
