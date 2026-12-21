import type { ProjectEvent } from "../types/api";
import { routingSummary } from "../utils/format";

export function RoutingFacts({event, reason}: {event?: ProjectEvent; reason?: string}) {
  const route = event && routingSummary(event);
  const why = route?.reason || reason;
  return <>
    {route && <>
      <div className="approval-kv"><dt>派工选择</dt><dd>{route.suggestion}</dd></div>
      <div className="approval-kv"><dt>指定模型与强度</dt><dd>{route.model}</dd></div>
    </>}
    {why && <div className="approval-kv"><dt>建议依据</dt><dd>{why}</dd></div>}
  </>;
}
