import { useState } from "react";
import type { ProjectEvent } from "../types/api";
import { eventStepNumber, formatTime, isHumanActor } from "../utils/format";

interface TimelineViewProps {
  events: ProjectEvent[];
}

export function TimelineView({ events }: TimelineViewProps) {
  const [expandedSeq, setExpandedSeq] = useState<number | null>(null);

  if (events.length === 0) {
    return (
      <div className="stage-body">
        <div className="inspector-well">
          <h2 className="section-title">暂无事件记录</h2>
          <p className="section-subtitle">
            项目启动后，五步协作中的每次状态切换、选角、签核与审校都会按顺序记录在这里。
          </p>
        </div>
      </div>
    );
  }

  return (
    <div className="stage-body">
      <div className="section-bar">
        <h2 className="section-title">审计事件时间线</h2>
        <span className="measured-xs">{events.length} 条持久化事件</span>
      </div>

      <ol className="audit-trail">
        {[...events].reverse().map((event) => {
          const step = eventStepNumber(event.event_type);
          const human = isHumanActor(event.actor);
          const expanded = expandedSeq === event.seq;
          const hasPayload = Object.keys(event.payload).length > 0;

          return (
            <li key={event.seq} className="audit-item">
              <div className="audit-head">
                <span className="measured-xs">#{event.seq}</span>
                <span className="chip chip--instrument">步骤 {step}/5</span>
                <span className="measured">{event.event_type}</span>
                <span
                  className={
                    human
                      ? "audit-actor--person"
                      : "audit-actor--instrument"
                  }
                >
                  {event.actor}
                </span>
                <span className="measured-xs">{formatTime(event.created_at)}</span>
                {hasPayload ? (
                  <button
                    type="button"
                    className="filter-chip"
                    aria-pressed={expanded}
                    onClick={() => setExpandedSeq(expanded ? null : event.seq)}
                  >
                    {expanded ? "收起载荷" : "查看载荷"}
                  </button>
                ) : null}
              </div>

              {expanded && hasPayload ? (
                <pre className="code-block">
                  {JSON.stringify(event.payload, null, 2)}
                </pre>
              ) : null}
            </li>
          );
        })}
      </ol>
    </div>
  );
}
